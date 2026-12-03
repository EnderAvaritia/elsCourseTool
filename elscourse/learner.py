"""课程学习逻辑：打开课程 → 真实点击「去学习」→ popup 同步 store → 播放/阅读 → 时间轮轮询判定完成。

已验证的平台机制：
- 点击「去学习」会 window.open 打开 /videoO（或 /video），新窗口继承点击瞬间的
  sessionStorage 快照（不含课程上下文 itemId/startingUrl）。
- 因此需在 popup 打开后，把课程页 sessionStorage 的完整 studentpc-store 同步过去并 reload，
  vuex-persist 才会恢复含 itemId/startingUrl 的 store，播放器才能加载。
- DOC 课程：播放器为 lmsapi/pdf/pc_cmi.html?content=...（pdfh5 PDF 阅读器）
- PICTURE 课程（图片章节，如 xxx.jpg）：查看器直接渲染在 popup 主页面，
  内容图为 <img class="image">，文案「正在观看：<章节名>」；无学时要求
  （应学习 0 分钟），打开显示即累计，约 1 分钟/张标记「已学完」；
  多图片课程需逐个点击未学完的图片章节推进（见 advance_picture_step）。
- 进度上报：videoO 页面每 refreshFrequency 分钟调 course/play/{id}/refresh，完成时调 play/save
- VIDEO 自动播放：带音轨视频在无头 Chromium 下不静音会被自动播放策略拒绝，play() 返回
  失败、视频停在 paused、永远到不了 ended，环节就不会标记「已学完」→ 内容进度卡住。
  因此播放前必须 v.muted = true；开启 fast_forward 时再跳到结尾附近快速触发 ended。
- 已结束课程：学习期限已过，页面显示「已结束」且没有学习入口按钮（去学习/继续学习/
  开始学习），平台已关闭，无法学习（见 course_is_expired），直接跳过不再重试。
- 完成判定：以课程详情页「已学习时长≥应学习时长 且 内容进度≥100%」为准
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from urllib.parse import urlparse

from playwright.async_api import Page, TimeoutError as PlaywrightTimeout

from .config import Config
from .links import api_host_for

# 课程详情页状态文本（实际页面渲染的文案，从 body innerText 提取）
STATE_PATTERNS = {
    "learned_min": re.compile(r"已学习时长\s*([\d.]+)\s*分钟"),
    "required_min": re.compile(r"应学习时长\s*([\d.]+)\s*分钟"),
    "learned_pct": re.compile(r"已学习内容\s*([\d.]+)\s*%"),
    "required_pct": re.compile(r"应学习内容\s*([\d.]+)\s*%"),
}

# 课程完成后的文案标志（完成后页面不再显示「已学习时长…分钟」格式）
# 匹配时页面文本会先归一化空白为单空格，故此处统一用单空格分隔，
# 兼容换行 / 半角空格 / 全角空格等渲染差异（否则完成态会被误判为「无法解析」）
DONE_MARKERS = (
    "恭喜你已完成该门课程学习",
    "学习时长已达标",
    "学习状态 已完成",
    "学习状态 已学完",
)

EPS = 0.05  # 浮点比较容差（分钟）

# 学习页会话 key
SESSION_STORE_KEY = "studentpc-store"

# 学习入口按钮文案（不同课程/状态下可能是「去学习 / 继续学习 / 开始学习」）
STUDY_BUTTON_TEXTS = ("去学习", "继续学习", "开始学习")

# 课程已结束/过期标记：学习期限已过，平台关闭学习入口，页面上没有学习按钮
EXPIRED_MARKERS = ("已结束",)

# 完成上报接口（videoO 页自带上报，无需手动调用；保留常量供诊断）
REFRESH_API = "/els/learner-study/api/course/play/{course_id}/refresh"
SAVE_API = "/els/learner-study/api/course/play/save"


@dataclass
class CourseState:
    learned_min: float = 0.0
    required_min: float = 0.0
    learned_pct: float = 0.0
    required_pct: float = 100.0

    @property
    def done(self) -> bool:
        """完成判定：已学时长达标且内容进度达标。"""
        time_ok = self.required_min <= 0 or self.learned_min >= self.required_min - EPS
        pct_ok = self.learned_pct >= self.required_pct - EPS
        return time_ok and pct_ok


def parse_course_state(text: str) -> CourseState | None:
    """从页面文本解析课程学习状态。

    优先级：
    1. 先按数值字段（已学习时长/应学习时长/已学习内容/应学习内容）解析，
       数字字段齐全时以数值判定完成——避免「学习时长已达标」这类进度区
       静态文案出现在未完成页面上时被误判为已完成。
    2. 数字字段不足（完成后页面不再显示「已学习时长…分钟」格式）时，
       用完成标志兜底判定；标志匹配前把空白归一化为单空格，
       兼容换行/半角空格/全角空格等渲染差异。
    """
    state = CourseState()
    matched = 0
    for attr, pat in STATE_PATTERNS.items():
        m = pat.search(text)
        if m:
            setattr(state, attr, float(m.group(1)))
            matched += 1
    if matched >= 2:
        return state

    compact = re.sub(r"\s+", " ", text)
    if any(m in compact for m in DONE_MARKERS):
        return CourseState(learned_min=10**9, required_min=0.0, learned_pct=100.0, required_pct=100.0)
    return None


def course_is_expired(text: str) -> bool:
    """页面文本是否表明课程「已结束」且无学习入口（平台已关闭，无法学习）。

    判定条件：出现「已结束」等标记，且页面上找不到任何学习入口按钮
    （去学习/继续学习/开始学习）。有学习按钮的课程一律不视为过期。
    """
    has_study_btn = any(t in text for t in STUDY_BUTTON_TEXTS)
    return not has_study_btn and any(m in text for m in EXPIRED_MARKERS)


async def page_text(page: Page) -> str:
    """提取页面可见文本（innerText），用于状态解析与日志。"""
    try:
        return (await page.evaluate("() => document.body ? document.body.innerText : ''")) or ""
    except Exception:  # noqa: BLE001
        return ""


# 图片章节文件名特征（菜单项 name 以图片扩展名结尾）
PICTURE_EXT_RE = re.compile(r"\.(?:jpe?g|png|bmp|gif)$", re.I)


def is_picture_item_name(name: str) -> bool:
    """是否图片章节：菜单名以 .jpg/.png 等图片扩展名结尾，或含「图片」标记。"""
    return bool(PICTURE_EXT_RE.search(name or "")) or "图片" in (name or "")


def parse_viewing_name(text: str) -> str:
    """从 popup 页面文本解析「正在观看：<章节名>」；没有返回空串。

    图片章节查看器顶部显示「正在观看：xxx.jpg」（视频是「正在播放」）。
    """
    m = re.search(r"正在观看：\s*([^\n]+)", text)
    return m.group(1).strip() if m else ""


async def pic_viewer_active(popup: Page) -> bool:
    """图片章节查看器是否正在展示。

    图片内容直接渲染在 popup 主页面（无 iframe/无 video）：
    内容图带 class="image"，且页面有「正在观看：」文案。
    """
    try:
        return await popup.evaluate(
            """() => {
                if (document.querySelector('img.image')) return true;
                const t = document.body ? document.body.innerText : '';
                return t.includes('正在观看：');
            }"""
        )
    except Exception:  # noqa: BLE001
        return False


def extract_course_title(text: str) -> str:
    """从课程详情页文本提取课程标题；提取不到返回空串。

    页面结构：「微课\n<标题>\n学时…」；完成态页面标题仍在顶部。
    """
    m = re.search(r"微课\s*\n\s*([^\n]{2,60})", text)
    if m:
        return m.group(1).strip()
    # 兜底：取「时长」之前的较长行（完成态或结构差异时）
    m = re.search(r"([^\n]{6,60})\n\s*学时", text)
    return m.group(1).strip() if m else ""


async def open_course_page(page: Page, url: str, cfg: Config) -> str:
    """打开课程详情页，等待渲染，返回页面文本。

    SPA 的进度数据异步渲染：domcontentloaded 后页面可能仍显示「--% / --/--
    / 加载中...」占位。轮询等待数值字段或完成标志出现（最多 15s），
    避免把加载中的页面误判为「无法解析课程状态」；非加载态仍无字段时
    返回当前文本，由调用方判定。
    """
    await page.goto(url, wait_until="domcontentloaded", timeout=cfg.timeout)
    text = ""
    for _ in range(5):  # 最多 5×3s = 15s
        await page.wait_for_timeout(3000)
        text = await page_text(page)
        if any(pat.search(text) for pat in STATE_PATTERNS.values()):
            break  # 状态字段已渲染
        if any(m in text for m in DONE_MARKERS):
            break  # 完成视图（不显示数值字段）
        if "加载中" not in text and "--%" not in text and "--/--" not in text:
            break  # 非加载态且无状态字段 → 页面结构异常，返回由调用方判定
    return text


def _is_course_detail_url(url: str) -> bool:
    return "courseDetail" in url


async def open_study_popup(page: Page, cfg: Config, logger) -> Page | None:
    """在课程详情页真实点击「去学习/继续学习/开始学习」，打开学习 popup 并同步 store。

    先探测页面存在哪个学习入口按钮再点击，避免已结束/无入口课程白等 10 秒点击超时。
    返回 popup 页面；无学习入口或失败返回 None。
    """
    try:
        trigger = None
        for txt in STUDY_BUTTON_TEXTS:
            loc = page.locator(f"text={txt}")
            if await loc.count() > 0:
                trigger = loc.first
                break
        if trigger is None:
            logger.warning("找不到学习入口按钮(%s)，课程可能已结束或不可学习",
                           "/".join(STUDY_BUTTON_TEXTS))
            return None

        async with page.context.expect_page(timeout=15000) as pi:
            await trigger.click(timeout=10000)
        popup = await pi.value
        await popup.wait_for_load_state("domcontentloaded")
        await popup.wait_for_timeout(2500)

        # 同步课程页的完整 store（含 itemId/startingUrl）到 popup，再 reload 恢复
        ss_orig = await page.evaluate(
            "() => sessionStorage.getItem('" + SESSION_STORE_KEY + "')"
        )
        if ss_orig:
            await popup.evaluate(
                "(data) => sessionStorage.setItem('" + SESSION_STORE_KEY + "', data)",
                ss_orig,
            )
            await popup.reload(wait_until="domcontentloaded")
            await popup.wait_for_timeout(4000)
        return popup
    except PlaywrightTimeout:
        logger.warning("点击学习入口超时或学习页未弹出")
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("打开学习页失败: %s", exc)
        return None


async def ensure_popup_playing(popup: Page, cfg: Config, logger) -> tuple[str, bool]:
    """确保 popup 中的播放器已加载并开始播放/阅读。

    返回 (kind, ok)：kind 为 'video' / 'doc' / 'pic' / 'unknown'。
    """
    try:
        # 视频：原生 <video> 元素（可能在 iframe 内）
        for frame in popup.frames:
            try:
                v = await frame.evaluate(
                    """(ff) => {
                        const v = document.querySelector('video');
                        if (!v) return false;
                        // 静音绕过 Chromium 自动播放策略：带音轨的视频若不静音，
                        // play() 会被浏览器拒绝，视频永远停在 paused、到不了 ended，
                        // 平台也就不会把环节标记为「已学完」。
                        v.muted = true;
                        // 已播完的视频 play() 无效，先归零才能重播
                        if (v.ended) { v.currentTime = 0; }
                        // 快进模式：跳到结尾附近，几秒内触发 ended 标记环节已学完
                        if (ff && !isNaN(v.duration) && v.duration > 0 && !v.ended) {
                            v.currentTime = Math.max(0, v.duration - 0.5);
                        }
                        if (v.paused) { v.play().catch(() => {}); }
                        return true;
                    }""",
                    cfg.fast_forward,
                )
                if v:
                    return "video", True
            except Exception:  # noqa: BLE001
                continue

        # 文档：PDF 播放器 iframe（pc_cmi.html / cmi.html）
        for frame in popup.frames:
            url = frame.url
            if "lmsapi/pdf" in url or "cmi.html" in url:
                await scroll_document_to_bottom(frame)
                return "doc", True

        # 图片：图片章节查看器直接渲染在主页面
        if await pic_viewer_active(popup):
            return "pic", True

        # 兜底：滚动主页面
        await scroll_document_to_bottom(popup)
        return "unknown", True
    except Exception as exc:  # noqa: BLE001
        logger.warning("启动播放器失败: %s", exc)
        return "unknown", False


async def scroll_document_to_bottom(page: Page, logger=None) -> None:
    """把文档阅读页滚动到最底部（页面滚动 + 可滚动容器）。"""
    try:
        await page.evaluate(
            """() => {
                const scrollables = [
                    document.scrollingElement,
                    ...Array.from(document.querySelectorAll('*')).filter(
                        el => el.scrollHeight > el.clientHeight + 100
                    ),
                ];
                for (const el of scrollables) {
                    el.scrollTop = el.scrollHeight;
                }
            }"""
        )
    except Exception:  # noqa: BLE001
        pass


async def _menu_items(popup: Page, course_id: str) -> list[dict]:
    """通过 API 获取课程环节列表（含 finished / startingUrl / id）。"""
    try:
        token = await popup.evaluate(
            """() => {
                const raw = sessionStorage.getItem('""" + SESSION_STORE_KEY + """');
                if (!raw) return null;
                try { return JSON.parse(raw).token; } catch (e) { return null; }
            }"""
        )
        if not token:
            return []
        # API 域名按页面域名派生（bluefe→bluese, greenfe→greense），未知域名回退 bluese
        api_host = api_host_for(urlparse(popup.url).netloc) or "elearningbluese.e-chinalife.com"
        resp = await popup.request.get(
            f"https://{api_host}/els/learner-study/api/course/{course_id}/menuListNew?__token={token}"
        )
        data = await resp.json()
        return ((data or {}).get("data") or {}).get("courseMenuItemDtos") or []
    except Exception:  # noqa: BLE001
        return []


async def switch_to_next_step(popup: Page, course_id: str, logger) -> bool:
    """切换到下一个未完成环节。

    判断依据：popup 环节列表的进度文本「还需学习 X 分钟」。
    - 若第一个环节还需学习 >0（正在学）→ 不切换（返回 False）
    - 若存在已学满的环节（X≈0）且之后还有未学环节（X>0）→ 切换到第一个未学环节
    返回是否切换了。
    """
    try:
        progress_texts = await popup.eval_on_selector_all(
            "span.info.small",
            """(els) => els.map(el => (el.innerText || '').trim())""",
        )
        if len(progress_texts) < 2:
            return False  # 单环节课程无需切换

        # 解析每个环节的剩余分钟
        remaining: list[float] = []
        for txt in progress_texts:
            m = re.search(r"还需学习\s*([\d.]+)\s*分钟", txt)
            remaining.append(float(m.group(1)) if m else -1.0)

        # 第一个环节仍在学（剩余>0）→ 不切换
        if remaining[0] is not None and remaining[0] > 0.0:
            return False

        # 第一个环节已学满（剩余≈0）→ 找下一个未学环节（剩余>0）
        target_idx = -1
        for i in range(1, len(remaining)):
            if remaining[i] > 0.0:
                target_idx = i
                break
        if target_idx <= 0:
            return False  # 其余环节都已学完

        names = popup.locator("span.name")
        if await names.count() <= target_idx:
            return False
        await names.nth(target_idx).click(timeout=8000)
        await asyncio.sleep(3)
        logger.info("切换到下一环节: %s", target_idx)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("切换环节失败: %s", exc)
        return False


async def keep_popup_playing(popup: Page, cfg: Config, logger) -> bool:
    """保持 popup 播放器持续计时，避免「已学时长卡死」。

    平台只在播放器活跃播放/阅读时累计学习时长；视频播完（ended）或暂停后
    不会自动恢复。课程内容播完后若时长仍未达标（如本课程素材 136 分钟但
    要求 150 分钟），必须重播才能继续累计。返回是否执行了恢复动作。
    """
    try:
        # 1) 视频：ended → 归零重播；paused → 续播
        for frame in popup.frames:
            try:
                action = await frame.evaluate(
                    """(ff) => {
                        const v = document.querySelector('video');
                        if (!v) return null;
                        // 静音绕过自动播放策略（带音轨视频不静音会被浏览器拒绝播放）
                        v.muted = true;
                        if (v.ended) {
                            v.currentTime = 0;
                            v.play().catch(() => {});
                            return 'restarted';
                        }
                        // 快进模式：跳到结尾附近，快速触发 ended 标记已学完
                        if (ff && !isNaN(v.duration) && v.duration > 0
                            && v.duration - v.currentTime > 1.0) {
                            v.currentTime = Math.max(0, v.duration - 0.5);
                            v.play().catch(() => {});
                            return 'skipped';
                        }
                        if (v.paused) {
                            v.play().catch(() => {});
                            return 'resumed';
                        }
                        return 'playing';
                    }""",
                    cfg.fast_forward,
                )
                if action is not None:
                    if action != "playing":
                        logger.info("播放器状态: %s", action)
                    return action != "playing"
            except Exception:  # noqa: BLE001
                continue

        # 2) 无视频元素 → 文档阅读页：滚到底，维持阅读计时
        for frame in popup.frames:
            if "lmsapi/pdf" in frame.url or "cmi.html" in frame.url:
                await scroll_document_to_bottom(frame)
                return True
        # 3) 图片章节查看器：打开显示即视为阅读中，无需额外操作
        if await pic_viewer_active(popup):
            return True
        await scroll_document_to_bottom(popup)
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("保持播放失败: %s", exc)
        return False


async def _player_idle(popup: Page) -> bool:
    """播放器是否空闲：没有正在播放的视频，且没有已打开的文档阅读器。"""
    try:
        for frame in popup.frames:
            try:
                playing = await frame.evaluate(
                    """() => { const v = document.querySelector('video');
                        return v ? !(v.paused || v.ended) : null; }"""
                )
                if playing is True:
                    return False
            except Exception:  # noqa: BLE001
                continue
        for frame in popup.frames:
            if "lmsapi/pdf" in frame.url or "cmi.html" in frame.url:
                return False
        # 图片章节查看器在显示中 → 不空闲
        if await pic_viewer_active(popup):
            return False
        return True
    except Exception:  # noqa: BLE001
        return True


async def activate_step_needing_time(popup: Page, logger) -> bool:
    """播放器空闲时，点击菜单中仍显示「还需学习 X 分钟」(X>0) 的环节激活其内容。

    视频/文档放完后平台会标记为「已学完」；若播放器停留在已学完的环节上
    （例如文档阅读器未加载），学习时长不再累计。此时点击仍待学习的环节
    （如 PDF 文档）会加载其阅读器恢复计时。返回是否点击了。
    """
    try:
        if not await _player_idle(popup):
            return False
        names = await popup.locator("span.name").all_inner_texts()
        infos = await popup.eval_on_selector_all(
            "span.info.small",
            "(els) => els.map(el => (el.innerText || '').trim())",
        )
        for i, txt in enumerate(infos):
            m = re.search(r"还需学习\s*([\d.]+)\s*分钟", txt)
            if m and float(m.group(1)) > 0:
                await popup.locator("span.name").nth(i).click(timeout=8000)
                await asyncio.sleep(3)
                name = names[i].strip() if i < len(names) else "?"
                logger.info("激活待学环节: %s", name)
                return True
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("激活待学环节失败: %s", exc)
        return False


async def advance_picture_step(popup: Page, logger) -> bool:
    """图片章节课程：当前图片学完后切换到下一个未学完的图片章节。

    图片章节无学时要求（应学习 0 分钟），菜单项不会出现「还需学习 X 分钟」
    （X>0），switch_to_next_step 无法推进多图片课程（卡死在第一张）。
    此处按菜单项「已学完」标志逐个推进：找到第一个未学完的图片章节，
    若当前「正在观看」的不是它，就点击切换。返回是否切换了。
    """
    try:
        # 视频/文档正在计时时不打断；图片查看器在显示时允许推进
        if not await pic_viewer_active(popup) and not await _player_idle(popup):
            return False

        names = await popup.locator("span.name").all_inner_texts()
        if not names:
            return False
        infos = await popup.eval_on_selector_all(
            "span.info.small",
            "(els) => els.map(el => (el.innerText || '').trim())",
        )
        # 第一个未学完的图片章节
        target_idx = -1
        target_name = ""
        for i, n in enumerate(names):
            if not is_picture_item_name(n):
                continue
            info = infos[i] if i < len(infos) else ""
            if "已学完" not in info:
                target_idx = i
                target_name = n.strip()
                break
        if target_idx < 0:
            return False  # 图片章节都学完了

        # 正在观看的已是目标 → 继续等它学完
        current = parse_viewing_name(await page_text(popup))
        if current == target_name:
            return False

        await popup.locator("span.name").nth(target_idx).click(timeout=8000)
        await asyncio.sleep(3)
        logger.info("切换到图片章节: %s", target_name)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("切换图片章节失败: %s", exc)
        return False


async def _poll_course_status(
    page: Page, url: str, cfg: Config, logger, popup: Page | None = None,
    title: str = "",
) -> str:
    """时间轮轮询课程详情页状态，直到达标或超时。

    popup 存在时，检测到多环节课程且当前环节已学满，会自动切换到下一环节。
    返回 'done' / 'timeout'。
    """
    course_id = url.rsplit("/", 1)[-1]
    label = f"[{title}] " if title else ""
    deadline = asyncio.get_event_loop().time() + cfg.poll_interval * 360
    confirm = 0
    while asyncio.get_event_loop().time() < deadline:
        text = await open_course_page(page, url, cfg)
        cur = parse_course_state(text)
        if cur is None:
            logger.warning(
                "%s轮询时无法解析课程状态, URL: %s, 页面文本: %s",
                label, url, text[:200].replace("\n", "\\n"),
            )
            # 页面可能跳转/异常（登录态过期、完成文案变化、加载慢等），重开
        elif cur.done:
            confirm += 1
            if confirm >= cfg.confirm_rounds:
                logger.info("%s课程完成判定通过: %s", label, url)
                return "done"
        else:
            confirm = 0
            logger.info(
                "%s进度: 已学 %.1f/%.1f 分钟, 内容 %.1f%%/%.1f%%",
                label, cur.learned_min, cur.required_min,
                cur.learned_pct, cur.required_pct,
            )
            # 多环节课程：内容进度 <100% 说明有未学环节，尝试切换到第一个未完成环节
            if popup is not None and cur.learned_pct < 99.0:
                await switch_to_next_step(popup, course_id, logger)
                # 图片章节无「还需学习 X 分钟」(X>0)，switch_to_next_step 推不动，
                # 单独按「已学完」标志逐个推进图片章节
                await advance_picture_step(popup, logger)
            # 保持播放器活跃：播完重播/暂停续播/文档重滚，避免时长卡死
            if popup is not None:
                await keep_popup_playing(popup, cfg, logger)
                # 仍空闲且有待学环节（如文档阅读器未加载）→ 点击激活
                await activate_step_needing_time(popup, logger)
        await asyncio.sleep(cfg.poll_interval)

    logger.warning("%s轮询超时仍未完成，课程: %s", label, url)
    return "timeout"


async def learn_course(
    page: Page,
    url: str,
    cfg: Config,
    logger,
    check_done_fn=None,
) -> str:
    """刷单门课程。返回状态：done / expired / error。

    expired 表示课程学习期限已结束、平台无学习入口，无法学习（应跳过且不再重试）。
    check_done_fn: 可选的额外完成判定回调（预留，未使用）。
    """
    try:
        text = await open_course_page(page, url, cfg)
        title = extract_course_title(text)
        label = f"[{title}] " if title else ""
        state = parse_course_state(text)
        if state is None:
            logger.warning("%s无法解析课程状态，页面文本: %s", label, text[:200])
            return "error"

        if state.done:
            logger.info("%s课程已完成，跳过: %s", label, url)
            return "done"

        # 过期/已结束：页面无学习入口按钮且出现「已结束」→ 平台已关闭，无法学习
        if course_is_expired(text):
            logger.info("%s课程已结束(过期)，平台无学习入口，跳过: %s", label, url)
            return "expired"

        # 打开学习 popup 并同步 store
        popup = await open_study_popup(page, cfg, logger)
        if popup is None:
            logger.warning("%s无法打开学习页，按失败处理: %s", label, url)
            return "error"

        # 确保播放器加载并开始播放/阅读
        kind, ok = await ensure_popup_playing(popup, cfg, logger)
        if not ok:
            logger.warning("%s播放器未能启动: %s", label, url)
            await popup.close()
            return "error"
        logger.info("%s学习页启动成功 (类型: %s): %s", label, kind, url)

        # 轮询课程详情页状态（popup 保持打开播放/计时）
        result = await _poll_course_status(
            page, url, cfg, logger, popup=popup, title=title
        )

        # 收尾：关闭 popup，回到详情页
        try:
            await popup.close()
        except Exception:  # noqa: BLE001
            pass

        if result == "done":
            return "done"
        return "error"
    except Exception as exc:  # noqa: BLE001
        logger.error("课程学习异常: %s (%s)", url, exc)
        return "error"