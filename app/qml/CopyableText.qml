import QtQuick
import QtQuick.Controls

// 可复制的展示文本（详情页各文字用）。
// Qt 6 的 Text 没有选择/复制能力，故用只读 TextEdit；外观对齐 Text（改一行类型名即可替换），
// 复制方式：划选后 Ctrl+C。
// 不要设 activeFocusOnPress: false（键盘焦点留不住，Ctrl+C 失效）；
// 没有 elide / maximumLineCount / lineHeight，超长靠 clip + 外层宽度裁切。
// 不要在其上叠点击手势：TextEdit 按下时拿独占 grab，TapHandler 收不到 tapped()，
// 需要点击动作的地方用 Text + MouseArea。
Item {
    id: root

    // ---- 文本与外观 ----
    property alias text: editor.text
    property alias color: editor.color
    property alias font: editor.font
    property alias wrapMode: editor.wrapMode
    property alias textFormat: editor.textFormat
    property alias horizontalAlignment: editor.horizontalAlignment
    property alias verticalAlignment: editor.verticalAlignment
    property alias selectedTextColor: editor.selectedTextColor
    property alias selectionColor: editor.selectionColor

    /// 是否允许鼠标划选。
    property alias selectable: editor.selectByMouse

    /// 失焦时是否保留选中（默认 true，供"先选中再点复制按钮"的场景）。
    /// 多个独立文本块需要"同时只选中一处"时设为 false。
    property alias persistentSelection: editor.persistentSelection

    /// 选中内容变化时发一次（使用方可据此做提示等）。
    signal selectionChanged(string selected)

    implicitWidth: editor.implicitWidth
    implicitHeight: editor.implicitHeight

    TextEdit {
        id: editor
        anchors.fill: parent

        readOnly: true
        // 不要设 activeFocusOnPress: false：会让 Ctrl+C 失效（见文件头）。
        cursorVisible: false
        selectByMouse: true
        // 失焦保留选中：用户常「先选中、再点复制按钮」，高亮消失会以为选丢了。
        persistentSelection: true

        selectionColor: Theme.accent
        selectedTextColor: Theme.accentText

        // 默认不换行（超长靠外层宽度裁切）；使用方按需改成 Wrap
        wrapMode: TextEdit.NoWrap
        clip: true

        onSelectedTextChanged: root.selectionChanged(selectedText)
    }

    HoverHandler {
        id: hover
        // 悬停在可划选文字上时给 I 字形（与文本框一致的暗示）
        cursorShape: Qt.IBeamCursor
    }

    /// 选中整段（供外部调用，如快捷键）。
    function selectAll() {
        editor.selectAll()
    }

    /// 清空当前选中（供小窗隐藏 / 重新打开时复位）。
    function clearSelection() {
        editor.deselect()
    }
}
