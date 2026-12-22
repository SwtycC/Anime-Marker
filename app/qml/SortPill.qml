pragma ComponentBehavior: Bound

import QtQuick

// 海报墙「排序」胶囊，视觉与交互沿用 TagFilterPill；本组件不持有排序状态，
// 当前值与选项由页面传入，点选只发 picked 信号。
Item {
    id: root

    // 当前排序方式的值（如 "name"），由页面绑定。
    property string current: "name"
    // 选项模型：[{"value": "name", "label": "名称"}, ...]
    property var options: []

    // 展开/收起状态由页面持有，外部"点空白处收起"也会修改它。
    property bool opened: false

    signal picked(string value)

    // ---- 排名刷新 ----
    // 是否正在刷新（后端 rankRefreshing）。
    property bool refreshing: false
    // 进度文案（"刷新排名… 23/106"），空闲时为空串。
    property string progressText: ""
    // 上次刷新时间的文案（"3 天前" / "从未刷新"）。
    property string lastRefreshedText: ""
    signal refreshRequested()
    // 是否显示底部「刷新排名」行，Bangumi 关闭时隐藏。
    property bool showRefresh: true

    // 展开后的面板宽度（含内边距）；选项文案都很短，320 足够。
    property int panelWidth: 320

    readonly property int collapsedSize: Theme.navButtonSize
    readonly property int _pad: Theme.spacingMd
    // 投影留白，与 TagFilterPill / SearchPill 同一约定。
    readonly property int _shadowPad: 6

    // 当前选中项的文案，收起态显示在按钮旁。
    function currentLabel() {
        for (let i = 0; i < options.length; i++)
            if (options[i].value === current)
                return options[i].label
        return ""
    }

    // 收起态宽度：图标 + 当前值文案；收起时也显示当前值，否则看不出按什么排。
    readonly property real _collapsedW:
        collapsedSize + Theme.spacingSm + collapsedLabel.implicitWidth
        + Theme.spacingMd

    // 底部「刷新排名」行的高度。
    readonly property int _refreshRowHeight: 40

    // 面板内容高度（顶部条 + 每个选项一行 + 底部刷新行 + 内边距），在 root 上计算后由 body/panel 引用；
    // 不能写成 panel.height: body.height，父子互相引用会让高度被算成 0、面板一行都不渲染。
    readonly property real _panelHeight:
        collapsedSize + Theme.lineThin + options.length * 32
        + (showRefresh ? _refreshRowHeight : 0) + _pad

    width: opened ? panelWidth : _collapsedW
    // root 高度恒为收起态：height 参与父级布局，跟着面板长会把整片网格顶下去；
    // 面板以溢出子项方式向下绘制。
    height: collapsedSize + _shadowPad

    Behavior on width {
        NumberAnimation { duration: Theme.durSlow; easing.type: Easing.OutCubic }
    }

    // ---- 投影层（与 TagFilterPill 同一手法）----
    Repeater {
        model: 2

        Rectangle {
            required property int index
            anchors.centerIn: body
            anchors.verticalCenterOffset: 3 + index
            width: body.width + index * 2
            height: body.height + index * 2
            radius: body.radius
            color: "#000000"
            opacity: (Theme.dark ? 0.22 : 0.08) / (index + 1)
            z: -1 - index
        }
    }

    // ---- 本体 ----
    Rectangle {
        id: body
        x: 0
        y: root._shadowPad / 2
        width: root.width
        // 取 root 上算好的 _panelHeight（单向依赖，见其说明）。
        height: root.opened ? root._panelHeight : root.collapsedSize
        // 收起为胶囊（两端半圆），展开为圆角长方形。
        radius: root.opened ? Theme.radiusLg : height / 2
        color: root.opened
               ? Theme.surfaceBg
               : (hover.hovered ? Theme.accentHover : Theme.accent)
        border.width: root.opened ? Theme.lineThin : 0
        border.color: Theme.border
        clip: true

        Behavior on height {
            NumberAnimation { duration: Theme.durSlow; easing.type: Easing.OutCubic }
        }
        Behavior on radius {
            NumberAnimation { duration: Theme.durSlow; easing.type: Easing.OutCubic }
        }
        Behavior on color { ColorAnimation { duration: Theme.durSlow } }

        HoverHandler { id: hover }

        // ---- 收起态内容：图标 + 当前文案 ----
        // 文字随面板淡出/淡入而非被宽度动画硬挤，避免出现省略号。
        Item {
            id: collapsedContent
            width: root._collapsedW
            height: root.collapsedSize
            opacity: root.opened ? 0 : 1   // 展开时让位给面板内容
            visible: opacity > 0

            Behavior on opacity {
                NumberAnimation { duration: Theme.durFast }
            }

            Column {
                anchors.verticalCenter: parent.verticalCenter
                x: Math.round((root.collapsedSize - width) / 2)
                spacing: 2

                Repeater {
                    model: [10, 7, 4]

                    Rectangle {
                        required property var modelData
                        width: modelData
                        height: 1.6
                        radius: height / 2
                        color: Theme.accentText
                    }
                }
            }

            Text {
                id: collapsedLabel
                anchors.left: parent.left
                anchors.leftMargin: root.collapsedSize
                anchors.verticalCenter: parent.verticalCenter
                text: root.currentLabel()
                color: Theme.accentText
                font.pixelSize: Theme.fontSm
            }
        }

        // 收起态点击展开；已展开时不响应（由顶部条收起）。
        MouseArea {
            anchors.fill: parent
            enabled: !root.opened
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: root.opened = true
        }

        // ---- 展开态 ----
        // 面板内容定宽（panelWidth），避免宽度动画期间文字重排抖动。
        Item {
            id: panel
            width: root.panelWidth
            // 不能写 height: body.height，父子循环依赖会让高度算成 0；见 root._panelHeight。
            height: root._panelHeight
            visible: root.opened
            opacity: root.opened ? 1 : 0

            Behavior on opacity {
                NumberAnimation { duration: Theme.durFast }
            }

            // 顶部条：标题 + 收起按钮，点整条收起。
            Item {
                id: topStrip
                width: parent.width
                height: root.collapsedSize

                Text {
                    anchors.left: parent.left
                    anchors.leftMargin: root._pad
                    anchors.verticalCenter: parent.verticalCenter
                    text: "排序方式"
                    color: Theme.textSecondary
                    font.pixelSize: Theme.fontMd
                }

                NavIcon {
                    anchors.right: parent.right
                    anchors.rightMargin: root._pad
                    anchors.verticalCenter: parent.verticalCenter
                    width: 14
                    height: 14
                    kind: "chevron"
                    rotation: -90          // 朝上表示收起
                    color: Theme.textTertiary
                }

                MouseArea {
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.opened = false
                }

                Rectangle {
                    anchors.bottom: parent.bottom
                    width: parent.width
                    height: Theme.lineThin
                    color: Theme.border
                }
            }

            Column {
                id: optionsColumn
                anchors.top: topStrip.bottom
                anchors.topMargin: Theme.spacingXs
                width: parent.width

                Repeater {
                    model: root.options

                    delegate: Rectangle {
                        id: optionRow
                        required property var modelData

                        readonly property bool active:
                            String(modelData.value) === root.current

                        width: panel.width
                        height: 32
                        color: optionRow.active ? Theme.accentSoft
                             : (optArea.containsMouse ? Theme.hoverFill
                                                      : "transparent")

                        Behavior on color {
                            ColorAnimation { duration: Theme.durFast }
                        }

                        Text {
                            anchors.left: parent.left
                            anchors.leftMargin: root._pad
                            anchors.verticalCenter: parent.verticalCenter
                            text: optionRow.modelData.label
                            color: optionRow.active ? Theme.accent : Theme.textPrimary
                            font.pixelSize: Theme.fontSm
                            font.weight: optionRow.active ? Font.DemiBold : Font.Normal
                        }

                        // 选中态用文字 ✓ 而非图标：图标库里没有勾选图标，且详情页集数行同样用 ✓ 表示已看。
                        Text {
                            anchors.right: parent.right
                            anchors.rightMargin: root._pad
                            anchors.verticalCenter: parent.verticalCenter
                            visible: optionRow.active
                            text: "✓"
                            color: Theme.accent
                            font.pixelSize: Theme.fontSm
                            font.weight: Font.DemiBold
                        }

                        MouseArea {
                            id: optArea
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: {
                                root.opened = false
                                root.picked(String(optionRow.modelData.value))
                            }
                        }
                    }
                }
            }

            // ---- 底部：刷新排名 ----
            // 刷新只对按排名排序有意义，故放在排序面板内；设置页那项管的是自动刷新周期。
            Column {
                anchors.top: optionsColumn.bottom
                width: parent.width
                visible: root.showRefresh

                Rectangle {
                    width: parent.width
                    height: Theme.lineThin
                    color: Theme.border
                }

                Rectangle {
                    id: refreshRow
                    width: parent.width
                    height: root._refreshRowHeight
                    color: refreshArea.containsMouse && !root.refreshing
                           ? Theme.hoverFill : "transparent"

                    Behavior on color {
                        ColorAnimation { duration: Theme.durFast }
                    }

                    Row {
                        anchors.left: parent.left
                        anchors.leftMargin: root._pad
                        anchors.verticalCenter: parent.verticalCenter
                        spacing: Theme.spacingSm

                        // 刷新图标：刷新中旋转。
                        NavIcon {
                            id: refreshIcon
                            anchors.verticalCenter: parent.verticalCenter
                            width: 13
                            height: 13
                            kind: "refresh"
                            color: root.refreshing ? Theme.textTertiary
                                                   : Theme.textSecondary

                            // 旋转由独立动画驱动，不能用 NumberAnimation on rotation（会与 rotation 绑定冲突）。
                            rotation: 0
                        }

                        NumberAnimation {
                            target: refreshIcon
                            property: "rotation"
                            running: root.refreshing
                            from: 0
                            to: 360
                            duration: 900
                            loops: Animation.Infinite
                        }

                        Column {
                            anchors.verticalCenter: parent.verticalCenter
                            spacing: 1

                            Text {
                                text: root.refreshing ? "刷新中…" : "刷新排名"
                                color: root.refreshing ? Theme.textTertiary
                                                       : Theme.textPrimary
                                font.pixelSize: Theme.fontSm
                            }

                            Text {
                                // 刷新中显示进度，空闲显示上次刷新时间
                                text: root.refreshing
                                      ? root.progressText
                                      : ("上次：" + (root.lastRefreshedText
                                                     || "从未刷新"))
                                color: Theme.textTertiary
                                font.pixelSize: Theme.fontXs
                            }
                        }
                    }

                    MouseArea {
                        id: refreshArea
                        anchors.fill: parent
                        hoverEnabled: true
                        enabled: !root.refreshing
                        cursorShape: root.refreshing ? Qt.ArrowCursor
                                                     : Qt.PointingHandCursor
                        onClicked: root.refreshRequested()
                    }
                }
            }
        }
    }
}
