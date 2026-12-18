import QtQuick

// appMenu 是 Python 注入的上下文属性，qmllint 看不到它；本文件所有引用都归它。
// qmllint disable unqualified

// 「发现新版本」小窗：应用内下载安装包 → 校验 → 启动静默安装并重启。
//
// 状态与动作全部来自 appMenu（updateState / updateProgress / updateError），
// 本组件只负责展示和转发点击。壳与 ConfirmDialog / AboutDialog 相同。
Window {
    id: dlg

    /// 当前展示的远端版本号（open(tag) 传入）
    property string tag: ""

    readonly property bool hasMenu: typeof appMenu !== "undefined" && appMenu
    // idle | downloading | ready | installing | failed
    readonly property string state: hasMenu ? appMenu.updateState : "idle"
    // 0.0 ~ 1.0；总量未知时为 -1
    readonly property real progress: hasMenu ? appMenu.updateProgress : -1
    readonly property string errorText: hasMenu ? appMenu.updateError : ""
    readonly property bool installSupported: hasMenu ? appMenu.installSupported : false

    width: 480
    height: 268
    minimumWidth: 420
    minimumHeight: 250
    modality: Qt.ApplicationModal
    title: "发现新版本"
    color: Theme.windowBg
    flags: Qt.Dialog | Qt.WindowCloseButtonHint | Qt.WindowTitleHint

    /// 打开小窗（外部调用）
    function open(tagText) {
        dlg.tag = String(tagText || "")
        dlg.show()
        dlg.raise()
        dlg.requestActivate()
    }

    // 下载中直接关窗 = 取消下载，避免后台悄悄把上百 MB 拉完
    onClosing: function (close) {
        if (dlg.state === "downloading" && dlg.hasMenu)
            appMenu.cancelUpdateDownload()
    }

    Column {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.margins: Theme.spacingXl
        spacing: Theme.spacingMd

        Text {
            width: parent.width
            text: "发现新版本 " + (dlg.tag !== "" ? dlg.tag : "")
            color: Theme.textPrimary
            font.pixelSize: Theme.fontLg
            font.bold: true
            elide: Text.ElideRight
        }

        Text {
            width: parent.width
            text: "当前版本 v" + (dlg.hasMenu ? appMenu.version : "")
                  + "。更新包将从 GitHub 下载并自动安装，完成后程序会重启；"
                  + "配置与媒体库数据不受影响。"
            color: Theme.textSecondary
            font.pixelSize: Theme.fontMd
            lineHeight: 1.4
            wrapMode: Text.WordWrap
        }

        // ---- 状态区：不同状态高度固定在同一位置，避免按钮跟着跳 ----
        Item {
            width: parent.width
            height: 48

            // 下载中：进度条 + 百分比
            Column {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                visible: dlg.state === "downloading"
                spacing: Theme.spacingSm

                Rectangle {
                    objectName: "updateDialogProgressTrack"
                    width: parent.width
                    height: 6
                    radius: 3
                    color: Theme.surfaceAlt
                    border.width: Theme.lineThin
                    border.color: Theme.border

                    Rectangle {
                        objectName: "updateDialogProgressFill"
                        width: parent.width * Math.max(0, dlg.progress)
                        height: parent.height
                        radius: parent.radius
                        color: Theme.accent
                        visible: dlg.progress >= 0
                    }
                }

                Text {
                    objectName: "updateDialogProgressText"
                    width: parent.width
                    text: dlg.progress >= 0
                          ? ("正在下载更新包… " + Math.round(dlg.progress * 100) + "%")
                          : "正在下载更新包…"
                    color: Theme.textSecondary
                    font.pixelSize: Theme.fontSm
                }
            }

            Text {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                visible: dlg.state === "idle"
                text: "点击「下载并安装」开始更新。"
                color: Theme.textTertiary
                font.pixelSize: Theme.fontSm
                wrapMode: Text.WordWrap
            }

            Text {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                visible: dlg.state === "ready"
                text: dlg.installSupported
                      ? "下载并校验完成，点击「立即安装并重启」完成更新。"
                      : "下载并校验完成。当前是开发环境，无法原地安装，请打开发布页手动下载。"
                color: Theme.successColor
                font.pixelSize: Theme.fontSm
                lineHeight: 1.4
                wrapMode: Text.WordWrap
            }

            Text {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                visible: dlg.state === "failed"
                text: dlg.errorText !== "" ? dlg.errorText : "更新失败"
                color: Theme.dangerColor
                font.pixelSize: Theme.fontSm
                lineHeight: 1.4
                wrapMode: Text.WordWrap
            }

            Text {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                visible: dlg.state === "installing"
                text: "正在启动安装程序，程序即将重启…"
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSm
                wrapMode: Text.WordWrap
            }
        }

        // 下载中 / 初始态的手动兜底入口；下载中点击会先取消当前下载再跳转
        Item {
            objectName: "updateDialogReleaseLink"
            visible: dlg.state === "idle" || dlg.state === "downloading"
            width: linkRow.implicitWidth
            height: linkRow.implicitHeight

            Row {
                id: linkRow
                spacing: 0

                Text {
                    text: "下载太慢？"
                    color: Theme.textTertiary
                    font.pixelSize: Theme.fontSm
                }

                Text {
                    text: "打开发布页"
                    color: linkMouse.containsMouse ? Theme.accentHover : Theme.accent
                    font.pixelSize: Theme.fontSm
                    font.underline: linkMouse.containsMouse
                }
            }

            MouseArea {
                id: linkMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: {
                    if (!dlg.hasMenu)
                        return
                    if (dlg.state === "downloading")
                        appMenu.cancelUpdateDownload()
                    appMenu.openReleasePage()
                }
            }
        }
    }

    Row {
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.margins: Theme.spacingXl
        spacing: Theme.spacingMd

        AppButton {
            objectName: "updateDialogCancelBtn"
            visible: dlg.state === "downloading"
            text: "取消下载"
            onClicked: {
                if (dlg.hasMenu)
                    appMenu.cancelUpdateDownload()
                dlg.close()
            }
        }

        AppButton {
            objectName: "updateDialogReleaseBtn"
            visible: dlg.state === "failed"
                     || (dlg.state === "ready" && !dlg.installSupported)
            text: "打开发布页"
            onClicked: if (dlg.hasMenu) appMenu.openReleasePage()
        }

        AppButton {
            objectName: "updateDialogLaterBtn"
            visible: dlg.state === "idle" || dlg.state === "ready"
                     || dlg.state === "failed"
            text: dlg.state === "ready" ? "稍后" : "关闭"
            onClicked: dlg.close()
        }

        AppButton {
            objectName: "updateDialogDownloadBtn"
            visible: dlg.state === "idle"
            text: "下载并安装"
            variant: "primary"
            onClicked: if (dlg.hasMenu) appMenu.startUpdateDownload()
        }

        AppButton {
            objectName: "updateDialogRetryBtn"
            visible: dlg.state === "failed"
            text: "重试"
            variant: "primary"
            onClicked: if (dlg.hasMenu) appMenu.startUpdateDownload()
        }

        AppButton {
            objectName: "updateDialogInstallBtn"
            visible: dlg.state === "ready" && dlg.installSupported
            text: "立即安装并重启"
            variant: "primary"
            onClicked: if (dlg.hasMenu) appMenu.installUpdate()
        }
    }
}
