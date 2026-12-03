"""链接解析：识别专栏/单课程链接，展开专栏获取课程列表。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from playwright.async_api import Page

from .config import Config

COLUMN_ROUTE = "columnDetail"
COURSE_ROUTE = "courseDetail"

# 专栏课程列表 API（返回 offeringList，含 offeringCourseId）
# 仅作未知域名的回退；正常按链接域名派生（见 api_host_for）
API_ROOT = "https://elearningbluese.e-chinalife.com"
COLUMN_LIST_API = "/els/learner-study/api/column/{column_id}/offeringList"
# 会话中存放 token 的 key
SESSION_STORE_KEY = "studentpc-store"


def api_host_for(fe_host: str) -> str | None:
    """FE 页面域名 → SE API 域名（bluefe→bluese, greenfe→greense）。

    平台环境域名规则：学员端页面为 elearning{env}fe，对应 API 为
    elearning{env}se；登录会话只在链接所在环境有效，API 域名必须
    与链接域名同环境（如 greenfe 测试环境用 greense，拼错会全部
    token auth failed）。未知域名（不含 fe 后缀）返回 None，调用方回退。
    """
    se_host = fe_host.replace("fe.e-chinalife.com", "se.e-chinalife.com")
    return se_host if se_host != fe_host else None


@dataclass(frozen=True)
class Target:
    """一个待刷目标：专栏或单课程。"""

    kind: str  # "column" | "course"
    url: str
    title: str = ""


def parse_targets(link_lines: list[str], base_url: str) -> list[Target]:
    """把用户提供的链接文本解析为目标列表，去重并保持顺序。"""
    targets: list[Target] = []
    seen: set[str] = set()

    for raw in link_lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # 兼容复制时带的多余字符
        m = re.search(r"https?://[^\s'\"<>]+", line)
        if not m:
            continue
        url = m.group(0).rstrip("/")
        path = urlparse(url).path
        if COLUMN_ROUTE in path:
            kind = "column"
        elif COURSE_ROUTE in path:
            kind = "course"
        else:
            # 未知路由但属于平台域内，当作单课程尝试
            kind = "course"
        if url not in seen:
            seen.add(url)
            targets.append(Target(kind=kind, url=url))
    return targets


def _extract_column_id(column_url: str) -> str | None:
    """从专栏 URL 提取 column id。"""
    path = urlparse(column_url).path
    m = re.search(r"/columnDetail/([^/]+)", path)
    return m.group(1) if m else None


async def _get_token(page: Page) -> str | None:
    """从 sessionStorage 读取平台 token。"""
    try:
        return await page.evaluate(
            """() => {
                const raw = sessionStorage.getItem('""" + SESSION_STORE_KEY + """');
                if (!raw) return null;
                try { return JSON.parse(raw).token; } catch (e) { return null; }
            }"""
        )
    except Exception:  # noqa: BLE001
        return None


def course_url_from_column(column_url: str, course_id: str) -> str:
    """由专栏 URL 的域名生成课程详情 URL。

    必须沿用专栏链接自身的域名（scheme://host），不能依赖 cfg.base_url：
    链接与 base_url 可能属于不同环境（如 greenfe 测试环境 vs bluefe 生产），
    登录会话只存在于链接所在域名，拼错域名会导致课程页全部跳转登录页。
    """
    parsed = urlparse(column_url)
    return (
        f"{parsed.scheme}://{parsed.netloc}/els/learner-studentpc-fe/"
        f"courseDetail/MOBILE/{course_id}"
    )


async def expand_column(page: Page, column_url: str, cfg: Config) -> list[Target]:
    """通过专栏 API 展开其下全部课程，返回课程目标列表。

    优先用 offeringList API（一次 pageSize=50 拿全），失败时退回 DOM 点击收集。
    """
    # 1) 打开专栏页建立会话（拿到 token）
    await page.goto(column_url, wait_until="domcontentloaded", timeout=cfg.timeout)
    await page.wait_for_timeout(3000)

    courses: list[Target] = []
    column_id = _extract_column_id(column_url)

    # 2) API 展开（API 域名按链接域名派生，未知域名回退 bluese）
    if column_id:
        token = await _get_token(page)
        if token:
            try:
                api_host = api_host_for(urlparse(column_url).netloc) or "elearningbluese.e-chinalife.com"
                api_url = (
                    f"https://{api_host}"
                    + COLUMN_LIST_API.format(column_id=column_id)
                    + f"?__token={token}&pageSize=50"
                )
                resp = await page.request.get(api_url)
                data = await resp.json()
                data_list = ((data or {}).get("data") or {}).get("dataList") or []
                seen: set[str] = set()
                for item in data_list:
                    offering = item.get("offering") or {}
                    course_id = offering.get("offeringCourseId")
                    name = offering.get("name") or ""
                    if not course_id:
                        continue
                    course_url = course_url_from_column(column_url, course_id)
                    if course_url not in seen:
                        seen.add(course_url)
                        courses.append(Target(kind="course", url=course_url, title=name))
                if courses:
                    return courses
            except Exception:  # noqa: BLE001 - API 失败退回 DOM 方式
                pass

    # 3) 兜底：DOM 点击收集课程（逐个点击 .course_box，捕获跳转 URL 后返回）
    try:
        while True:
            count = await page.evaluate(
                """() => {
                    const items = document.querySelectorAll('.course_box');
                    if (items.length === 0) return 0;
                    return items.length;
                }"""
            )
            if not count:
                break
            # 记录当前列表页 URL，逐个点击课程项
            for idx in range(count):
                await page.evaluate(
                    """(i) => {
                        const items = document.querySelectorAll('.course_box');
                        if (items[i]) items[i].click();
                    }""",
                    idx,
                )
                await page.wait_for_timeout(2500)
                url = page.url
                if COURSE_ROUTE in url and url not in {t.url for t in courses}:
                    courses.append(Target(kind="course", url=url))
                # 返回专栏页
                await page.goto(column_url, wait_until="domcontentloaded", timeout=cfg.timeout)
                await page.wait_for_timeout(2000)
            # 尝试翻页（找「下一页」按钮），无则退出
            has_next = await page.evaluate(
                """() => {
                    const btns = [...document.querySelectorAll('.el-pagination button, .el-pagination li')];
                    const next = btns.find(b => (b.innerText||'').includes('下一页') || (b.className||'').includes('next'));
                    if (next && !(next.className||'').includes('disabled')) { next.click(); return true; }
                    return false;
                }"""
            )
            if not has_next:
                break
            await page.wait_for_timeout(2500)
    except Exception:  # noqa: BLE001
        pass

    # 去重（DOM 方式可能重复）
    dedup: dict[str, Target] = {}
    for t in courses:
        dedup.setdefault(t.url, t)
    return list(dedup.values())
