import QtQuick
import QtQuick.Controls

// 「添加动漫」小窗：选择单个动漫目录加入媒体库，可选是否匹配 Bangumi，成功后跳详情页。
//
// 不要选媒体库根目录（否则整库混成一条）：前端只做提示，真正拦截在后端 addFolder。
// 「是否匹配」默认跟随 Bangumi 总开关，关闭时取消勾选并禁用，只入库本地条目。
Window {
    id: dlg

    /// 当前选择的目录
    property string folder: ""
    /// 「浏览…」的起始目录（默认媒体库根，见 open()）
    property string pickStart: ""
    /// 是否做 Bangumi 匹配（Bangumi 关闭时强制 false）
    property bool doMatch: true
    /// Bangumi 总开关是否开启（决定 doMatch 能否勾选）
    property bool bangumiEnabled: false
    /// 提交中（禁用按钮、防连点）
    property bool busy: false
    /// 窗内提示（错误红字 / 进行中说明）
    property string status: ""
    property bool statusIsError: false

    /// 用户确认添加（携带目录与是否匹配，由 Main.qml 转发给后端）
    signal submitted(string folder, bool match)

    width: 560
    height: 300
    minimumWidth: 480
    minimumHeight: 280
    modality: Qt.ApplicationModal
    title: "添加动漫"
    color: Theme.windowBg
    flags: Qt.Dialog | Qt.WindowCloseButtonHint | Qt.WindowTitleHint

    /// 打开小窗（外部调用）
    function open() {
        dlg.folder = ""
        dlg.busy = false
        dlg.status = ""
        dlg.statusIsError = false
        // 单独存起始目录：首次打开时 folder 为空，系统对话框会落到「上次访问目录」。
        // 媒体库路径可能分号分隔配多个，取第一个。
        dlg.pickStart = (typeof settingsBridge !== "undefined" && settingsBridge)
                        ? String(settingsBridge.getValue("general.library_path", ""))
                              .split(";")[0].trim()
                        : ""
        // 必须调 @Slot getValue：普通 Python 方法在 QML 调不动，异常会被三元吞掉。
        var enabledText = (typeof settingsBridge !== "undefined" && settingsBridge)
                          ? String(settingsBridge.getValue("bangumi.enabled", "true")).toLowerCase()
                          : "true"
        dlg.bangumiEnabled = enabledText === "true" || enabledText === "1"
                             || enabledText === "yes"
        dlg.doMatch = dlg.bangumiEnabled
        dlg.show()
        dlg.raise()
        dlg.requestActivate()
    }

    /// 后端回报的结果：成功/失败都由此收尾
    function onResult(ok, message) {
        dlg.busy = false
        if (!ok) {
            dlg.status = message
            dlg.statusIsError = true
        }
        // 成功时由外部立刻 close() 并跳详情页
    }

    // ---- 上方：标题 + 说明 + 路径 + 开关 + 状态 ----
    //
    // 不用 anchors.fill：会把 Column 拉满高度，状态行与按钮行之间被撑出空白。
    Column {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.margins: Theme.spacingXl
        spacing: Theme.spacingMd

        Text {
            width: parent.width
            text: "选择动漫文件夹"
            color: Theme.textPrimary
            font.pixelSize: Theme.fontLg
            font.weight: Font.DemiBold
        }

        Text {
            width: parent.width
            text: "请选中「某一部番自己的文件夹」（里面直接就是视频文件，"
                  + "或按季分子文件夹）。\n"
                  + "不要选媒体库根目录 —— 那会把下面所有番混成一条。"
            color: Theme.textSecondary
            font.pixelSize: Theme.fontSm
            lineHeight: 1.4
            wrapMode: Text.WordWrap
        }

        // ---- 路径行：输入框 + 浏览 ----
        Row {
            width: parent.width
            spacing: Theme.spacingSm

            AppTextField {
                id: pathField
                objectName: "addAnimePathField"
                width: parent.width - browseBtn.width - Theme.spacingSm
                text: dlg.folder
                placeholder: "点右侧「浏览…」选择动漫文件夹"
                onEdited: dlg.folder = pathField.text
            }

            AppButton {
                id: browseBtn
                objectName: "addAnimeBrowseBtn"
                text: "浏览…"
                onClicked: {
                    if (typeof settingsBridge === "undefined" || !settingsBridge)
                        return
                    // 起始目录：已选路径优先，否则用媒体库根
                    var start = dlg.folder !== "" ? dlg.folder : dlg.pickStart
                    var p = settingsBridge.pickDirectory(start)
                    if (p) {
                        dlg.folder = p
                        dlg.status = ""
                        dlg.statusIsError = false
                    }
                }
            }
        }

        // ---- 是否匹配 ----
        // Bangumi 关闭时必须显示为「关」且不可勾选。
        CheckBoxLine {
            id: matchBox
            objectName: "addAnimeMatchBox"
            checked: dlg.bangumiEnabled && dlg.doMatch
            enabled: dlg.bangumiEnabled
            text: dlg.bangumiEnabled
                  ? "加入后自动匹配 Bangumi（拉取封面、集数标题、tag）"
                  : "Bangumi 已关闭，只能加入本地（不匹配）"
            onToggled: function (checked) { dlg.doMatch = checked }
        }

        // ---- 提示行（错误红字 / 进行中） ----
        // 外层 Item 恒定占一行高度：Text 的 visible 切换会让该行高度归零，
        // 导致「添加前」与「添加中」开关位置差一行。
        Item {
            width: parent.width
            height: 20

            Text {
                id: statusText
                objectName: "addAnimeStatus"
                width: parent.width
                text: dlg.status
                visible: dlg.status !== ""
                color: dlg.statusIsError ? Theme.dangerColor
                                         : Theme.textSecondary
                font.pixelSize: Theme.fontSm
                wrapMode: Text.WordWrap
            }
        }
    }

    // ---- 操作按钮：钉在小窗下沿 ----
    // 状态行出现/消失、正文折行都不影响按钮位置。
    Row {
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.margins: Theme.spacingXl
        spacing: Theme.spacingMd

        AppButton {
            objectName: "addAnimeCancelBtn"
            text: "取消"
            enabled: !dlg.busy
            onClicked: dlg.close()
        }

        AppButton {
            objectName: "addAnimeConfirmBtn"
            text: dlg.busy ? "添加中…" : "添加"
            variant: "primary"
            enabled: !dlg.busy && dlg.folder.trim() !== ""
            onClicked: {
                if (dlg.folder.trim() === "")
                    return
                dlg.busy = true
                dlg.status = dlg.doMatch ? "正在匹配并加入…" : "正在加入…"
                dlg.statusIsError = false
                dlg.submitted(dlg.folder.trim(), dlg.doMatch)
            }
        }
    }
}
