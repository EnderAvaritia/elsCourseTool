"""登录态管理：首次手动登录/扫码 → 保存 storage state → 复用 → 过期重扫。

关键点：平台的认证 token 存放在 sessionStorage（storage_state 不保存）。
因此保存时把 sessionStorage 备份进 localStorage，恢复时用 init script 注入回 sessionStorage。
"""
from __future__ import annotations

import asyncio
import queue
import threading
from pathlib import Path

from playwright.async_api import BrowserContext, Page, TimeoutError as PlaywrightTimeout

from .config import Config

# localStorage 中存放 sessionStorage 备份的 key（storage_state 会携带 localStorage）
SESSION_BACKUP_KEY = "__els_auth_session__"

# 登录成功后的 URL 特征：学员端首页路由
INDEX_URL_MARKER = "/index/"


class LoginRequiredError(Exception):
    """登录态缺失或已失效，需要人工登录。"""


class EnterWaiter:
    """后台线程等待用户按回车（不阻塞事件循环）。"""

    def __init__(self) -> None:
        self._q: queue.Queue[bool] = queue.Queue()
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        try:
            input()
            self._q.put(True)
        except EOFError:
            pass

    def pressed(self) -> bool:
        try:
            self._q.get_nowait()
            return True
        except queue.Empty:
            return False


# 登录页特征词：出现任一且未命中学员端特征 → 判定未登录
# 注意：不用"登录"本身作特征，因为"退出登录"也含"登录"且出现在已登录页面
LOGIN_HINT_KEYWORDS = ("手机号", "验证码", "扫码登录", "立即登录", "登录账号")

# 学员端已登录特征词：出现任一 → 判定已登录（登录页不会出现这些词）
LOGGED_IN_KEYWORDS = ("学习中心", "我的课程", "学习进度", "退出登录", "个人中心")


def infer_login_state(text: str) -> bool:
    """从页面文本推断登录状态。

    保守策略：先查学员端特征（命中即已登录），再查登录页特征（命中即未登录），
    两者都没有 → 未登录（宁可重新登录一次，不可误存无效登录态）。
    """
    if any(kw in text for kw in LOGGED_IN_KEYWORDS):
        return True
    if any(kw in text for kw in LOGIN_HINT_KEYWORDS):
        return False
    return False


async def is_logged_in(page: Page, base_url: str) -> bool:
    """判断当前页面是否已登录：URL 特征优先，其次按页面内容特征。

    注意：SPA 登录后是异步路由跳转到 /index/，goto 返回时可能尚未跳转，
    因此先等待页面稳定（短轮询 URL/文本）再判定。
    """
    # 先等待加载，让 SPA 有机会完成路由跳转
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
    except PlaywrightTimeout:
        return False

    # 短轮询：等待跳转 / 内容渲染（最多 ~10 秒）
    import asyncio

    for _ in range(10):
        url = page.url
        if INDEX_URL_MARKER in url:
            return True
        if "login" in url.lower():
            return False
        if not url.startswith(base_url):
            return False
        try:
            text = await page.evaluate("() => document.body ? document.body.innerText : ''")
        except Exception:  # noqa: BLE001
            text = ""
        if infer_login_state(text or ""):
            return True
        if any(kw in text for kw in LOGIN_HINT_KEYWORDS):
            return False
        await asyncio.sleep(1)

    # 兜底：最后再判断一次文本
    try:
        text = await page.evaluate("() => document.body ? document.body.innerText : ''")
    except Exception:  # noqa: BLE001
        text = ""
    return infer_login_state(text or "")


def session_restore_init_script() -> str:
    """返回注入到每个页面的 JS：从 localStorage 备份恢复 sessionStorage。

    只在 sessionStorage 缺失对应 key 时写入，绝不覆盖页面自身已设置的值
    （例如点击「去学习」后写入的 itemId/startingUrl 等课程上下文）。
    """
    return f"""
    (() => {{
        try {{
            const raw = localStorage.getItem('{SESSION_BACKUP_KEY}');
            if (raw) {{
                const data = JSON.parse(raw);
                for (const [k, v] of Object.entries(data)) {{
                    if (!sessionStorage.getItem(k)) {{
                        sessionStorage.setItem(k, v);
                    }}
                }}
            }}
        }} catch (e) {{ /* 忽略 */ }}
    }})();
    """


async def backup_session_to_local(page: Page) -> None:
    """把当前页 sessionStorage 全部写入 localStorage 备份。"""
    try:
        await page.evaluate(
            """(key) => {
                const o = {};
                for (let i = 0; i < sessionStorage.length; i++) {
                    const k = sessionStorage.key(i);
                    o[k] = sessionStorage.getItem(k);
                }
                localStorage.setItem(key, JSON.stringify(o));
            }""",
            SESSION_BACKUP_KEY,
        )
    except Exception:  # noqa: BLE001 - 备份失败不阻塞登录保存
        pass


async def ensure_login(
    browser_ctx_factory, cfg: Config, logger
) -> None:
    """保证存在有效登录态。

    逻辑：优先复用 auth.json；无效则打开登录页等待人工登录/扫码。
    """
    auth_path: Path = cfg.resolve(cfg.auth_file)
    if auth_path.exists():
        if await _validate_stored_state(browser_ctx_factory, cfg, logger):
            logger.info("复用已有登录态: %s", cfg.auth_file)
            return
        logger.warning("登录态已失效，需要重新登录")

    await _interactive_login(browser_ctx_factory, cfg, logger, auth_path)


async def _validate_stored_state(browser_ctx_factory, cfg: Config, logger) -> bool:
    """用已保存的 storage state 打开学员端首页，验证是否仍有效。"""
    auth_path = cfg.resolve(cfg.auth_file)
    ctx: BrowserContext = await browser_ctx_factory(storage_state=str(auth_path))
    await ctx.add_init_script(session_restore_init_script())
    try:
        page = await ctx.new_page()
        # 访问完整学员端路径（根路径会重定向到登录页导致误判）
        await page.goto(
            cfg.base_url + "/els/learner-studentpc-fe/",
            wait_until="domcontentloaded",
            timeout=cfg.timeout,
        )
        ok = await is_logged_in(page, cfg.base_url)
        await page.close()
        return ok
    except Exception as exc:  # noqa: BLE001 - 验证失败统一视为登录态无效
        logger.warning("登录态校验异常: %s", exc)
        return False
    finally:
        await ctx.close()


async def _interactive_login(
    browser_ctx_factory, cfg: Config, logger, auth_path: Path
) -> None:
    """打开登录页，等待用户输入账号密码或扫码，直到登录成功。"""
    logger.info(
        "请在打开的浏览器中登录（输入账号密码或扫码）。最长等待 %s 秒。",
        cfg.login_wait,
    )
    ctx: BrowserContext = await browser_ctx_factory()
    page = await ctx.new_page()
    try:
        # 登录页就是学员端根路径（已确认），直接访问并停留等待登录
        await page.goto(
            cfg.base_url + "/els/learner-studentpc-fe/",
            wait_until="domcontentloaded",
            timeout=cfg.timeout,
        )
        if await is_logged_in(page, cfg.base_url):
            logger.info("检测到已登录，跳过登录步骤")
        else:
            logger.info(
                "请在浏览器中完成登录；完成后回到本终端按回车确认。"
                "（若页面跳转到学员端首页也会自动识别，最长等待 %s 秒）",
                cfg.login_wait,
            )
            waiter = EnterWaiter()
            deadline = asyncio.get_event_loop().time() + cfg.login_wait
            while asyncio.get_event_loop().time() < deadline:
                if await is_logged_in(page, cfg.base_url):
                    logger.info("自动检测到登录成功")
                    break
                if waiter.pressed():
                    logger.info("收到回车确认，保存登录态")
                    break
                await asyncio.sleep(2)
            else:
                raise LoginRequiredError(
                    f"等待登录超时（{cfg.login_wait} 秒），请重跑并完成登录"
                )

        # 备份 sessionStorage（认证 token 所在）→ 保存 storage state
        await backup_session_to_local(page)
        await page.context.storage_state(path=str(auth_path))
        logger.info("登录态已保存: %s", cfg.auth_file)
    finally:
        await ctx.close()
