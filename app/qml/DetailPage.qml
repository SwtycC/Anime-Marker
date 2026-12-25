pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window      // Screen.devicePixelRatio（封面解码尺寸用）

// library / scanner / iconsBaseUrl 由 Python 注入，qmllint 看不到；全局关闭 unqualified 告警。
// qmllint disable unqualified

// 动漫详情页：左封面与收藏状态，右侧信息与集数列表；数据经 library 桥接层同步获取。
Item {
    id: root

    signal backRequested()
    // 底部浮条提示：warn 为琥珀色，action="settings" 时可点击跳转设置页。
    // 三个参数必须传齐，Qt 6 缺参会报错且该次提示静默丢失。
    signal statusMessage(string text, bool warn, string action)
    // 请求删除条目（确认框与退出/刷新编排由 Main.qml 负责）。
    signal deleteRequested(int subjectId)

    property int subjectId: 0
    property var subject: ({})
    property var episodes: []
    property var siblings: []
    // 扫描进行中（含全量扫描与单条目重扫），用来禁用「重新扫描」按钮避免并发。
    readonly property bool scannerRunning:
        (typeof scanner !== "undefined" && scanner) ? scanner.running : false
    // 外部 SVG 图标的目录基地址（与 NavIcon 同一来源，见 QmlApp 注入）
    property string iconsBase: typeof iconsBaseUrl !== "undefined"
                               ? iconsBaseUrl : ""

    // ---- 标签状态 ----
    // 展示用 tagRows 与编辑草稿 editApi/editUser 分离，编辑操作即时落库。
    property var tagRows: []
    property bool editingTags: false
    property var editApi: []        // [{name, deleted}]
    property var editUser: []       // [string]
    property string newTagText: ""
    // 收藏状态写入中（防连点，期间选择器置灰）。
    property bool collectBusy: false
    // 点击后立即显示的收藏状态（0=无待确认），乐观更新；写失败由 load() 弹回。
    property int collectPending: 0
    // 选择器显示值：待确认点击优先，其次才是本地快照。
    readonly property int collectShown: root.collectPending
                                       || (root.subject.collectType || 0)
    // 收藏状态选项，与海报墙筛选共用同一份后端定义。
    readonly property var collectOptions: typeof library !== "undefined"
                                          && library && library.collectOptions
                                          ? library.collectOptions : []

    // 载入条目并重置页面状态；会触发收藏状态回查与标签补拉。
    function load(sid) {
        root.subjectId = sid
        root.subject = library.subject(sid)
        root.episodes = library.episodes(sid)
        root.siblings = library.series_siblings(sid)
        root.resetTagState()
        // 清写入态必须在赋值 root.subject 之后，否则会闪回旧条目的选中值。
        root.collectPending = 0
        root.collectBusy = false
        // 每次都请求补齐收藏状态（有缓存则不联网）；不要加 collectType==0 判断
        // 或去掉后端去重闸门，否则会自激循环。
        if (typeof library !== "undefined" && library)
            library.requestCollectType(sid)
        // 存量条目自动补拉标签（异步，已有则空操作）；失败只写日志，下次进入重试。
        if (root.tagRows.length === 0 && (root.subject.bangumiId || 0) > 0
                && typeof library !== "undefined" && library)
            library.requestTagFetch(root.subjectId)
        // 按顺序对应的条目每次载入都提示（可点击跳设置页）：集数按数量猜，不准确。
        if (root.subject.epAlignOrder === true)
            root.statusMessage(
                "集数按顺序对应，可能不准确 · 点击前往设置",
                true, "settings")
        epList.contentY = 0
    }

    // 重取 tag 但保留编辑态：tagsChanged 也由本页写库触发，清编辑态会让面板自动关闭。
    function reloadTagRows() {
        if (typeof library !== "undefined" && library)
            root.tagRows = library.subjectTags(root.subjectId)
        else
            root.tagRows = []
    }

    // 只重取集数，不调 load() 以免滚回顶部并打断标签编辑。
    function refreshEpisodes() {
        if (root.subjectId <= 0 || typeof library === "undefined" || !library)
            return
        root.episodes = library.episodes(root.subjectId)
    }

    // 只重取收藏状态并返回是否变化，不调 load() 以免打断用户翻集数。
    function refreshCollectType() {
        if (root.subjectId <= 0 || typeof library === "undefined" || !library)
            return false
        var fresh = library.subject(root.subjectId)
        var now = (fresh && fresh.collectType) || 0
        if (now === (root.subject.collectType || 0))
            return false
        // property var 字典原地改字段不触发绑定重算，必须复制后整体赋值。
        var copy = {}
        for (const k in root.subject)
            copy[k] = root.subject[k]
        copy.collectType = now
        root.subject = copy
        // 解锁选择器（与 Main.qml 的 onCollectTypeChanged 同一套收尾）
        root.collectBusy = false
        root.collectPending = 0
        return true
    }

    // 重取 tag 并退出编辑态（打开页面或点 × 时调用）。
    function resetTagState() {
        root.reloadTagRows()
        root.editingTags = false
        root.editApi = []
        root.editUser = []
        root.newTagText = ""
    }

    // 展示用 tag（过滤已删除的接口 tag）。
    function activeTags() {
        var out = []
        for (let i = 0; i < root.tagRows.length; i++)
            if (!root.tagRows[i].deleted)
                out.push(root.tagRows[i].name)
        return out
    }

    // 从当前数据复制编辑草稿；property var 数组须整体赋值才触发绑定。
    function startEditTags() {
        var api = []
        var user = []
        for (let i = 0; i < root.tagRows.length; i++) {
            const t = root.tagRows[i]
            if (t.isApi)
                api.push({ "name": t.name, "deleted": t.deleted === true })
            else
                user.push(t.name)
        }
        root.editApi = api
        root.editUser = user
        root.editingTags = true
    }

    // 切换接口 tag 的删除/恢复并立即写库。
    function toggleApiTag(index) {
        var next = []
        for (let i = 0; i < root.editApi.length; i++) {
            // 必须创建新对象，直接改字段会污染 root.editApi 里的旧项。
            next.push({
                "name": root.editApi[i].name,
                "deleted": i === index ? !root.editApi[i].deleted
                                       : root.editApi[i].deleted
            })
        }
        if (!root.pushTags(next, root.editUser))
            return
        root.editApi = next
    }

    // 移除用户 tag 并立即写库（用户 tag 无可恢复）。
    function removeUserTag(index) {
        var next = []
        for (let i = 0; i < root.editUser.length; i++)
            if (i !== index)
                next.push(root.editUser[i])
        if (!root.pushTags(root.editApi, next))
            return
        root.editUser = next
    }

    // 添加用户 tag 并立即落库；tag 编辑一律即时提交，退出编辑不回滚。
    function addUserTag() {
        var name = root.newTagText.trim()
        if (!name)
            return

        // 查重需同时覆盖用户与接口 tag：后端按 (subject_id, name) 去重，
        // 只查 editUser 时重复接口 tag 会被静默丢弃而界面误报已添加。
        var lower = name.toLowerCase()
        for (let i = 0; i < root.editUser.length; i++) {
            if (root.editUser[i].toLowerCase() === lower) {
                root.statusMessage("标签「" + name + "」已存在", true, "")
                return
            }
        }
        for (let j = 0; j < root.editApi.length; j++) {
            if (root.editApi[j].name.toLowerCase() === lower) {
                // 已删除的接口 tag 提示可点击恢复。
                root.statusMessage(
                    root.editApi[j].deleted
                        ? "「" + name + "」已存在（已删除，点它可恢复）"
                        : "标签「" + name + "」已存在", true, "")
                return
            }
        }

        var next = root.editUser.slice()
        next.push(name)
        // 先写库成功再更新界面。
        if (!root.pushTags(root.editApi, next))
            return
        root.editUser = next
        root.newTagText = ""
        root.statusMessage("已添加标签「" + name + "」", false, "")
    }

    // 提交草稿并返回是否成功；不退出编辑态，退出由调用方 resetTagState()。
    function pushTags(apiStates, userNames) {
        if (typeof library === "undefined" || !library)
            return false
        var r = library.saveSubjectTags(root.subjectId, apiStates, userNames)
        if (!r.ok)
            root.statusMessage(r.message || "保存失败", false, "")
        return r.ok === true
    }

    // 回车/✔ 仅添加当前输入，不退出编辑态；空输入无操作。
    function commitTagInput() {
        if (root.newTagText.trim() === "")
            return
        root.addUserTag()
    }

    // 点击空白清除焦点；DragThreshold 必须保留，否则会抢走左键、破坏文本划选。
    TapHandler {
        acceptedButtons: Qt.LeftButton
        gesturePolicy: TapHandler.DragThreshold
        onTapped: root.forceActiveFocus()
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: Theme.pagePadding
        spacing: Theme.spacingLg

        // ---- 顶部：返回 + 更换海报 + 重新匹配 ----
        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingMd

            // 返回：圆形描边图标按钮（无文字，见 BackButton.qml）
            BackButton {
                objectName: "backButton"
                Layout.alignment: Qt.AlignVCenter
                onClicked: root.backRequested()
            }

            Item { Layout.fillWidth: true }

            // 操作按钮统一用 DetailButton（见 DetailButton.qml）。
            DetailButton {
                objectName: "posterButton"
                text: "更换海报"
                onClicked: root.posterRequested(root.subjectId)
            }

            DetailButton {
                objectName: "rematchButton"
                text: "重新匹配"
                onClicked: root.rematchRequested(root.subjectId)
            }

            // 只重新扫描该条目目录；扫描中禁用，后端也会拒绝并发。
            Row {
                Layout.alignment: Qt.AlignVCenter
                spacing: Theme.spacingSm

                // 纯图标且 tooltip 由组件承载；不要外套 MouseArea，会抢走 hover 事件。
                DetailButton {
                    objectName: "rescanButton"
                    text: ""
                    iconSource: root.iconsBase + "refresh.svg"
                    tooltip: "重新扫描该条目"
                    enabled: !root.scannerRunning
                    anchors.verticalCenter: parent.verticalCenter
                    onClicked: {
                        if (typeof scanner === "undefined" || !scanner)
                            return
                        scanner.startSubject(root.subjectId)
                    }
                }

                AddButton {
                    objectName: "rescanSpinner"
                    anchors.verticalCenter: parent.verticalCenter
                    visible: root.scannerRunning
                    size: 20
                    spinning: true
                }
            }
        }

        // ---- 中部：左封面 + 右信息 ----
        RowLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: Theme.spacingXl

            // 封面与收藏状态选择器同列：放进右侧会被标签展开/收起推着上下移动。
            Column {
                Layout.alignment: Qt.AlignTop
                spacing: Theme.spacingMd

                Rectangle {
                    id: coverBox
                    width: 240
                    height: Math.round(width * Theme.posterRatio)
                    color: Theme.surfaceAlt
                    border.width: Theme.lineThin
                    border.color: Theme.border
                    radius: Theme.radiusMd
                    clip: true

                    Image {
                        id: detailCover
                        anchors.fill: parent
                        source: root.subject.coverUrl || ""
                        fillMode: Image.PreserveAspectFit
                        asynchronous: true
                        visible: status === Image.Ready && source !== ""

                        // 必须给 sourceSize，否则整图传上 GPU 再缩小会丢细节；
                        // 取物理像素 2 倍（推导见 PosterCard.qml）。
                        sourceSize.width: Math.round(width * Screen.devicePixelRatio * 2)
                        sourceSize.height: Math.round(height * Screen.devicePixelRatio * 2)
                    }

                    Text {
                        anchors.centerIn: parent
                        visible: !detailCover.visible
                        text: "无封面"
                        color: Theme.textTertiary
                        font.pixelSize: Theme.fontSm
                    }
                }

                // 写入中置灰但保持显示（隐藏会让下方上移再跳回）；未连 Bangumi 时只写本地。
                CollectTypeSelector {
                    id: collectBox
                    objectName: "collectTypeSelector"
                    width: parent.width
                    options: root.collectOptions
                    currentValue: root.collectShown
                    interactive: root.subjectId > 0 && !root.collectBusy
                    onActivated: function (value) {
                        if (typeof library === "undefined" || !library)
                            return
                        // 点当前状态须在此挡掉：后端同值时不发 collectTypeChanged，
                        // collectBusy 永远解不开。
                        if (value === root.collectShown)
                            return
                        // 乐观更新：这一帧就点亮，失败由 collectTypeChanged → load() 弹回。
                        root.collectPending = value
                        root.collectBusy = true
                        library.setCollectType(root.subjectId, value)
                    }
                }
            }

            ColumnLayout {
                Layout.fillWidth: true
                Layout.fillHeight: true
                spacing: Theme.spacingSm

                RowLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSm

                    CopyableText {
                        Layout.fillWidth: true
                        text: root.subject.title || ""
                        color: Theme.textPrimary
                        font.pixelSize: Theme.fontXl
                        font.weight: Font.DemiBold
                        // CopyableText 无 elide/行数上限，限高并裁剪近似两行。
                        wrapMode: TextEdit.Wrap
                        Layout.maximumHeight: Theme.fontXl * 2.4
                    }

                    // 仅已关联 Bangumi 时显示（与后端 openSubjectPage 判断一致）。
                    Item {
                        id: bgmLinkButton
                        objectName: "bgmLinkButton"   // 诊断/探针用
                        Layout.alignment: Qt.AlignTop | Qt.AlignRight
                        implicitWidth: 24
                        implicitHeight: 24
                        visible: (root.subject.bangumiId || 0) > 0

                        readonly property bool _hovered: linkMouse.containsMouse

                        NavIcon {
                            anchors.fill: parent
                            kind: "link"
                            color: bgmLinkButton._hovered
                                   ? Theme.accent : Theme.textTertiary
                            opacity: bgmLinkButton._hovered ? 1 : 0.75
                            Behavior on opacity {
                                NumberAnimation { duration: Theme.durFast }
                            }
                        }

                        Rectangle {
                            anchors.horizontalCenter: parent.horizontalCenter
                            anchors.bottom: parent.bottom
                            width: parent.width * 0.7
                            height: Theme.lineThin
                            radius: height / 2
                            color: Theme.accent
                            opacity: bgmLinkButton._hovered ? 1 : 0
                            Behavior on opacity {
                                NumberAnimation { duration: Theme.durFast }
                            }
                        }

                        MouseArea {
                            id: linkMouse
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: {
                                if (typeof library === "undefined" || !library)
                                    return
                                if (!library.openSubjectPage(root.subjectId))
                                    root.statusMessage(
                                        "未关联 Bangumi，无法打开",
                                        false, "")
                            }

                            ToolTip.visible: containsMouse
                            ToolTip.delay: 600
                            ToolTip.text: "在 Bangumi 查看"
                        }
                    }
                }

                // 单行、超长由外层裁切（TextEdit 无 elide）。
                CopyableText {
                    Layout.fillWidth: true
                    visible: (root.subject.name || "") !== ""
                    text: root.subject.name || ""
                    color: Theme.textSecondary
                    font.pixelSize: Theme.fontMd
                }

                CopyableText {
                    Layout.fillWidth: true
                    text: root.buildMeta()
                    color: Theme.textTertiary
                    font.pixelSize: Theme.fontSm
                }

                // 路径单独一行：拼进 meta 会被 elide 截断，且需要独立热区。
                Item {
                    id: folderRow
                    Layout.fillWidth: true
                    implicitHeight: folderLabel.implicitHeight
                    visible: (root.subject.folderPath || "") !== ""

                    // 悬停态，由覆盖层 MouseArea 上报。
                    property bool hovered: false

                    // 只能用普通 Text：CopyableText 的 TextEdit 会独占 grab，
                    // 使 TapHandler 不触发。
                    Text {
                        id: folderLabel
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.verticalCenter: parent.verticalCenter

                        text: root.subject.folderPath || ""
                        color: folderRow.hovered ? Theme.accent
                                                 : Theme.textTertiary
                        font.pixelSize: Theme.fontSm
                        wrapMode: Text.NoWrap
                        elide: Text.ElideRight

                        Behavior on color {
                            ColorAnimation { duration: Theme.durFast }
                        }

                        // 宽度用 contentWidth，避免越过省略号拖到行尾。
                        Rectangle {
                            anchors.bottom: parent.bottom
                            anchors.left: parent.left
                            width: folderRow.hovered
                                   ? Math.min(folderLabel.contentWidth,
                                              folderLabel.width) : 0
                            height: Theme.lineThin
                            radius: height / 2
                            color: Theme.accent
                            opacity: folderRow.hovered ? 1 : 0
                            Behavior on opacity {
                                NumberAnimation { duration: Theme.durFast }
                            }
                        }
                    }

                    // 整行可点（声明在 Text 后即在上层）；下方无 TextEdit，不会抢事件。
                    MouseArea {
                        id: folderClick
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onEntered: folderRow.hovered = true
                        onExited: folderRow.hovered = false
                        onClicked: root.openFolder()
                    }
                }

                // 展示态 tag；点击接口 tag 可删除/恢复，用户 tag 点击移除。
                Flow {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSm
                    visible: !root.editingTags && root.tagRows.length > 0

                    // tag 全删光时仍保留「修改」按钮以便恢复。
                    Repeater {
                        model: root.activeTags()

                        Rectangle {
                            required property var modelData
                            width: tagText.implicitWidth + Theme.spacingMd * 2
                            height: 24
                            radius: height / 2
                            color: Theme.surfaceAlt
                            border.width: Theme.lineThin
                            border.color: Theme.border

                            Text {
                                id: tagText
                                anchors.centerIn: parent
                                text: modelData
                                color: Theme.textSecondary
                                font.pixelSize: Theme.fontXs
                            }
                        }
                    }

                    // tagRows 非空即显示（含全删光），高度与 chip 一致（24px）。
                    PillActionButton {
                        bodyHeight: 24      // 与 tag chip 高度一致
                        text: "修改标签"     // 悬停提示（图标本身无文字）
                        iconSource: root.iconsBase !== ""
                                   ? root.iconsBase + "pen.svg" : ""
                        onClicked: root.startEditTags()
                    }
                }

                // 编辑态：接口 tag（含置灰）+ 用户 tag + 输入框 + ✔ / ×
                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSm
                    visible: root.editingTags

                    Text {
                        Layout.fillWidth: true
                        text: "改动即时生效：点标签可删除 / 恢复（灰色删除线的不再展示）；"
                              + "输入后点 ✔ 添加。点 × 收起编辑面板。"
                        color: Theme.textTertiary
                        font.pixelSize: Theme.fontXs
                        wrapMode: Text.WordWrap
                    }

                    Flow {
                        Layout.fillWidth: true
                        spacing: Theme.spacingSm

                        // 接口 tag 保留原顺序，已删除的置灰可恢复。
                        Repeater {
                            model: root.editApi

                            Rectangle {
                                required property var modelData
                                required property int index
                                width: editTagText.implicitWidth + Theme.spacingMd * 2
                                height: 24
                                radius: height / 2
                                color: modelData.deleted ? "transparent"
                                                         : Theme.surfaceAlt
                                border.width: Theme.lineThin
                                border.color: Theme.border
                                opacity: modelData.deleted ? 0.55 : 1.0

                                Text {
                                    id: editTagText
                                    anchors.centerIn: parent
                                    text: modelData.name
                                    font.pixelSize: Theme.fontXs
                                    font.strikeout: modelData.deleted
                                    color: modelData.deleted ? Theme.textTertiary
                                                             : Theme.textSecondary
                                }

                                MouseArea {
                                    anchors.fill: parent
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.toggleApiTag(index)
                                }
                            }
                        }

                        // 用户 tag（点击即从草稿移除）
                        Repeater {
                            model: root.editUser

                            Rectangle {
                                required property var modelData
                                required property int index
                                width: userTagText.implicitWidth
                                       + userTagX.implicitWidth + Theme.spacingMd * 2
                                height: 24
                                radius: height / 2
                                color: Theme.accentSoft
                                border.width: Theme.lineThin
                                border.color: Theme.accent

                                Row {
                                    anchors.centerIn: parent
                                    spacing: 4

                                    Text {
                                        id: userTagText
                                        anchors.verticalCenter: parent.verticalCenter
                                        text: modelData
                                        color: Theme.accent
                                        font.pixelSize: Theme.fontXs
                                    }

                                    Text {
                                        id: userTagX
                                        anchors.verticalCenter: parent.verticalCenter
                                        text: "✕"
                                        color: Theme.textTertiary
                                        font.pixelSize: Theme.fontXs
                                    }
                                }

                                MouseArea {
                                    anchors.fill: parent
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.removeUserTag(index)
                                }
                            }
                        }
                    }

                    // 留白给浮动标签，避免浮起时压到上方 chip。
                    Item {
                        Layout.fillWidth: true
                        Layout.preferredHeight: 12
                    }

                    // ✔ 仅添加不清编辑态，× 是唯一退出入口。
                    Row {
                        spacing: Theme.spacingSm

                        Rectangle {
                            id: tagField
                            width: 180
                            height: 24                  // 与 tag chip / 圆钮同高
                            radius: 12                  // 胶囊端（= 半高）
                            color: "transparent"
                            border.width: tagInput.activeFocus
                                          ? Theme.lineThick : Theme.lineThin
                            border.color: tagInput.activeFocus
                                          ? Theme.accent : Theme.border

                            readonly property bool floated:
                                tagInput.activeFocus || root.newTagText !== ""

                            Behavior on border.color {
                                ColorAnimation { duration: Theme.durFast }
                            }

                            TextInput {
                                id: tagInput
                                objectName: "detailTagInput"   // 诊断/探针用
                                anchors.fill: parent
                                anchors.leftMargin: Theme.spacingMd
                                anchors.rightMargin: Theme.spacingMd
                                verticalAlignment: TextInput.AlignVCenter
                                color: Theme.textPrimary
                                font.pixelSize: Theme.fontXs
                                clip: true
                                text: root.newTagText
                                // TextInput 默认 false，不开启鼠标选不中字。
                                selectByMouse: true
                                onTextEdited: root.newTagText = tagInput.text
                                onAccepted: root.commitTagInput()
                                Keys.onEscapePressed: root.resetTagState()
                            }

                            Text {
                                id: tagLabel
                                x: tagField.floated ? 10 : Theme.spacingMd
                                // 抬到框外而非上移半字：框仅 24px 高，半移会与输入内容重叠。
                                y: tagField.floated ? -height
                                                    : (tagField.height - height) / 2
                                text: "标签"
                                color: tagField.floated
                                       ? Theme.accent : Theme.textTertiary
                                font.pixelSize: tagField.floated
                                                ? Theme.fontXs : Theme.fontSm

                                Behavior on x {
                                    NumberAnimation { duration: Theme.durFast }
                                }
                                Behavior on y {
                                    NumberAnimation { duration: Theme.durFast }
                                }
                                Behavior on color {
                                    ColorAnimation { duration: Theme.durFast }
                                }

                                // 垫页面底色遮出边框断口；z:-1 画在文字下、边框上。
                                Rectangle {
                                    anchors.fill: parent
                                    anchors.margins: -3
                                    color: Theme.windowBg
                                    visible: tagField.floated
                                    z: -1
                                }
                            }
                        }

                        // 仅添加，不退出编辑态。
                        PillActionButton {
                            objectName: "tagConfirmBtn"
                            text: "添加标签"
                            glyph: "✔"
                            onClicked: root.commitTagInput()
                        }

                        // 仅收起编辑面板；改动已即时落库。
                        PillActionButton {
                            objectName: "tagCancelBtn"
                            text: "完成编辑"
                            glyph: "✕"
                            danger: true
                            onClicked: root.resetTagState()
                        }
                    }
                }

                // 用 Flow 而非 Row：标题过长时 Row 不折行，会溢出窗口右边。
                Flow {
                    objectName: "siblingRow"
                    Layout.fillWidth: true
                    spacing: Theme.spacingSm
                    visible: root.siblings.length > 0

                    Text {
                        text: "同系列："
                        color: Theme.textTertiary
                        font.pixelSize: Theme.fontSm
                        // Flow 不认 anchors，用高度 + 垂直居中与 26px 按钮对齐
                        height: 26
                        verticalAlignment: Text.AlignVCenter
                    }

                    Repeater {
                        model: root.siblings
                        delegate: Rectangle {
                            required property var modelData
                            width: sibLabel.implicitWidth + Theme.spacingMd * 2
                            height: 26
                            radius: Theme.radiusSm
                            color: sibMouse.containsMouse ? Theme.accentSoft
                                                          : Theme.fade(Theme.accentSoft)
                            border.width: Theme.lineThin
                            border.color: sibMouse.containsMouse ? Theme.accent : Theme.border

                            Behavior on color { ColorAnimation { duration: Theme.durFast } }

                            Text {
                                id: sibLabel
                                anchors.centerIn: parent
                                // 显示完整条目名：截掉 seriesName 前缀可能删掉唯一辨识部分。
                                text: modelData.title
                                color: Theme.textPrimary
                                font.pixelSize: Theme.fontSm
                            }

                            MouseArea {
                                id: sibMouse
                                anchors.fill: parent
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: root.load(modelData.id)
                            }
                        }
                    }
                }

                Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: Theme.lineThin
                    color: Theme.border
                }

                // ---- 集数列表 ----
                ListView {
                    id: epList
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    clip: true
                    model: root.episodes
                    spacing: Theme.lineThin
                    boundsBehavior: Flickable.StopAtBounds
                    // 底部留出导航浮层高度，避免最后几行被挡住。
                    bottomMargin: Theme.navContentGutter

                    ScrollBar.vertical: AppScrollBar {
                        id: vbar
                        policy: ScrollBar.AsNeeded
                    }

                    // 点空白让输入框失焦：z:-1 压在集数行下方，
                    // onPressed 先清焦点再 accepted=false 交还列表。
                    MouseArea {
                        width: epList.width
                        height: epList.contentHeight
                        z: -1
                        onPressed: function (mouse) {
                            root.forceActiveFocus()
                            mouse.accepted = false
                        }
                    }

                    delegate: Rectangle {
                        id: epRow
                        required property var modelData

                        // 让出滚动条宽度，避免滑块压在行内容上。
                        width: epList.width - (vbar.visible ? vbar.width : 0)
                        height: 48
                        color: epMouse.containsMouse ? Theme.hoverFillStrong
                                                     : Theme.fade(Theme.hoverFillStrong)

                        Behavior on color { ColorAnimation { duration: Theme.durFast } }

                        Row {
                            anchors.fill: parent
                            anchors.leftMargin: Theme.spacingMd
                            anchors.rightMargin: Theme.spacingMd
                            spacing: Theme.spacingMd

                            // 固定 76 宽保持集名起始位置不变；长标签撑开列宽。
                            Item {
                                id: epBadgeSlot
                                anchors.verticalCenter: parent.verticalCenter
                                width: Math.max(76, epBadge.width)
                                height: 20

                                // 序号徽标：正片显示 EP + 集号，附加内容直接显示标签。
                                Rectangle {
                                    id: epBadge
                                    anchors.left: parent.left
                                    anchors.verticalCenter: parent.verticalCenter
                                    width: Math.max(28, epLabel.implicitWidth + 10)
                                    height: 20
                                    radius: Theme.radiusSm
                                    color: Theme.accentSoft

                                    Text {
                                        id: epLabel
                                        anchors.centerIn: parent
                                        text: (modelData.epLabel || "") !== ""
                                              ? modelData.epLabel
                                              : "EP" + root.fmtIndex(modelData)
                                        color: Theme.accent
                                        font.pixelSize: Theme.fontXs
                                    }
                                }
                            }

                            Text {
                                anchors.verticalCenter: parent.verticalCenter
                                width: parent.width - epBadgeSlot.width
                                       - markLabel.width - Theme.spacingMd * 2
                                text: modelData.title
                                color: modelData.watched
                                       ? Theme.textTertiary : Theme.textPrimary
                                font.pixelSize: Theme.fontMd
                                elide: Text.ElideRight
                            }

                            Text {
                                id: markLabel
                                anchors.verticalCenter: parent.verticalCenter
                                text: modelData.watched ? "✓" : ""
                                color: Theme.successColor
                                font.pixelSize: Theme.fontMd
                            }
                        }

                        Rectangle {
                            anchors.bottom: parent.bottom
                            width: parent.width
                            height: Theme.lineThin
                            color: Theme.border
                            opacity: 0.5
                        }

                        // 双击才播放，避免滚动/单击误触；单击只负责悬停高亮。
                        MouseArea {
                            id: epMouse
                            anchors.fill: parent
                            hoverEnabled: true
                            onDoubleClicked: root.playEpisode(modelData.id)
                        }
                    }

                    footer: Text {
                        width: epList.width - (vbar.visible ? vbar.width : 0)
                        height: visible ? 80 : 0
                        visible: root.episodes.length === 0
                        text: "没有集数"
                        color: Theme.textTertiary
                        font.pixelSize: Theme.fontMd
                        horizontalAlignment: Text.AlignHCenter
                        verticalAlignment: Text.AlignVCenter
                    }
                }
            }
        }
    }

    // ---- 「删除」悬浮按钮 ----
    // 必为 ColumnLayout 的兄弟项，位置与海报墙按钮共用同一套常量。
    FloatingActionButton {
        id: deleteButton
        objectName: "deleteButton"         // 诊断/探针用
        z: 2
        icon: "trash"
        label: "删除"
        danger: true
        // 仅本实例放大图标；改组件默认值会连带海报墙按钮，
        // 图标尺寸是 iconRestY/iconFlownY 的输入项，会自动重算布局。
        iconSize: 26
        // 条目未加载完成时不显示，避免误删空条目。
        visible: root.subjectId > 0
        anchors.right: parent.right
        anchors.rightMargin: Theme.pagePadding
        anchors.bottom: parent.bottom
        anchors.bottomMargin: Theme.navBottomMargin + Theme.navPillHeight
                              + Theme.spacingLg

        onClicked: root.deleteRequested(root.subjectId)
    }

    // ---- 信号（由 Main.qml 接）----
    signal playEpisode(int episodeId)
    signal rematchRequested(int subjectId)
    signal posterRequested(int subjectId)

    // ---- 文案辅助 ----
    // 拼装概要行文案（共 N 集 · 匹配状态）。
    function buildMeta() {
        var parts = []
        if (root.subject.totalEps > 0)
            parts.push("共 " + root.subject.totalEps + " 集")
        // 路径不拼进来：会被 elide 截断且需要独立热区（见 folderRow）。
        if (root.subject.matchState === "pending")
            parts.push("⚠ 匹配待确认，请点右上角「重新匹配」")
        else if (root.subject.matchState === "manual")
            parts.push("已手动指定")
        return parts.join(" · ")
    }

    // 打开媒体库目录；抽成函数供多个入口与自动化验证共用。
    function openFolder() {
        if (typeof library === "undefined" || !library)
            return
        if (!library.openSubjectFolder(root.subjectId))
            root.statusMessage("目录不存在或未设置，无法打开", true, "")
    }

    // 显示文本：优先 epLabel（附加内容的 epIndex 仅排序），否则按序号显示。
    function fmtIndex(item) {
        if (item && item.epLabel)
            return item.epLabel
        var v = item && item.epIndex !== undefined ? item.epIndex : item
        return (Math.round(v * 100) / 100).toString()
    }

}
