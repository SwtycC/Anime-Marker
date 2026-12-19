import QtQuick

// 数值输入：[−] [输入框] [单位] [+]，不响应滚轮（避免误改数值）。
// 单位放在输入框外且位于加号前：不可编辑、不参与宽度计算，
// 各行输入框按同一公式算宽度，右边缘才能对齐。
Item {
    id: root

    property real value: 0
    property real minimum: 0
    property real maximum: 9999
    property real step: 1
    property int decimals: 0
    property string suffix: ""

    signal valueModified(real value)

    implicitWidth: 220
    implicitHeight: 34

    // Item 的 enabled: false 不会传给子项，须显式关掉两个 MouseArea 与 TextInput，
    // 否则按钮变灰仍能点、输入框还能抢焦点。
    opacity: enabled ? 1.0 : 0.45
    Behavior on opacity { NumberAnimation { duration: Theme.durFast } }

    readonly property int _btnSize: 30

    function format(v) {
        // 只输出纯数字：单位由 suffixLabel 单独显示，拼进输入框会被当成可编辑内容。
        return root.decimals > 0 ? v.toFixed(root.decimals) : String(Math.round(v))
    }

    function clamp(v) {
        var x = Math.min(root.maximum, Math.max(root.minimum, v))
        if (root.decimals > 0) {
            const f = Math.pow(10, root.decimals)
            return Math.round(x * f) / f
        }
        return Math.round(x)
    }

    function setValue(v, notify) {
        var c = clamp(v)
        if (c === root.value)
            return
        root.value = c
        edit.text = format(c)
        if (notify)
            root.valueModified(c)
    }

    function nudge(dir) {
        // 先按 decimals 定标再步进，避免浮点误差累积（0.95 + 0.05 → 1.0000000000000002）。
        var f = Math.pow(10, root.decimals)
        var scaled = Math.round(root.value * f) + dir * Math.round(root.step * f)
        setValue(scaled / f, true)
    }

    function commit() {
        // 容忍手打 "3秒" 这类内容（parseFloat 会取到 3）；非法输入还原。
        var v = parseFloat(edit.text.trim())
        if (isNaN(v)) {
            edit.text = format(root.value)   // 非法输入还原
            return
        }
        setValue(v, true)
        // setValue 在值未变时会提前返回（如边打边同步后），文本仍须按规范格式回显
        edit.text = format(root.value)
    }

    /// 导出四段布局的几何与顺序判据，供诊断脚本核对。
    function debugLayout() {
        return {
            "minusX": Math.round(minusBtn.x),
            "minusW": Math.round(minusBtn.width),
            "fieldX": Math.round(field.x),
            "fieldW": Math.round(field.width),
            "suffixX": Math.round(suffixLabel.x),
            "suffixW": Math.round(suffixLabel.implicitWidth),
            "suffixVisible": suffixLabel.visible,
            "plusX": Math.round(plusBtn.x),
            "plusW": Math.round(plusBtn.width),
            "totalW": Math.round(root.width),
            // 顺序判据：输入框 < 单位 < 加号（单位不可见时跳过单位那一段）
            "ordered": minusBtn.x < field.x
                       && field.x < plusBtn.x
                       && (!suffixLabel.visible
                           || (field.x + field.width <= suffixLabel.x + 0.5
                               && suffixLabel.x <= plusBtn.x + 0.5))
        }
    }

    // ---- 四段式布局：减号 | 输入框 | 单位 | 加号 ----
    // Row 不拉伸子项，输入框宽度须显式算：总宽 − 两个按钮 − 单位 − 三段间距。
    Row {
        id: row
        anchors.fill: parent
        spacing: Theme.spacingMd

        // 减号
        Rectangle {
            id: minusBtn
            anchors.verticalCenter: parent.verticalCenter
            width: root._btnSize
            height: root._btnSize
            radius: Theme.radiusSm
            color: minusMouse.pressed ? Theme.pressedFill
                 : minusMouse.containsMouse ? Theme.hoverFill
                 : Theme.fade(Theme.hoverFill)
            border.width: Theme.lineThin
            border.color: Theme.border

            Behavior on color { ColorAnimation { duration: Theme.durFast } }

            Text {
                anchors.centerIn: parent
                // U+2212 真减号，比连字符视觉居中更好
                text: "\u2212"
                color: Theme.textPrimary
                font.pixelSize: Theme.fontLg
            }

            MouseArea {
                id: minusMouse
                anchors.fill: parent
                // 禁用时显式关掉（见根项 opacity 处的说明）
                enabled: root.enabled
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: root.nudge(-1)
            }
        }

        // 输入框
        Rectangle {
            id: field
            anchors.verticalCenter: parent.verticalCenter
            width: row.width - root._btnSize * 2 - row.spacing * 2
                   - (suffixLabel.visible ? suffixLabel.implicitWidth + row.spacing : 0)
            height: root.height
            radius: Theme.radiusSm
            color: Theme.surfaceBg
            border.width: Theme.lineThin
            border.color: edit.activeFocus ? Theme.accent : Theme.border

            Behavior on border.color { ColorAnimation { duration: Theme.durFast } }

            TextInput {
                id: edit
                anchors.fill: parent
                anchors.leftMargin: Theme.spacingMd
                anchors.rightMargin: Theme.spacingMd
                verticalAlignment: TextInput.AlignVCenter
                color: Theme.textPrimary
                font.pixelSize: Theme.fontMd
                selectionColor: Theme.accent
                selectedTextColor: Theme.accentText
                text: root.format(root.value)
                // 禁用时不可获得焦点 / 不可编辑（见根项说明）
                enabled: root.enabled
                activeFocusOnTab: root.enabled

                // 允许鼠标拖选（默认 false，框里的字选不中）。
                selectByMouse: true

                // 聚焦时整段选中：不选的话输入会插在光标处而非替换（8080 敲 9 变 80980）；
                // 想局部改再点一下（焦点未变，不会再全选）。
                onActiveFocusChanged: {
                    if (activeFocus)
                        selectAll()
                    else
                        root.commit()
                }

                onEditingFinished: root.commit()

                // 边打边同步 value：点「保存」时输入框不会失焦，只靠 commit() 会漏掉
                // 刚输入的值（如 0.935 被存成旧值 0.93）。非法/空输入不覆盖，失焦时再还原。
                onTextChanged: {
                    if (!activeFocus)
                        return
                    var v = parseFloat(edit.text.trim())
                    if (!isNaN(v))
                        root.value = root.clamp(v)
                }
            }

            // 指针层：裸 TextInput 的指针是箭头，须靠这层 MouseArea 提供 I 字形。
            // enabled: false + acceptedButtons: NoButton 只给光标形状、不吃事件
            // （cursorShape 不受 enabled 约束）；铺满整框，禁用态给箭头。
            MouseArea {
                anchors.fill: parent
                hoverEnabled: true
                enabled: false
                acceptedButtons: Qt.NoButton
                cursorShape: root.enabled ? Qt.IBeamCursor : Qt.ArrowCursor
            }
        }

        // 单位：不可编辑、不参与解析；空 suffix 时不占位（field 宽度公式里也排除）。
        Text {
            id: suffixLabel
            anchors.verticalCenter: parent.verticalCenter
            visible: root.suffix.length > 0
            text: root.suffix
            color: Theme.textSecondary
            font.pixelSize: Theme.fontMd
        }

        // 加号
        Rectangle {
            id: plusBtn
            anchors.verticalCenter: parent.verticalCenter
            width: root._btnSize
            height: root._btnSize
            radius: Theme.radiusSm
            color: plusMouse.pressed ? Theme.pressedFill
                 : plusMouse.containsMouse ? Theme.hoverFill
                 : Theme.fade(Theme.hoverFill)
            border.width: Theme.lineThin
            border.color: Theme.border

            Behavior on color { ColorAnimation { duration: Theme.durFast } }

            Text {
                anchors.centerIn: parent
                text: "+"
                color: Theme.textPrimary
                font.pixelSize: Theme.fontLg
            }

            MouseArea {
                id: plusMouse
                anchors.fill: parent
                // 禁用时显式关掉（见根项 opacity 处的说明）
                enabled: root.enabled
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: root.nudge(1)
            }
        }
    }
}
