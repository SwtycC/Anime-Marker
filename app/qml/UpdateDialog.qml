import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

// appMenu 是 Python 注入的上下文属性，qmllint 看不到它；本文件所有引用都归它。
// qmllint disable unqualified

// 「检查更新」小窗：先展示查询中，再按结果展示新版下载 / 已是最新 / 失败。
// 状态与动作全部来自 appMenu（updateCheckState / updateState / updateProgress），
// 本组件只负责展示和转发点击。壳与 ConfirmDialog / AboutDialog 相同。
Window {
    id: dlg

    /// 发现新版时的远端版本号（updatePrompt 传入）
    property string tag: ""

    readonly property bool hasMenu: typeof appMenu !== "undefined" && appMenu
    // 手动检查阶段：idle | checking | latest | available | available_external | no_release | failed
    readonly property string checkState: hasMenu ? appMenu.updateCheckState : "idle"
    // 下载状态：idle | downloading | ready | installing | failed
    readonly property string downloadState: hasMenu ? appMenu.updateState : "idle"
    // 0.0 ~ 1.0；总量未知时为 -1
    readonly property real progress: hasMenu ? appMenu.updateProgress : -1
    readonly property string downloadError: hasMenu ? appMenu.updateError : ""
    readonly property string checkError: hasMenu ? appMenu.updateCheckError : ""
    readonly property bool installSupported: hasMenu ? appMenu.installSupported : false
    readonly property string version: hasMenu ? appMenu.version : ""
    // 新版 Release 的「更新内容」小节（Markdown）及来源状态
    readonly property string notes: hasMenu ? appMenu.updateNotes : ""
    readonly property string notesState: hasMenu ? appMenu.updateNotesState : ""
    readonly property string notesHtml: notesToHtml(notes)
    readonly property bool showNotes: checkState === "available"
                                      || checkState === "available_external"
    readonly property string notesHint: {
        if (notesState === "rate_limited")
            return "更新内容未能加载：GitHub 接口限流，可前往发布页查看。"
        if (notesState === "empty")
            return "该版本发布未填写更新内容，可前往发布页查看。"
        return "暂无更新内容，可前往发布页查看。"
    }

    // 展示阶段：有新版且可应用内更新时由下载状态驱动，其余由检查阶段决定
    readonly property string view: {
        if (!hasMenu)
            return "checking"
        if (checkState === "available") {
            if (downloadState === "downloading" || downloadState === "ready"
                    || downloadState === "installing")
                return downloadState
            return downloadState === "failed" ? "download_failed" : "available_idle"
        }
        if (checkState === "available_external")
            return "external"
        if (checkState === "failed")
            return "check_failed"
        if (checkState === "latest" || checkState === "no_release")
            return checkState
        return "checking"
    }

    width: 480
    height: showNotes ? (notes !== "" ? 440 : 340) : 268
    minimumWidth: 420
    minimumHeight: 250
    modality: Qt.ApplicationModal
    title: view === "latest" ? "已是最新版本"
           : (view === "available_idle" || view === "downloading" || view === "ready"
              || view === "installing" || view === "download_failed" || view === "external")
             ? "发现新版本" : "检查更新"
    color: Theme.windowBg
    flags: Qt.Dialog | Qt.WindowCloseButtonHint | Qt.WindowTitleHint

    /// 打开小窗（外部调用；传 tag 表示已发现的新版本号）
    function open(tagText) {
        dlg.tag = String(tagText || "")
        dlg.show()
        dlg.raise()
        dlg.requestActivate()
    }

    function escapeHtml(s) {
        return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    }

    function inlineMarkdown(s) {
        let out = escapeHtml(s)
        out = out.replace(/\[([^\]]+)\]\(([^)]+)\)/g, "<a href=\"$2\">$1</a>")
        out = out.replace(/`([^`]+)`/g,
                          "<span style=\"font-family:'Consolas','Courier New',monospace;\">$1</span>")
        out = out.replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
        return out
    }

    // 列表缩进对齐「更新日志」的悬挂缩进（ChangelogList：margin-left 16px / text-indent -12px），
    // MarkdownText 自带的列表缩进比其它正文更靠右。
    function notesToHtml(source) {
        const lines = String(source || "").split(/\r?\n/)
        const accent = String(Theme.accent)
        const textColor = String(Theme.textSecondary)
        const parts = []
        for (let i = 0; i < lines.length; ++i) {
            let line = lines[i].trim()
            if (line === "")
                continue
            if (line.startsWith("#")) {
                line = line.replace(/^#+\s*/, "")
                parts.push("<p style=\"margin-top:0; margin-bottom:6px; color:"
                           + textColor + ";\"><b>" + inlineMarkdown(line) + "</b></p>")
                continue
            }
            let marker = ""
            let body = line
            if (line.startsWith("- ") || line.startsWith("* ")) {
                marker = "•"
                body = line.slice(2)
            } else {
                const m = line.match(/^(\d+)\.\s+(.*)$/)
                if (m) {
                    marker = m[1]
                    body = m[2]
                }
            }
            if (marker !== "") {
                parts.push("<p style=\"margin-top:0; margin-bottom:6px; margin-left:16px; "
                           + "text-indent:-12px;\">"
                           + "<span style=\"color:" + accent + ";\">" + marker + "</span>"
                           + "&nbsp;&nbsp;"
                           + "<span style=\"color:" + textColor + ";\">"
                           + inlineMarkdown(body) + "</span></p>")
                continue
            }
            parts.push("<p style=\"margin-top:0; margin-bottom:6px; color:"
                       + textColor + ";\">" + inlineMarkdown(line) + "</p>")
        }
        return parts.join("")
    }

    // 下载中直接关窗 = 取消下载，避免后台悄悄把上百 MB 拉完
    onClosing: function (close) {
        if (dlg.downloadState === "downloading" && dlg.hasMenu)
            appMenu.cancelUpdateDownload()
    }

    ColumnLayout {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.bottom: parent.bottom
        anchors.leftMargin: Theme.spacingXl
        anchors.rightMargin: Theme.spacingXl
        anchors.topMargin: Theme.spacingXl
        // 底部让出按钮行（高 34 + 下边距 24）并保持 12 间距
        anchors.bottomMargin: Theme.spacingXl + 34 + Theme.spacingMd
        spacing: Theme.spacingMd

        Text {
            Layout.fillWidth: true
            text: {
                if (dlg.view === "latest")
                    return "已是最新版本"
                if (dlg.view === "checking" || dlg.view === "check_failed"
                        || dlg.view === "no_release")
                    return "检查更新"
                return "发现新版本 " + dlg.tag
            }
            color: Theme.textPrimary
            font.pixelSize: Theme.fontLg
            font.bold: true
            elide: Text.ElideRight
        }

        Text {
            width: parent.width
            text: {
                switch (dlg.view) {
                case "checking":
                    return "正在检查是否有新版本…"
                case "latest":
                    return "当前版本 v" + dlg.version + " 已是最新，无需更新。"
                case "no_release":
                    return "仓库还没有发布过版本，暂时无从比对。"
                case "check_failed":
                    return "请检查网络或代理设置后重试。"
                case "external":
                    return "当前版本 v" + dlg.version
                           + "。当前发布未附带自动安装包，请前往发布页手动下载。"
                default:
                    return "当前版本 v" + dlg.version
                           + "。更新包将从 GitHub 下载并自动安装，完成后程序会重启；"
                           + "配置与媒体库数据不受影响。"
                }
            }
            Layout.fillWidth: true
            color: Theme.textSecondary
            font.pixelSize: Theme.fontMd
            lineHeight: 1.4
            wrapMode: Text.WordWrap
        }

        // 新版发布说明：直接渲染 GitHub Release 的「更新内容」小节原文
        Rectangle {
            objectName: "updateDialogNotes"
            visible: dlg.showNotes
            Layout.fillWidth: true
            Layout.fillHeight: dlg.notes !== ""
            Layout.minimumHeight: dlg.notes !== "" ? 120 : 56
            Layout.preferredHeight: dlg.notes !== "" ? 160 : 56
            color: Theme.surfaceBg
            border.width: Theme.lineThin
            border.color: Theme.border
            radius: Theme.radiusMd
            clip: true

            Flickable {
                id: notesFlick
                objectName: "updateDialogNotesFlick"
                anchors.fill: parent
                anchors.margins: Theme.spacingMd
                clip: true
                visible: dlg.notes !== ""
                contentWidth: width
                contentHeight: notesText.implicitHeight
                boundsBehavior: Flickable.StopAtBounds
                ScrollBar.vertical: AppScrollBar {
                    policy: ScrollBar.AsNeeded
                    visible: notesFlick.contentHeight > notesFlick.height
                }

                CopyableText {
                    id: notesText
                    objectName: "updateDialogNotesText"
                    // 右侧留出滚动条宽度，长行不钻到滑块下
                    width: notesFlick.width - Theme.spacingMd
                    text: dlg.notesHtml
                    textFormat: TextEdit.RichText
                    color: Theme.textSecondary
                    font.pixelSize: Theme.fontSm
                    wrapMode: TextEdit.Wrap
                    persistentSelection: false
                }
            }

            Text {
                objectName: "updateDialogNotesHint"
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                anchors.leftMargin: Theme.spacingMd
                anchors.rightMargin: Theme.spacingMd
                visible: dlg.notes === ""
                text: dlg.notesHint
                color: Theme.textTertiary
                font.pixelSize: Theme.fontSm
                wrapMode: Text.WordWrap
            }
        }

        // ---- 状态区：不同状态高度固定在同一位置，避免按钮跟着跳 ----
        Item {
            Layout.fillWidth: true
            height: 34

            // 下载中：进度条 + 百分比
            Column {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                visible: dlg.view === "downloading"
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
                visible: dlg.view === "available_idle"
                text: "点击「下载并安装」开始更新。"
                color: Theme.textTertiary
                font.pixelSize: Theme.fontSm
                wrapMode: Text.WordWrap
            }

            Text {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                visible: dlg.view === "ready"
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
                visible: dlg.view === "download_failed"
                text: dlg.downloadError !== "" ? dlg.downloadError : "更新失败"
                color: Theme.dangerColor
                font.pixelSize: Theme.fontSm
                lineHeight: 1.4
                wrapMode: Text.WordWrap
            }

            Text {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                visible: dlg.view === "check_failed"
                text: dlg.checkError !== "" ? ("检查更新失败：" + dlg.checkError)
                                            : "检查更新失败"
                color: Theme.dangerColor
                font.pixelSize: Theme.fontSm
                lineHeight: 1.4
                wrapMode: Text.WordWrap
            }

            Text {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                visible: dlg.view === "installing"
                text: "正在启动安装程序，程序即将重启…"
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSm
                wrapMode: Text.WordWrap
            }
        }

        // 下载中 / 初始态的手动兜底入口；下载中点击会先取消当前下载再跳转
        Item {
            objectName: "updateDialogReleaseLink"
            visible: dlg.view === "available_idle" || dlg.view === "downloading"
            Layout.topMargin: -Theme.spacingMd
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
                    if (dlg.downloadState === "downloading")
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
            visible: dlg.view === "downloading"
            text: "取消下载"
            onClicked: {
                if (dlg.hasMenu)
                    appMenu.cancelUpdateDownload()
                dlg.close()
            }
        }

        AppButton {
            objectName: "updateDialogReleaseBtn"
            visible: dlg.view === "download_failed"
                     || (dlg.view === "ready" && !dlg.installSupported)
                     || dlg.view === "external"
            text: "打开发布页"
            onClicked: if (dlg.hasMenu) appMenu.openReleasePage()
        }

        AppButton {
            objectName: "updateDialogLaterBtn"
            visible: dlg.view !== "downloading" && dlg.view !== "installing"
            text: dlg.view === "ready" ? "稍后" : "关闭"
            onClicked: dlg.close()
        }

        AppButton {
            objectName: "updateDialogDownloadBtn"
            visible: dlg.view === "available_idle"
            text: "下载并安装"
            variant: "primary"
            onClicked: if (dlg.hasMenu) appMenu.startUpdateDownload()
        }

        AppButton {
            objectName: "updateDialogRetryBtn"
            visible: dlg.view === "download_failed" || dlg.view === "check_failed"
            text: "重试"
            variant: "primary"
            onClicked: {
                if (!dlg.hasMenu)
                    return
                if (dlg.view === "check_failed")
                    appMenu.checkUpdate()
                else
                    appMenu.startUpdateDownload()
            }
        }

        AppButton {
            objectName: "updateDialogInstallBtn"
            visible: dlg.view === "ready" && dlg.installSupported
            text: "立即安装并重启"
            variant: "primary"
            onClicked: if (dlg.hasMenu) appMenu.installUpdate()
        }
    }
}
