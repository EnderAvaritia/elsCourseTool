"""并发调度：单浏览器多标签页，信号量限流，断点续跑。"""
from __future__ import annotations

import asyncio
from collections import Counter

from playwright.async_api import Browser, BrowserContext

from .config import Config
from .auth import session_restore_init_script
from .learner import learn_course
from .links import Target, expand_column
from .logger import TeeLogger
from .progress import DONE, ERROR, EXPIRED, LEARNING, PENDING, ProgressStore


async def _collect_course_urls(
    targets: list[Target], cfg: Config, logger: TeeLogger, browser: Browser
) -> list[str]:
    """把专栏目标展开为课程 URL 列表；单课程目标直接保留。"""
    urls: list[str] = []
    seen: set[str] = set()
    for t in targets:
        if t.kind == "column":
            logger.info("展开专栏: %s", t.url)
            ctx = await _open_context(browser, cfg, logger)
            page = await ctx.new_page()
            try:
                courses = await expand_column(page, t.url, cfg)
                for c in courses:
                    if c.url not in seen:
                        seen.add(c.url)
                        urls.append(c.url)
                logger.info("专栏共 %s 门课", len(courses))
            finally:
                await ctx.close()
        else:
            if t.url not in seen:
                seen.add(t.url)
                urls.append(t.url)
    return urls


async def _open_context(browser: Browser | None, cfg: Config, logger: TeeLogger) -> BrowserContext:
    """新建一个 browser context（storage state 自动带入登录态）。"""
    assert browser is not None
    ctx = await browser.new_context(
        storage_state=str(cfg.resolve(cfg.auth_file)),
        viewport={"width": 1366, "height": 768},
        locale="zh-CN",
    )
    # 把 localStorage 备份的 sessionStorage（认证 token）注入到每个页面
    await ctx.add_init_script(session_restore_init_script())
    return ctx


async def _learn_one(
    browser: Browser,
    url: str,
    cfg: Config,
    store: ProgressStore,
    logger: TeeLogger,
    semaphore: asyncio.Semaphore,
) -> str:
    """刷一门课（受信号量限流）。"""
    async with semaphore:
        ctx = await _open_context(browser, cfg, logger)
        page = await ctx.new_page()
        try:
            status = await learn_course(page, url, cfg, logger)
        finally:
            await ctx.close()
        if status == "done":
            store.set_status(url, DONE, note="learned")
        elif status == "expired":
            store.set_status(url, EXPIRED, note="course ended/expired")
        elif status == "error":
            prev = store.get_status(url)
            retries = 0
            if prev == LEARNING:
                retries = 1  # 前次学习中中断，本次失败不再重试
            if retries >= cfg.max_retries:
                store.set_status(url, ERROR, note="failed after retries")
            else:
                store.set_status(url, PENDING, note="retry next run")
        return status


async def run_batch(
    targets: list[Target],
    cfg: Config,
    logger: TeeLogger,
    store: ProgressStore,
    browser: Browser,
) -> dict:
    """执行整批刷课，返回汇总统计。"""
    urls = await _collect_course_urls(targets, cfg, logger, browser)
    urls = store.pending_urls(urls)
    if not urls:
        logger.info("没有待刷课程（全部已完成或已跳过）")
        return Counter()

    logger.info("待刷课程 %s 门，并发 %s 路", len(urls), cfg.workers)
    semaphore = asyncio.Semaphore(cfg.workers)

    for url in urls:
        store.set_status(url, LEARNING, note="started")

    results = await asyncio.gather(
        *[_learn_one(browser, u, cfg, store, logger, semaphore) for u in urls]
    )
    stats = Counter(results)
    return stats
