"""多账号支持（多实例模式）：每个账号一份独立配置，开多个终端各跑各的实例。

约定：
- 账号配置文件名：config.<name>.yaml（name 只允许字母/数字/下划线/连字符）
- 账号配置只覆盖需要隔离的文件路径（auth/progress/links/log_dir），
  其余配置项通过 Config.load 逐层合并自动继承 config.yaml
- 链接文件：links.<name>.txt
- 隔离原则：多个实例同时运行时，任何文件路径不得重叠，否则互相覆盖
"""
from __future__ import annotations

import re
from pathlib import Path

from .config import Config, PROJECT_ROOT

# 账号名约束：字母/数字开头，后续可含字母/数字/下划线/连字符，最长 32 字符
ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

# 多实例之间必须隔离的四个文件路径配置项
ISOLATED_FIELDS = ("auth_file", "progress_file", "links_file", "log_dir")


def validate_account_name(name: str) -> str | None:
    """校验账号名，合法返回 None，否则返回错误信息。"""
    if not ACCOUNT_NAME_RE.fullmatch(name):
        return (
            f"账号名不合法: {name!r}（只允许字母/数字/下划线/连字符，"
            "字母或数字开头，最长 32 字符）"
        )
    return None


def account_config_path(name: str) -> Path:
    """账号配置文件路径：config.<name>.yaml。"""
    return PROJECT_ROOT / f"config.{name}.yaml"


def find_account_config(name: str) -> Path | None:
    """查找账号配置文件，不存在返回 None。"""
    p = account_config_path(name)
    return p if p.exists() else None


def scaffold_account(name: str) -> tuple[Path, Path]:
    """生成账号配置文件与链接文件模板，返回 (config_path, links_path)。

    仅写入需要隔离的四个文件路径，其余继承 config.yaml。
    配置文件已存在时抛 FileExistsError，绝不覆盖。
    """
    err = validate_account_name(name)
    if err:
        raise ValueError(err)

    cfg_path = account_config_path(name)
    if cfg_path.exists():
        raise FileExistsError(f"账号配置已存在，未覆盖: {cfg_path}")

    links_path = PROJECT_ROOT / f"links.{name}.txt"
    cfg_path.write_text(
        f"""# 账号 {name} 独立配置（多实例模式）
# 未覆盖的配置项自动继承 config.yaml（并发数/轮询间隔/无头模式等）
# 下面四项必须与其它账号隔离，避免多个实例同时运行时互相覆盖
auth_file: auth.{name}.json
progress_file: progress.{name}.json
links_file: links.{name}.txt
log_dir: logs/{name}
""",
        encoding="utf-8",
    )
    if not links_path.exists():
        links_path.write_text(
            f"# 账号 {name} 的刷课链接，每行一个（专栏或单课程均可）\n",
            encoding="utf-8",
        )
    return cfg_path, links_path


def check_isolation(cfg: Config, name: str) -> list[str]:
    """检查账号配置的四个文件路径是否与默认账号冲突，返回冲突的配置项名。

    冲突意味着该账号未隔离文件，多个实例同时运行会互相覆盖登录态/进度/日志。
    """
    default_cfg = Config()
    conflicts = []
    for field in ISOLATED_FIELDS:
        if cfg.resolve(getattr(cfg, field)) == default_cfg.resolve(
            getattr(default_cfg, field)
        ):
            conflicts.append(field)
    return conflicts
