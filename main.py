"""国寿e学刷课工具 - 命令行入口。

用法:
    python main.py                          # 读取 config.yaml 与 links.txt 刷课
    python main.py --login                  # 仅登录并保存登录态
    python main.py --probe <url>            # 探测页面结构（调试用，dump 文本与链接）
    python main.py --links my_links.txt     # 指定链接文件
    python main.py --workers 6              # 覆盖并发数
    python main.py --headed                 # 有头模式（默认无头）
    python main.py --new-account alice      # 生成账号 alice 的配置模板
    python main.py --account alice          # 以账号 alice 的配置刷课（多账号多实例）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright

from elsCourseTool.accounts import (
    check_isolation,
    find_account_config,
    scaffold_account,
    validate_account_name,
)
from elsCourseTool.auth import (
    ensure_login,
    session_restore_init_script,
    _validate_stored_state,
)
from elsCourseTool.config import Config
from elsCourseTool.links import Target, parse_targets
from elsCourseTool.logger import TeeLogger
from elsCourseTool.progress import ProgressStore
from elsCourseTool.scheduler import run_batch


def _fix_console_encoding() -> None:
    """Windows 控制台默认 GBK，打印平台页面文本（含 © 等字符）会崩，强制 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _make_ctx_factory(browser):
    """构造 browser context 工厂（带入登录态 + session 恢复脚本）。"""
    from playwright.async_api import Browser

    async def factory(storage_state: str | None = None):
        ctx = await browser.new_context(
            storage_state=storage_state,
            viewport={"width": 1366, "height": 768},
            locale="zh-CN",
        )
        await ctx.add_init_script(session_restore_init_script())
        return ctx

    return factory


def _align_login_domain(cfg: Config, targets: list[Target], logger: TeeLogger) -> None:
    """把登录/会话域名对齐到链接域名，避免 base_url 与链接环境不一致导致登录态错位。

    例如 links 是 greenfe 而 base_url 是 bluefe：会话只存在于链接域名下，
    若登录校验仍用 base_url，会每轮都判失效并弹窗重新登录。
    域名不一致时覆盖 cfg.base_url 并打印警告。
    """
    if not targets:
        return
    domains = {urlparse(t.url).netloc for t in targets}
    if len(domains) > 1:
        logger.warning(
            "链接包含多个不同域名: %s，请确认登录态覆盖所有域名",
            ", ".join(sorted(domains)),
        )
    base_domain = urlparse(cfg.base_url).netloc
    if base_domain not in domains:
        parsed = urlparse(targets[0].url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        logger.warning(
            "链接域名(%s)与 base_url(%s) 不一致，本次登录校验与课程均按 %s 处理",
            ", ".join(sorted(domains)), base_domain, origin,
        )
        cfg.base_url = origin


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="国寿e学刷课工具")
    p.add_argument("--login", action="store_true", help="仅登录并保存登录态后退出")
    p.add_argument("--probe", metavar="URL", help="打开页面 dump 结构信息后退出")
    p.add_argument("--links", metavar="FILE", help="链接文件（默认 config.links_file）")
    p.add_argument("--workers", type=int, help="并发路数（覆盖配置）")
    p.add_argument("--headed", action="store_true", help="有头模式")
    p.add_argument("--config", metavar="FILE", help="配置文件路径")
    p.add_argument(
        "--account",
        metavar="NAME",
        help="多账号模式：加载 config.<NAME>.yaml 作为本实例配置（登录态/进度/日志均隔离）",
    )
    p.add_argument(
        "--new-account",
        metavar="NAME",
        help="生成账号配置模板（config.<NAME>.yaml + links.<NAME>.txt）后退出",
    )
    return p.parse_args()


def create_account(name: str) -> int:
    """生成账号配置模板，返回进程退出码。"""
    _fix_console_encoding()
    err = validate_account_name(name)
    if err:
        print(f"[error] {err}")
        return 1
    try:
        cfg_path, links_path = scaffold_account(name)
    except FileExistsError as exc:
        print(f"[error] {exc}")
        return 1
    print("=" * 60)
    print(f"已生成账号配置: {cfg_path.name}")
    print(f"已生成链接文件: {links_path.name}")
    print("=" * 60)
    print("接下来：")
    print(f"  1) 登录:      python main.py --account {name} --login")
    print(f"  2) 写链接:    把要刷的链接写入 {links_path.name}")
    print(f"  3) 开始刷课:  python main.py --account {name}")
    print("多账号同时刷课：每个账号一个终端，各自跑以上命令即可")
    return 0


async def probe_page(cfg: Config, logger: TeeLogger, url: str) -> None:
    """调试：打开页面，输出标题、可见文本与所有链接，帮助确定选择器。"""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=cfg.headless)
        ctx = await browser.new_context(
            storage_state=str(cfg.resolve(cfg.auth_file)),
            viewport={"width": 1366, "height": 768},
            locale="zh-CN",
        )
        await ctx.add_init_script(session_restore_init_script())
        page = await ctx.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=cfg.timeout)
        await page.wait_for_timeout(4000)
        title = await page.title()
        text = await page.evaluate("() => document.body ? document.body.innerText : ''")
        links = await page.eval_on_selector_all(
            "a[href]",
            """(els) => els.map(a => [a.href, (a.innerText || '').trim().slice(0, 80)])""",
        )
        print("=" * 60)
        print("URL   :", page.url)
        print("TITLE :", title)
        print("-" * 60)
        print("TEXT  :")
        print(text[:4000])
        print("-" * 60)
        print("LINKS :")
        for href, txt in links[:80]:
            print(f"  {href}  | {txt}")
        print("=" * 60)
        await browser.close()


async def main() -> int:
    _fix_console_encoding()
    args = parse_args()

    if args.new_account:
        return create_account(args.new_account)

    # 配置解析：--account 优先于 --config（多账号多实例模式）
    account = args.account
    cfg_path: Path | None = Path(args.config) if args.config else None
    if account:
        err = validate_account_name(account)
        if err:
            print(f"[error] {err}")
            return 1
        acct_cfg = find_account_config(account)
        if acct_cfg is None:
            print(
                f"[error] 未找到账号配置 config.{account}.yaml。"
                f"请先运行: python main.py --new-account {account}"
            )
            return 1
        cfg_path = acct_cfg

    cfg = Config.load(cfg_path)
    if args.workers:
        cfg.workers = args.workers
    if args.headed:
        cfg.headless = False
    if args.login:
        # 登录必须能看见界面才能操作，强制有头
        cfg.headless = False
    logger = TeeLogger(cfg)
    logger.info("配置: workers=%s headless=%s poll_interval=%ss",
                cfg.workers, cfg.headless, cfg.poll_interval)
    if account:
        logger.info("多账号模式: account=%s config=%s", account, cfg_path.name)
        conflicts = check_isolation(cfg, account)
        if conflicts:
            logger.warning(
                "账号 %s 的配置未隔离文件路径: %s。多个实例同时运行会互相覆盖！"
                "建议重新生成: python main.py --new-account %s",
                account, ", ".join(conflicts), account,
            )

    if args.probe:
        await probe_page(cfg, logger, args.probe)
        return 0

    # 读取链接文件（登录前解析，把登录/会话域名对齐到链接域名）
    links_path = cfg.resolve(args.links or cfg.links_file)
    targets: list[Target] = []
    if links_path.exists():
        raw = links_path.read_text(encoding="utf-8").splitlines()
        targets = parse_targets(raw, cfg.base_url)
        _align_login_domain(cfg, targets, logger)
        if not args.login:
            if not targets:
                logger.error("链接文件中没有有效链接")
                return 1
            logger.info("解析到 %s 个目标（专栏/课程）", len(targets))
    elif not args.login:
        logger.error("链接文件不存在: %s（请把要刷的链接每行一个写入该文件）", links_path)
        return 1

    # 登录保障：校验已有登录态，无效则用有头浏览器重新登录（登录后自动继续）
    login_needed = not cfg.resolve(cfg.auth_file).exists()
    if not login_needed:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            try:
                ctx_factory = _make_ctx_factory(browser)
                login_needed = not await _validate_stored_state(ctx_factory, cfg, logger)
            finally:
                await browser.close()

    if login_needed:
        logger.info("登录态缺失或已失效，打开浏览器重新登录（有头窗口）...")
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=False)
            try:
                await ensure_login(_make_ctx_factory(browser), cfg, logger)
            finally:
                await browser.close()

    if args.login:
        logger.info("登录完成，退出")
        return 0

    store = ProgressStore(cfg)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=cfg.headless)
        try:
            stats = await run_batch(targets, cfg, logger, store, browser)
        finally:
            await browser.close()

    logger.info(
        "批次结束: done=%s expired=%s error=%s 日志: %s",
        stats.get("done", 0),
        stats.get("expired", 0),
        stats.get("error", 0),
        logger.log_file,
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
