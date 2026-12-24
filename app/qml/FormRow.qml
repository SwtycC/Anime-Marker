import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window      // 弹窗挂到所在窗口要用 Window.window 附加属性

// 表单行：左标签（统一 labelWidth）+ 右侧内容；hint 收进 `?` 钮弹窗，避免撑高行、挤占标签列。
// 必须用 RowLayout（Row 会覆盖子项 width 导致输入框宽 0），内容区用 Item 包裹以透传 fillWidth。
Item {
    id: root

    property string label: ""
    property string hint: ""

    // 弹窗实际渲染文本：HTML 原样透传，纯文本把 \n 转成 <br>（RichText 下 \n 会被折叠）。
    // 判据用是否含 "<"：项目内 hint 均为自写，含 "<" 即有意写的 HTML。
    readonly property string hintMarkup: hint.indexOf("<") >= 0
                                          ? hint
                                          : hint.replace(/\n/g, "<br>")
    // 150 容得下最长标签「附加内容独立编号」+ `?` 钮；所有行共用此宽度，输入框左边缘才能对齐。
    property int labelWidth: 150
    property int rowSpacing: Theme.spacingLg

    // 点击 `?` 钮时额外执行的动作；设置后打开调用方自定义 Dialog，内置弹窗不再打开。
    // 按钮位置必须由 FormRow 统一决定（锚在标签列右边缘），故不能让调用方自画按钮。
    property var helpAction: null

    default property alias contentChildren: contentHost.data

    // 弹窗须挂到窗口而非 FormRow 自身，否则会以这一行的区域为中心而偏到一侧；
    // 附加属性在根项上取一次，避免在 Dialog 作用域里写 root.Window 解析不到。
    readonly property var _hostWindow: Window.window

    implicitHeight: rowLayout.implicitHeight
    height: implicitHeight

    RowLayout {
        id: rowLayout
        anchors.left: parent.left
        anchors.right: parent.right
        spacing: root.rowSpacing

        // ---- 标签列：Text 锚左、`?` 钮锚到整列右边缘（用 Row 会让按钮随标签长度左右不齐）----
        // 必须同时限制 preferredWidth 与 maximumWidth，否则 RowLayout 会把它撑开。
        Item {
            Layout.preferredWidth: root.labelWidth
            Layout.maximumWidth: root.labelWidth
            Layout.alignment: Qt.AlignVCenter
            implicitHeight: labelText.implicitHeight

            Text {
                id: labelText
                anchors.left: parent.left
                anchors.verticalCenter: parent.verticalCenter
                // 给按钮留位置，避免长标签压到 `?` 上。
                width: root.hint !== ""
                       ? parent.width - helpBtn.width - Theme.spacingXs
                       : parent.width
                text: root.label
                color: Theme.textSecondary
                font.pixelSize: Theme.fontMd
                elide: Text.ElideRight
                // 整行禁用时标签一并置灰；不整体降 FormRow 透明度，避免与子控件自身的禁用样式叠加。
                opacity: root.enabled ? 1.0 : 0.45
                Behavior on opacity { NumberAnimation { duration: Theme.durFast } }
            }

            // 有说明或自定义动作才出现，没有的行不留空位。
            HelpButton {
                id: helpBtn
                visible: root.hint !== "" || root.helpAction !== null
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                tooltip: "查看说明"
                opacity: root.enabled ? 1.0 : 0.45
                onClicked: {
                    if (root.helpAction !== null)
                        root.helpAction.open()
                    else
                        hintDialog.open()
                }
            }
        }

        // ---- 内容列：Item 承载调用方子项，高度由子项决定 ----
        Item {
            id: contentHost
            Layout.fillWidth: true
            Layout.minimumHeight: childrenRect.height
            implicitHeight: childrenRect.height
        }
    }

    // 说明弹窗：宽度留足以便长句折行；取不到窗口时保持默认 parent。
    Dialog {
        id: hintDialog
        modal: true
        parent: root._hostWindow ? root._hostWindow.contentItem : null
        anchors.centerIn: parent
        width: Math.min(520, root._hostWindow ? root._hostWindow.width - 80 : 520)
        padding: Theme.spacingXl
        title: root.label

        background: Rectangle {
            color: Theme.surfaceBg
            border.width: Theme.lineThin
            border.color: Theme.border
            radius: Theme.radiusMd
        }

        contentItem: Column {
            width: parent.width
            spacing: Theme.spacingMd

            // 必须显式指定 RichText：AutoText 会把以中文开头的 hint 判成纯文本，`<b>` 原样显示；
            // text 走 hintMarkup，避免 RichText 下 `\n` 被折叠成空格。
            Text {
                width: parent.width
                text: root.hintMarkup
                textFormat: Text.RichText
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSm
                lineHeight: 1.5
                wrapMode: Text.WordWrap
            }

            Row {
                anchors.right: parent.right

                AppButton {
                    text: "知道了"
                    variant: "primary"
                    onClicked: hintDialog.close()
                }
            }
        }
    }
}
