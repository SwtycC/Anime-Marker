"""Anime Marker 程序入口（QML 界面）。

启动顺序：
0. 单实例检查
1. 配置日志（必须在所有 logging.getLogger() 之前）
2. QApplication（QML 也需要 QApplication，不是 QGuiApplication）
3. 加载配置
4. 读取主题配置并注入 Theme 单例
5. 创建 QQmlApplicationEngine，注册 QML 导入路径与桥接层
6. 加载 Main.qml
"""

from __future__ import annotations

import logging
import os
import sys


def _force_basic_controls_style() -> None:
    """强制 QtQuick Controls 使用 Basic 风格，而非系统原生风格。

    **必须在导入 QmlApp（进而导入 QtQuick.Controls 相关模块）之前设置**，
    否则 `QQuickStyle.setStyle()` 会因控件已实例化而无效。

    改为 Basic 后所有控件均可自由定制，且外观在各平台一致。
    """
    os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")


# 顺序关键：先设风格，再导入应用模块（模块导入在 main() 内）
_force_basic_controls_style()


def main() -> int:
    # 0. 单实例：已有实例时按设置聚焦/提示后直接退出，不导入业务模块
    from app.utils.single_instance import acquire_single_instance

    if not acquire_single_instance():
        return 0

    # 以下导入故意放在单实例检查之后
    from app.core.config import Config
    from app.qml_app import QmlApp
    from app.utils.logger import setup_logging
    from app.utils.paths import app_data_dir

    # 1. 日志（必须在任何 logging.getLogger() 之前）
    setup_logging(app_data_dir() / "logs")

    # 1.1 版本号：排障时第一件事就是确认用户跑的是哪个版本。
    # 放在日志初始化之后、其它模块产生日志之前，保证它是日志的第一行。
    from app import __version__

    logging.getLogger("main").info("Anime Marker v%s 启动", __version__)

    # 2. 配置（首次运行会按 DEFAULTS 生成 config.ini）
    config = Config()

    # 3. 启动 QML 应用
    app = QmlApp(config)
    try:
        return app.run(sys.argv)
    finally:
        app.shutdown()


if __name__ == "__main__":
    sys.exit(main())
