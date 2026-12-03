"""配置加载模块：读取 config.yaml + 可选 config.local.yaml，CLI 参数覆盖。"""
from __future__ import annotations

from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Config:
    workers: int = 10
    poll_interval: float = 30.0
    headless: bool = True
    timeout: int = 30000
    login_wait: int = 300
    confirm_rounds: int = 2
    max_retries: int = 2
    fast_forward: bool = False
    auth_file: str = "auth.json"
    progress_file: str = "progress.json"
    links_file: str = "links.txt"
    log_dir: str = "logs"
    base_url: str = "https://elearningbluefe.e-chinalife.com"

    @classmethod
    def load(cls, config_path: Path | None = None) -> "Config":
        """加载配置：config.yaml 为基础 → config.local.yaml 覆盖 → 指定文件(如账号配置)再覆盖。

        多实例模式下，账号配置(config.<name>.yaml)只写需要隔离的文件路径，
        其余配置项自动继承 config.yaml。
        """
        paths = [PROJECT_ROOT / "config.yaml"]
        local = PROJECT_ROOT / "config.local.yaml"
        if local.exists():
            paths.append(local)
        if config_path is not None:
            paths.append(config_path)

        data: dict[str, Any] = {}
        for p in paths:
            if p.exists():
                loaded = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                data.update(loaded)

        valid_keys = {f.name for f in fields(cls)}
        unknown = set(data) - valid_keys
        if unknown:
            print(f"[config] 警告: 配置文件中存在未知字段: {sorted(unknown)}")

        cfg = cls(**{k: v for k, v in data.items() if k in valid_keys})
        return cfg

    @property
    def root(self) -> Path:
        return PROJECT_ROOT

    def resolve(self, rel_path: str) -> Path:
        """把相对路径解析到项目根目录下（保证不写到系统盘）。"""
        p = Path(rel_path)
        if not p.is_absolute():
            p = self.root / p
        return p
