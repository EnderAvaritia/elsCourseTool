"""日志工具：控制台输出 + 即时写盘文本日志。"""
from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

from .config import Config


class TeeLogger:
    """同时输出到控制台和日志文件的日志器。"""

    def __init__(self, cfg: Config):
        log_dir: Path = cfg.resolve(cfg.log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"run-{datetime.now():%Y%m%d-%H%M%S}.log"

        self._logger = logging.getLogger("elsCourseTool")
        self._logger.setLevel(logging.INFO)
        self._logger.handlers.clear()

        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        self._logger.addHandler(fh)

        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(fmt)
        self._logger.addHandler(ch)

        self.log_file = log_file

    def info(self, msg: str, *args) -> None:
        self._logger.info(msg, *args)

    def warning(self, msg: str, *args) -> None:
        self._logger.warning(msg, *args)

    def error(self, msg: str, *args) -> None:
        self._logger.error(msg, *args)
