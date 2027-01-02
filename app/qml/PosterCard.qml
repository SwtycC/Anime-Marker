import QtQuick
import QtQuick.Controls
import QtQuick.Effects
import QtQuick.Window      // Screen.devicePixelRatio（layer.textureSize 用）

// posterMaskUrl 由 Python 注入，qmllint 看不到；关闭 unqualified 告警。
// qmllint disable unqualified

// 海报卡片：固定尺寸、封面等比裁切、标题/集数单行省略。
Rectangle {
    id: root

    property int subjectId: 0
    property string title: ""
    property string meta: ""
    property string coverUrl: ""
    property string matchState: "auto"    // auto | manual | pending
    // Bangumi 条目 id（0 = 未连接 Bangumi）；角标判据只看它。
    property int bangumiId: 0
    property int posterWidth: Theme.posterWidth

    signal clicked(int subjectId)

    // 角标判据是 bangumiId 而非 matchState：连上 Bangumi（自动或手动）不挂角标；
    // 未连上且为扫描待办显示「待匹配」，用户自建的本地条目显示「本地」。
    readonly property string badgeText: root.bangumiId > 0
                                        ? ""
                                        : (root.matchState === "pending"
                                           ? "待匹配" : "本地")

    readonly property int coverHeight: Math.round(posterWidth * Theme.posterRatio)
    readonly property bool _hovered: hoverArea.containsMouse

    width: posterWidth
    height: coverHeight + Theme.posterTextHeight

    // 四角圆角要求封面也裁出同弧度圆角，否则上两角会露出卡片底色。
    radius: Theme.radiusMd
    color: Theme.surfaceBg
    border.width: Theme.lineThin
    border.color: _hovered ? Theme.accent : Theme.border

    // 开 clip 让子项在下方圆角处被裁掉，避免露出尖角。
    clip: true

    Behavior on border.color { ColorAnimation { duration: Theme.durFast } }

    // 悬停上浮用 transform 位移，避免直接改 y 与 Flow 布局冲突。
    transform: Translate {
        y: root._hovered ? -3 : 0
        Behavior on y { NumberAnimation { duration: Theme.durFast; easing.type: Easing.OutCubic } }
    }

    Column {
        anchors.fill: parent
        spacing: 0

        // 封面用 MultiEffect + 预制圆角遮罩裁圆角；遮罩图 resources/poster_mask.png 由 Python 注入。
        Item {
            id: coverArea
            width: parent.width
            height: root.coverHeight

            Rectangle {
                id: coverPlaceholder
                anchors.fill: parent
                color: Theme.surfaceAlt
                visible: !coverImage.visible
            }

            // layer.enabled 为遮罩效果提供独立纹理；sourceSize 取显示尺寸 2 倍物理像素，
            // 避免原图整张上传 GPU 后缩小发糊/锯齿；textureSize 仅决定 1× 物理像素的合成 FBO。
            Image {
                id: coverImage
                width: coverArea.width
                height: coverArea.height
                y: -height            // 实际由 coverEffect 显示，自身藏到屏外
                source: root.coverUrl
                fillMode: Image.PreserveAspectCrop
                asynchronous: true
                cache: true
                enabled: false

                sourceSize.width: Math.round(width * Screen.devicePixelRatio * 2)
                sourceSize.height: Math.round(height * Screen.devicePixelRatio * 2)

                // 不要加 mipmap：与 layer 同开会把 mip 放大到整张原图，反而明显更糊。
                layer.enabled: true
                // FBO 按设备像素分配，避免 DPR>1 时模糊。
                layer.textureSize: Qt.size(
                    Math.ceil(width * Screen.devicePixelRatio),
                    Math.ceil(height * Screen.devicePixelRatio))
                layer.smooth: true
            }

            // 用 BorderImage 9-slice 适配任意尺寸（border=圆角半径+1，避免切到弧线）；
            // visible:false：MultiEffect 走 layer 取纹理，不看可见性。
            BorderImage {
                id: coverMask
                anchors.fill: parent
                source: posterMaskUrl
                border { left: 9; top: 9; right: 9; bottom: 9 }
                smooth: true
                visible: false

                layer.enabled: true
                // 遮罩纹理同样按设备像素生成，避免高缩放下圆角发虚。
                layer.textureSize: Qt.size(
                    Math.ceil(width * Screen.devicePixelRatio),
                    Math.ceil(height * Screen.devicePixelRatio))
            }

            // 圆角裁切：以 coverMask 的 alpha 为遮罩渲染封面。
            Item {
                readonly property int logicalWidth: coverArea.width
                readonly property int logicalHeight: coverArea.height
                readonly property real dpr: Math.max(1, Screen.devicePixelRatio)

                anchors.fill: parent
                // 按设备像素放大后再缩回逻辑尺寸，使内部纹理达到 DPR 倍分辨率。
                width: logicalWidth * dpr
                height: logicalHeight * dpr
                scale: 1 / dpr
                transformOrigin: Item.TopLeft

                MultiEffect {
                    id: coverEffect
                    anchors.fill: parent
                    visible: coverImage.status === Image.Ready && root.coverUrl !== ""
                    source: coverImage
                    maskEnabled: true
                    maskSource: coverMask
                    // 遮罩透明区 alpha=0、实体区 alpha=1，0.5 为中间阈值。
                    maskThresholdMin: 0.5
                }
            }

            // 无封面占位：居中短横线（与旧版 _make_placeholder 一致）。
            Rectangle {
                anchors.centerIn: parent
                width: Math.round(parent.width * 0.4)
                height: Theme.lineThin
                color: Theme.borderStrong
                visible: !coverImage.visible
            }

            Rectangle {
                anchors.left: parent.left
                anchors.top: parent.top
                anchors.margins: Theme.spacingSm
                visible: root.badgeText !== ""
                width: badgeLabel.implicitWidth + Theme.spacingMd
                height: 20
                radius: Theme.radiusSm
                // 「待匹配」用橙色（待办），「本地」用中性灰；灰色值写死，
                // 不拿文字色顶替，以保证白字对比度。
                color: root.matchState === "pending"
                       ? Theme.warningColor
                       : (Theme.dark ? "#4B5563" : "#6B7280")

                Text {
                    id: badgeLabel
                    anchors.centerIn: parent
                    text: root.badgeText
                    color: "#FFFFFF"
                    font.pixelSize: Theme.fontXs
                }
            }
        }

        // 文本区：带下圆角的背景，与卡片圆角衔接。
        Rectangle {
            id: textArea
            width: parent.width
            height: root.height - root.coverHeight
            color: Theme.surfaceBg
            topLeftRadius: 0
            topRightRadius: 0
            bottomLeftRadius: Theme.radiusMd
            bottomRightRadius: Theme.radiusMd

            Column {
                anchors.fill: parent
                topPadding: 6
                leftPadding: 10
                rightPadding: 10
                spacing: 2

                // 卡片内标题/集数字号比全局大 2px/1px：
                // 霞鹜文楷 x-height 偏小，200px 宽卡片上原字号显得偏小、发虚。
                Text {
                    width: parent.width - parent.leftPadding - parent.rightPadding
                    text: root.title
                    color: Theme.textPrimary
                    font.pixelSize: Theme.fontMd + 2
                    elide: Text.ElideRight
                    maximumLineCount: 1
                }

                Text {
                    width: parent.width - parent.leftPadding - parent.rightPadding
                    text: root.meta
                    color: Theme.textTertiary
                    font.pixelSize: Theme.fontSm + 1
                    elide: Text.ElideRight
                    maximumLineCount: 1
                }
            }
        }
    }

    MouseArea {
        id: hoverArea
        anchors.fill: parent
        hoverEnabled: true
        cursorShape: Qt.PointingHandCursor
        onClicked: root.clicked(root.subjectId)

        ToolTip.visible: containsMouse && root.title.length > 0
        ToolTip.delay: 600
        ToolTip.text: root.title
    }
}
