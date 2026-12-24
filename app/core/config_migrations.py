"""配置版本迁移：按「版本号 + 有序迁移函数」升级 config.ini 结构。

约定：
- 版本号复用 app.__version__，记录的是「结构最后迁移到哪个版本」，不是「最后打开的软件版本」。
- 迁移函数必须幂等，不靠版本号做跳过判断；版本号写错或落后时仍能补跑。
- 只做加法与搬迁，不整份重建（config.ini 里是用户手填的 Token、路径、快捷键）。
- 迁移前备份到 <用户数据目录>/config_backups/config.ini.<旧版本号>，只保留最近 BACKUP_KEEP 份；
  不能放在 config.ini 旁边：备份含 Token，而 .gitignore 只忽略精确的 config.ini。
- STEPS 的键是「从这个版本升级上来」，函数名照抄版本号。
"""

from __future__ import annotations

import logging
import shutil
from typing import Callable

from app import __version__
from app.utils.paths import app_data_dir

log = logging.getLogger(__name__)

#: 版本号 / 备份标记所在的节
META_SECTION = "meta"
#: 盘上这份 config.ini 的结构最后迁移到的版本（只发版不改结构时不会更新）
KEY_VERSION = "config_version"

#: 备份目录名（在用户数据目录下，与 config.ini 分开）
BACKUP_DIR_NAME = "config_backups"
#: 最多保留几份备份（按版本号从新到旧）
BACKUP_KEEP = 3


# ---------- 迁移函数 ----------
# 每个迁移函数接收 Config 实例（只用 get/set/remove_option，不碰实现细节），必须幂等。


# ---------- 步骤表 ----------
# 键为升级前的版本号，值为从该版本升到下一版的迁移函数。


def _rename_option(cfg, section: str, old: str, new: str) -> None:
    """把旧键的值搬到新键并删除旧键；新键已存在时保留新值。幂等。"""
    if not cfg.has_option(section, old):
        return
    if not cfg.has_option(section, new):
        cfg.set(section, new, cfg.get(section, old, ""))
    cfg.remove_option(section, old)


def _migrate_1_1_3(cfg) -> None:
    """配置键更名：触发阈值 → 自动标记进度，达到阈值后 → 退出播放器。"""
    _rename_option(cfg, "monitor", "trigger_threshold", "mark_progress")
    _rename_option(cfg, "monitor", "exit_player_on_trigger", "exit_player_enabled")


STEPS: dict[str, Callable] = {
    "1.1.3": _migrate_1_1_3,
}


def _parse_version(text: str) -> tuple[int, ...]:
    """把 "1.0.0" 解析为 (1, 0, 0)，无法解析的段按 0 处理。

    不引入 packaging.version：这里只需要逐段比较新旧。
    """
    parts: list[int] = []
    for seg in (text or "").strip().split("."):
        try:
            parts.append(int(seg))
        except ValueError:
            parts.append(0)
    return tuple(parts) if parts else (0,)


def is_newer(a: str, b: str) -> bool:
    """版本 a 是否比 b 新（逐段比较，长度不同时补 0）。"""
    va, vb = _parse_version(a), _parse_version(b)
    n = max(len(va), len(vb))
    va += (0,) * (n - len(va))
    vb += (0,) * (n - len(vb))
    return va > vb


def backup_dir():
    """返回备份目录（不存在则创建）。"""
    d = app_data_dir() / BACKUP_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def backup_path(config_path, from_version: str):
    """返回 config.ini 对应的备份路径。

    不放在 config.ini 旁边：备份含 Token，见模块 docstring。
    """
    return backup_dir() / f"{config_path.name}.{from_version}"


def _prune_backups(config_name: str) -> None:
    """只保留最近 BACKUP_KEEP 份备份，多余的删除。

    按文件名里的版本号排序而非 mtime：copy2 保留源文件 mtime，同一份配置备份的 mtime 可能相同。
    """
    d = backup_dir()
    try:
        files = sorted(
            (p for p in d.glob(f"{config_name}.*") if p.is_file()),
            key=lambda p: _parse_version(p.name[len(config_name) + 1:]),
        )
    except OSError as e:              # 目录读不了就跳过清理，不影响启动
        log.warning("读取配置备份目录失败（跳过清理）：%s", e)
        return

    for old in files[:-BACKUP_KEEP]:
        try:
            old.unlink()
            log.info("清理旧配置备份：%s", old.name)
        except OSError as e:
            log.warning("清理旧配置备份失败：%s", e)


def mark_current(config) -> None:
    """把结构版本标成当前软件版本（全新配置 / 迁移完成时用），不存盘。"""
    config.set(META_SECTION, KEY_VERSION, __version__)


def run(config) -> bool:
    """执行配置结构迁移，返回是否真的做了迁移（调用方据此决定 save）。

    Args:
        config: 需提供 path、get / set / remove_option、has_section。

    Returns:
        执行了迁移为 True；同版本、降级（盘上版本更新）或 STEPS 为空时为 False。

    没有 config_version 的旧配置按最旧处理，所有幂等迁移都会跑一遍。
    """
    old = (config.get(META_SECTION, KEY_VERSION, "") or "").strip()
    if old and not is_newer(__version__, old):
        # 同版本或盘上更新：无需迁移（降级时尤其不能动）
        return False
    if not STEPS:
        # 没有结构迁移可做：不备份也不改版本号。
        return False

    old_label = old or "legacy"

    # 先备份再动：迁移中途出错时，用户至少还有原始文件
    dst = backup_path(config.path, old_label)
    try:
        if config.path.exists():
            shutil.copy2(config.path, dst)
            log.info("配置迁移前备份：%s", dst)
            _prune_backups(config.path.name)
    except OSError as e:              # 备份失败不该阻止程序启动
        log.warning("配置备份失败（继续迁移）：%s", e)

    # 依次执行所有步骤（按版本从旧到新）；步骤本身幂等，全跑一遍即可，
    # 不按版本号筛选，避免漏掉未记录版本的配置该跑的步骤。
    for step_version in sorted(STEPS, key=_parse_version):
        try:
            STEPS[step_version](config)
        except Exception as e:        # pragma: no cover - 防御性
            log.exception("配置迁移步骤 %s 失败（继续后续步骤）：%s",
                          step_version, e)

    mark_current(config)
    log.info("配置版本 %s → %s", old or "（未记录）", __version__)
    return True
