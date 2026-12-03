"""进度持久化：断点续跑支持。"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path

from .config import Config

# 状态枚举
PENDING = "pending"
LEARNING = "learning"
DONE = "done"
ERROR = "error"
EXPIRED = "expired"  # 平台已结束/过期，无学习入口，无法学习（跳过且不再重试）


class ProgressStore:
    """线程/协程安全的进度存储，实时写盘。"""

    def __init__(self, cfg: Config):
        self.path: Path = cfg.resolve(cfg.progress_file)
        self._lock = threading.Lock()
        self.data: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.data = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get_status(self, url: str) -> str:
        with self._lock:
            return self.data.get(url, {}).get("status", PENDING)

    def set_status(self, url: str, status: str, note: str = "") -> None:
        with self._lock:
            self.data[url] = {
                "status": status,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
                "note": note,
            }
            self._save()

    def pending_urls(self, urls: list[str]) -> list[str]:
        """返回尚未完成（非 done/expired）的 url 列表，保持原顺序。"""
        return [u for u in urls if self.get_status(u) not in (DONE, EXPIRED)]
