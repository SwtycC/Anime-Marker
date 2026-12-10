"""Anime Marker 应用包。

项目代码组织：
- app.qml        视图层（QML 界面，见 §5.12）
- app.bridges    QML ↔ Python 桥接层（library / scanner / settings / player）
- app.core       业务逻辑（scanner / matcher / bangumi_api / monitor /
                 launcher / database / config / rss_* / qbittorrent_api）
- app.utils      工具（paths / logger / cover_cache / title_parser / bgm_log …）

入口：`python main.py`（`run_qml.py` 为兼容转发）。
"""

__version__ = "1.1.2"

# Bangumi API 要求的 User-Agent。
#
# 官方规定（https://github.com/bangumi/api/blob/master/docs-raw/user%20agent.md）：
#   - 非浏览器的调用方必须带「**开发者个人 ID** + 应用名」；
#   - 开源项目请附项目主页；分发的应用请带版本号；
#   - **明确点名禁止** `Bangumi/1.0` 这种"应用名 + 版本号"的写法，
#     以及各种请求库的默认 UA（可能被直接禁用）。
# 形状：`<开发者ID>/<应用名>/<版本> (<项目主页>)`
USER_AGENT = (
    f"SwtycC/Anime-Marker/{__version__} "
    "(https://github.com/SwtycC/Anime-Marker)"
)
