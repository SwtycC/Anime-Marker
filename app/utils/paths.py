"""统一路径管理（开发态 vs 打包态）。

- 用户数据（配置/库/封面/缩略图/字体/日志）：统一放 <project_root>/data/
    开发态 = 项目根；打包态 = exe 同级目录（便携式，数据跟 exe 走）
- 资源（图标/QSS）：
   开发态放项目根 resources/，打包后从 sys._MEIPASS 读取

注意：打包态数据写在 exe 同级，因此程序目录必须可写；
放到 Program Files 等受保护目录下会写入失败。

代码中所有 I/O 路径必须经本模块，禁止 Path(__file__).parent 拼接。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

APP_NAME = "AnimeMarker"


def is_frozen() -> bool:
    """是否在 PyInstaller 打包后运行。"""
    return getattr(sys, "frozen", False)


def project_root() -> Path:
    """项目根目录（开发态 = main.py 所在目录；打包态 = exe 所在目录）。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


def app_data_dir() -> Path:
    """用户数据目录。

    - 开发态：<project_root>/data
    - 打包态：<exe 同级>/data（便携式，数据随 exe 移动）
    """
    base = project_root() / "data"
    base.mkdir(parents=True, exist_ok=True)
    return base


def config_path() -> Path:
    """用户配置文件路径。"""
    if is_frozen():
        return app_data_dir() / "config.ini"
    # 开发态：项目根的 config.ini
    return project_root() / "config.ini"


def database_path() -> Path:
    return app_data_dir() / "anime.db"


def covers_dir() -> Path:
    p = app_data_dir() / "covers"
    p.mkdir(parents=True, exist_ok=True)
    return p


def thumbs_dir() -> Path:
    p = app_data_dir() / "thumbs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def fonts_dir() -> Path:
    """用户上传的字体目录：<data>/fonts。

    **必须放在用户数据目录**（而不是 resources/）：用户上传的字体
    属于个人数据，替换 exe / 覆盖安装时不应被清掉。
    """
    p = app_data_dir() / "fonts"
    p.mkdir(parents=True, exist_ok=True)
    return p



def logs_dir() -> Path:
    p = app_data_dir() / "logs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def update_temp_dir() -> Path:
    """自动更新安装包的临时下载目录（系统临时目录下，不进用户数据）。"""
    p = Path(tempfile.gettempdir()) / "AnimeMarker" / "update"
    p.mkdir(parents=True, exist_ok=True)
    return p


def resource_path(rel: str) -> Path:
    """资源文件路径（图标/QSS）。

    - 开发态：<project_root>/resources/<rel>
    - 打包态：<sys._MEIPASS>/resources/<rel>
    """
    if is_frozen():
        base = Path(getattr(sys, "_MEIPASS", os.path.abspath(".")))
    else:
        base = project_root()
    return base / "resources" / rel


def qml_dir() -> Path:
    """QML 界面文件目录。

    - 开发态：<project_root>/app/qml
    - 打包态：<sys._MEIPASS>/qml（见 anime_marker.spec 的 datas 映射）

    注意：QML 引擎加载**目录**（而非单个文件）才能让 qmldir 生效，
    因此这里返回目录本身，由调用方用 addImportPath() 注册。
    """
    if is_frozen():
        base = Path(getattr(sys, "_MEIPASS", os.path.abspath(".")))
        return base / "qml"
    return project_root() / "app" / "qml"


def third_party_licenses_path() -> Path:
    """第三方组件许可证说明的路径（开发态在项目根，打包态在 _MEIPASS 根）。"""
    if is_frozen():
        base = Path(getattr(sys, "_MEIPASS", os.path.abspath(".")))
    else:
        base = project_root()
    return base / "THIRD_PARTY_LICENSES.md"
