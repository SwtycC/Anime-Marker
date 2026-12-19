# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 单目录打包配置。

构建命令：
    pip install -r requirements-dev.txt
    pyinstaller anime_marker.spec --noconfirm --clean

产物：dist/AnimeMarker/AnimeMarker.exe + 依赖目录
"""

import os
import re

from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

block_cipher = None


def _read_app_version():
    """版本号唯一源头是 app/__init__.py；不 import，避免副作用。"""
    init_py = os.path.join(SPECPATH, 'app', '__init__.py')
    with open(init_py, encoding='utf-8') as fp:
        match = re.search(
            r'^__version__\s*=\s*[\'"]([^\'"]+)[\'"]\s*$', fp.read(), re.M
        )
    if match is None:
        raise SystemExit(f'[spec] 从 {init_py} 读取 __version__ 失败')
    return match.group(1)


_app_version = _read_app_version()
try:
    _version_quad = tuple(int(part) for part in _app_version.split('.'))
except ValueError:
    raise SystemExit(f'[spec] __version__ 必须是纯数字点分（当前：{_app_version}）')
_version_quad = (_version_quad + (0, 0, 0, 0))[:4]

# 不落 version_info.txt，避免过期构建中间物。
version_info = VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=_version_quad,
        prodvers=_version_quad,
        mask=0x3F,
        flags=0x0,
        OS=0x40004,       # VOS_NT_WINDOWS32
        fileType=0x1,     # VFT_APP
        subtype=0x0,
        date=(0, 0),
    ),
    kids=[
        StringFileInfo([
            StringTable('040904B0', [  # en-US, Unicode；值本身可以是中文
                StringStruct('CompanyName', 'SwtycC'),
                StringStruct('FileDescription', 'Anime Marker'),
                StringStruct('FileVersion', '.'.join(map(str, _version_quad))),
                StringStruct('InternalName', 'AnimeMarker'),
                StringStruct('LegalCopyright', 'Copyright © 2026 SwtycC, MIT License'),
                StringStruct('OriginalFilename', 'AnimeMarker.exe'),
                StringStruct('ProductName', 'Anime Marker'),
                StringStruct('ProductVersion', _app_version),
            ]),
        ]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])]),
    ],
)

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('resources/icons', 'resources/icons'),
        # 应用图标（EXE 图标 + 运行时窗口/任务栏图标）。它在 resources 根下、
        # 不在 icons/ 里，必须单列。
        ('resources/app.ico', 'resources'),
        # 海报圆角遮罩。MultiEffect 靠它把封面裁成"上圆下直"，漏了四角变直角。
        ('resources/poster_mask.png', 'resources'),
        # 离线帮助页（状态栏「更多 → 帮助」用系统浏览器打开）。
        ('resources/help.html', 'resources'),
        # 内置字体（设置页「字体」下拉）。漏了只是少一项，不报错。
        ('resources/fonts', 'resources/fonts'),
        # QML 界面。.qml 运行时加载，静态分析发现不了，必须显式打包。
        ('app/qml', 'qml'),
        # 许可证索引与全文。PySide6 是 LGPL-3.0，分发二进制必须随附。
        ('LICENSE', '.'),
        ('LICENSE.zh-CN.txt', '.'),
        ('THIRD_PARTY_LICENSES.md', '.'),
        ('licenses', 'licenses'),
        # 注：界面已全量迁移到 QML，不再需要样式表资源。
    ],
    hiddenimports=[
        'PySide6.QtSvg',
        'PySide6.QtSvgWidgets',
        'PySide6.QtQml',
        'PySide6.QtQuick',
        'PySide6.QtQuickControls2',
        'sqlite3',
        'win32gui',
        'win32con',
        # Token 的 DPAPI 加解密。
        'win32crypt',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 排除其它 Qt 绑定：Conda 里常同时装着 PyQt5，PyInstaller 会因"多个 Qt 绑定"
    # 直接中止打包。其余是体积裁剪：conda 的 hook 会顺带拉进 numpy/Tcl-Tk。
    excludes=[
        'PyQt5',
        'PyQt6',
        'PySide2',
        'tkinter',
        'numpy',
        'scipy',
        'pandas',
        'matplotlib',
        'PySide6.QtWebEngineCore',
        'PySide6.QtWebEngineQuick',
        'PySide6.QtWebChannel',
        'PySide6.QtWebSockets',
        'PySide6.QtPdf',
        'PySide6.QtPdfQuick',
        'PySide6.QtTest',
        'PySide6.QtQuickTest',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# ---------------------------------------------------------------------------
# 体积裁剪：按目标路径前缀过滤 TOC，打包时不再复制，源文件一行不动。
_PRUNE_PREFIXES = (
    # conda 数学库 / OpenMP / MPI
    'mkl', 'libiomp', 'omptarget', 'msmpi', 'tbb',
    # 未使用的 Qt 模块
    'qt6webengine', 'qt6webchannel', 'qt6websockets',
    'qt6pdf', 'qt6quicktest', 'qt6test',
    # Tcl/Tk
    'tcl', 'tk86', '_tcl_data', '_tk_data', '_tkinter',
    # numpy 残留（excludes 已挡模块，这里清 DLL / dist-info）
    'numpy',
    # 对应的 QML 模块目录
    'pyside6/qml/qtwebengine', 'pyside6/qml/qtwebchannel',
    'pyside6/qml/qtwebsockets', 'pyside6/qml/qttest',
    'pyside6/qml/qmltime',
    # 未使用的 Controls 样式。保留 Basic 与 Material（impl/ 和根级 qmldir 二者
    # 共享，不能删）；每个样式目录含 QML 与 *styleplugin.dll，一并去掉。
    'pyside6/qml/qtquick/controls/fluentwinui3',
    'pyside6/qml/qtquick/controls/fusion',
    'pyside6/qml/qtquick/controls/imagine',
    'pyside6/qml/qtquick/controls/universal',
    'pyside6/qml/qtquick/controls/windows',
    # Qt Designer 设计态资源，运行时不加载。
    'pyside6/qml/qtquick/controls/designer',
)


def _prune_toc(toc):
    """丢掉目标路径以 _PRUNE_PREFIXES 开头的条目。"""
    kept = []
    for name, src, kind in toc:
        if str(name).replace('\\', '/').lower().startswith(_PRUNE_PREFIXES):
            continue
        kept.append((name, src, kind))
    return kept


_toc_before = len(a.binaries) + len(a.datas)
a.binaries = _prune_toc(a.binaries)
a.datas = _prune_toc(a.datas)
print(f'[spec] 体积裁剪：TOC {_toc_before} -> '
      f'{len(a.binaries) + len(a.datas)} 个条目')

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='AnimeMarker',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # 关闭 UPX：压缩后的 DLL 启动要先解压，拖慢冷启动且易被误报；
    # 本机没装 UPX 时它是静默跳过，显式关掉避免换机器后回退。
    upx=False,
    console=False,            # GUI 应用，不开控制台
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    # 应用图标（多尺寸 ICO，与 datas 里那份是同一文件）。
    icon='resources/app.ico',
    # 属性页字段，见文件头的 version_info。
    version=version_info,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,                # 与 EXE 保持一致，理由见上。
    name='AnimeMarker',
)
