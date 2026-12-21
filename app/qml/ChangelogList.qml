import QtQuick

// 更新条目列表：单个可划选复制的富文本块，支持跨多条连续选中。
Item {
    id: root

    /// 条目文本列表（纯文本，由调用方传入）
    property var entries: []

    readonly property string htmlText: {
        const items = root.entries || []
        const parts = []
        const accent = String(Theme.accent)
        const textColor = String(Theme.textSecondary)
        for (let i = 0; i < items.length; ++i) {
            const gap = i < items.length - 1 ? "6px" : "0px"
            parts.push("<p style=\"margin-top:0; margin-bottom:" + gap
                       + "; margin-left:16px; text-indent:-12px;\">"
                       + "<span style=\"color:" + accent + ";\">•</span>"
                       + "&nbsp;&nbsp;"
                       + "<span style=\"color:" + textColor + ";\">"
                       + escapeHtml(String(items[i])) + "</span></p>")
        }
        return parts.join("")
    }

    implicitHeight: body.implicitHeight
    height: implicitHeight

    function escapeHtml(s) {
        return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    }

    CopyableText {
        id: body
        anchors.left: parent.left
        anchors.right: parent.right
        textFormat: TextEdit.RichText
        text: root.htmlText
        color: Theme.textSecondary
        font.pixelSize: Theme.fontSm
        wrapMode: TextEdit.Wrap
        persistentSelection: false
    }
}
