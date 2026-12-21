pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

// iconsBaseUrl / appMenu 是 Python 注入的上下文属性，qmllint 看不到它们。
// qmllint disable unqualified

// 「关于」小窗：版本号 / 作者 / 许可证 / 当前版本更新内容 / 仓库地址。
//
// 与 ConfirmDialog 同一个壳（`Window` + 自绘背景 + 主题色按钮），
// 而不是 `Window` 之外的另一种浮层 —— 项目里所有小窗都是这个形态，
// 混一种系统风格的小窗会在界面里"突出来"一块。
//
// **不放"检查更新"按钮**：那件事在状态栏「更多」菜单里，这里只做展示。
// 两个入口做同一件事，用户会怀疑它们结果不一样。
Window {
    id: dlg

    /// 版本号（由 Main.qml 传 appVersion，与状态栏那份同源）
    property string version: ""
    /// 当前版本的更新条目（由 Main.qml 传 appChangelog，来自 core/changelog.py）
    property var changelog: []

    /// 用户点了「全部版本」：打开更新日志小窗（由 Main.qml 接）
    signal historyRequested()

    width: 440
    height: 520
    minimumWidth: 380
    minimumHeight: 440
    modality: Qt.ApplicationModal
    title: "关于 Anime Marker"
    color: Theme.windowBg
    flags: Qt.Dialog | Qt.WindowCloseButtonHint | Qt.WindowTitleHint

    /// 打开小窗（外部调用）
    function open() {
        dlg.show()
        dlg.raise()
        dlg.requestActivate()
    }

    /// 清空小窗内全部可复制文本的选中（隐藏后再次打开不应残留选中）。
    function clearTextSelections(node) {
        if (!node)
            return
        if (typeof node.clearSelection === "function")
            node.clearSelection()
        const kids = node.children
        for (let i = 0; i < kids.length; ++i)
            clearTextSelections(kids[i])
    }

    onVisibleChanged: {
        if (!visible)
            clearTextSelections(contentItem)
    }

    // 点击小窗空白/静态文本时清空选中（TextEdit 失去焦点不会发生在非交互区域）
    MouseArea {
        anchors.fill: parent
        z: -1
        onPressed: dlg.clearTextSelections(dlg.contentItem)
    }

    /// 外部 SVG 图标基地址（由 Python 注入，见 QmlApp 的 iconsBaseUrl）。
    /// 单独用 qmlscene 预览本文件时该属性不存在，故做防御。
    readonly property string iconsBase: typeof iconsBaseUrl !== "undefined"
                                        ? iconsBaseUrl : ""

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: Theme.spacingXl
        spacing: Theme.spacingMd

        // 第一行：Logo 居中。
        // sourceSize 取 2 倍再缩小：SVG 先按 128px 解码，高分屏下边缘更干净。
        Image {
            Layout.alignment: Qt.AlignHCenter
            Layout.preferredWidth: 64
            Layout.preferredHeight: 64
            source: dlg.iconsBase ? dlg.iconsBase + "logo.svg" : ""
            sourceSize.width: 128
            sourceSize.height: 128
            fillMode: Image.PreserveAspectFit
            smooth: true
        }

        // 第二行：软件名居中
        Text {
            Layout.fillWidth: true
            horizontalAlignment: Text.AlignHCenter
            text: "Anime Marker"
            color: Theme.textPrimary
            font.pixelSize: Theme.fontLg
            font.bold: true
        }

        // 第三行：版本号居中
        CopyableText {
            Layout.fillWidth: true
            horizontalAlignment: Text.AlignHCenter
            text: "v" + dlg.version
            color: Theme.textTertiary
            font.pixelSize: Theme.fontSm
            persistentSelection: false
        }

        CopyableText {
            Layout.fillWidth: true
            text: "本地动漫媒体库管理：扫描入库、Bangumi 收藏同步、"
                  + "RSS 订阅下载、播放进度自动标记。"
            color: Theme.textSecondary
            font.pixelSize: Theme.fontSm
            wrapMode: TextEdit.Wrap
            persistentSelection: false
        }

        // 许可证：**必须列出来**。这个程序用了 PySide6（LGPL-3.0），
        // 分发二进制时要给出对应许可与获取途径；详情见随包的
        // THIRD_PARTY_LICENSES.md。
        Row {
            Layout.fillWidth: true
            spacing: 0

            Text {
                text: "第三方组件许可见 "
                color: Theme.textTertiary
                font.pixelSize: Theme.fontSm
            }

            Text {
                objectName: "aboutLicensesLink"
                text: "THIRD_PARTY_LICENSES.md"
                color: licensesMouse.containsMouse ? Theme.accentHover : Theme.accent
                font.pixelSize: Theme.fontSm
                font.underline: licensesMouse.containsMouse

                MouseArea {
                    id: licensesMouse
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: {
                        dlg.clearTextSelections(dlg.contentItem)
                        if (typeof appMenu !== "undefined" && appMenu)
                            appMenu.openThirdPartyLicenses()
                    }
                }
            }
        }

        // 当前版本的更新内容：框高随窗口伸缩，条目超出时滚动。
        RowLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacingXs
            spacing: Theme.spacingSm

            Text {
                Layout.fillWidth: true
                text: "更新内容"
                color: Theme.textPrimary
                font.pixelSize: Theme.fontMd
                font.bold: true
            }

            // 打开「更新日志」小窗查看全部版本
            Text {
                objectName: "aboutChangelogAllLink"
                text: "全部版本"
                color: allLinkMouse.containsMouse ? Theme.accentHover : Theme.accent
                font.pixelSize: Theme.fontSm
                font.underline: allLinkMouse.containsMouse

                MouseArea {
                    id: allLinkMouse
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: {
                        dlg.clearTextSelections(dlg.contentItem)
                        dlg.historyRequested()
                    }
                }
            }
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.minimumHeight: 96
            color: Theme.surfaceBg
            border.width: Theme.lineThin
            border.color: Theme.border
            radius: Theme.radiusMd
            clip: true

            Flickable {
                id: changelogFlick
                anchors.fill: parent
                anchors.margins: Theme.spacingMd
                clip: true
                contentWidth: width
                contentHeight: entriesList.implicitHeight
                boundsBehavior: Flickable.StopAtBounds
                ScrollBar.vertical: AppScrollBar {
                    policy: ScrollBar.AsNeeded
                    // 内容不超高时 Qt 仍会画出满高滑块，按实际溢出判断是否显示
                    visible: changelogFlick.contentHeight > changelogFlick.height
                }

                // 点击列表空白处清空选中；accepted=false 把按压交还 Flickable 拖拽滚动
                MouseArea {
                    width: changelogFlick.width
                    height: Math.max(changelogFlick.height, entriesList.implicitHeight)
                    z: -1
                    onPressed: function (mouse) {
                        dlg.clearTextSelections(dlg.contentItem)
                        mouse.accepted = false
                    }
                }

                ChangelogList {
                    id: entriesList
                    // 右侧留出滚动条宽度，长行换行时不钻到滑块底下
                    width: changelogFlick.width - Theme.spacingMd
                    entries: dlg.changelog
                }
            }

            Text {
                anchors.centerIn: parent
                visible: !dlg.changelog || dlg.changelog.length === 0
                text: "暂无更新说明"
                color: Theme.textTertiary
                font.pixelSize: Theme.fontSm
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingMd

            // 把按钮推到右侧（与原来的右下角布局一致）
            Item { Layout.fillWidth: true }

            AppButton {
                objectName: "aboutRepoBtn"
                text: "打开仓库"
                // 仓库地址由后端给（appMenu.openRepo 里写死一处）——
                // QML 不该知道站点地址，域名/仓库改名时只改一处。
                onClicked: {
                    dlg.clearTextSelections(dlg.contentItem)
                    if (typeof appMenu !== "undefined" && appMenu)
                        appMenu.openRepo()
                }
            }

            AppButton {
                objectName: "aboutCloseBtn"
                text: "关闭"
                variant: "primary"
                onClicked: {
                    dlg.clearTextSelections(dlg.contentItem)
                    dlg.close()
                }
            }
        }
    }
}
