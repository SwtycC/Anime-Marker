pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

// 「更新日志」小窗：按版本从新到旧列出全部改动。
// 数据与「关于」小窗同源（core/changelog.py），条目共用 ChangelogList 渲染。
Window {
    id: dlg

    /// 全部版本条目（由 Main.qml 传 appChangelogHistory），
    /// 每项形如 { version: "1.1.4", entries: ["…"] }，新版本在前
    property var history: []

    width: 440
    height: 560
    minimumWidth: 380
    minimumHeight: 460
    modality: Qt.ApplicationModal
    title: "更新日志"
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

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: Theme.spacingXl
        spacing: Theme.spacingMd

        Text {
            Layout.fillWidth: true
            text: "更新日志"
            color: Theme.textPrimary
            font.pixelSize: Theme.fontLg
            font.bold: true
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
                id: listFlick
                anchors.fill: parent
                anchors.margins: Theme.spacingMd
                clip: true
                contentWidth: width
                contentHeight: historyColumn.implicitHeight
                boundsBehavior: Flickable.StopAtBounds
                ScrollBar.vertical: AppScrollBar {
                    policy: ScrollBar.AsNeeded
                    // 内容不超高时 Qt 仍会画出满高滑块，按实际溢出判断是否显示
                    visible: listFlick.contentHeight > listFlick.height
                }

                // 点击列表空白处清空选中；accepted=false 把按压交还 Flickable 拖拽滚动
                MouseArea {
                    width: listFlick.width
                    height: Math.max(listFlick.height, historyColumn.implicitHeight)
                    z: -1
                    onPressed: function (mouse) {
                        dlg.clearTextSelections(dlg.contentItem)
                        mouse.accepted = false
                    }
                }

                Column {
                    id: historyColumn
                    // 右侧留出滚动条宽度，长行换行时不钻到滑块底下
                    width: listFlick.width - Theme.spacingMd
                    spacing: Theme.spacingLg

                    Repeater {
                        model: dlg.history

                        delegate: Column {
                            id: versionSection
                            required property var modelData

                            width: historyColumn.width
                            spacing: Theme.spacingSm

                            CopyableText {
                                width: parent.width
                                height: implicitHeight
                                text: "v" + versionSection.modelData.version
                                color: Theme.textPrimary
                                font.pixelSize: Theme.fontMd
                                font.bold: true
                                persistentSelection: false
                            }

                            ChangelogList {
                                width: versionSection.width
                                entries: versionSection.modelData.entries
                            }
                        }
                    }
                }
            }

            Text {
                anchors.centerIn: parent
                visible: !dlg.history || dlg.history.length === 0
                text: "暂无更新记录"
                color: Theme.textTertiary
                font.pixelSize: Theme.fontSm
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingMd

            // 把按钮推到右侧
            Item { Layout.fillWidth: true }

            AppButton {
                objectName: "changelogCloseBtn"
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
