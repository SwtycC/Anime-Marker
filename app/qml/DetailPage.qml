pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window      // Screen.devicePixelRatio（封面解码尺寸用）

// library / scanner / iconsBaseUrl 是 Python 注入的上下文属性，静态检查看不到它们。
// qmllint disable unqualified

// 详情页：左封面 + 右信息与集数列表；数据经 library 桥接层同步获取（本地 SQLite）。
Item {
    id: root

    signal backRequested()
    /// 提示消息（由 Main.qml 转成窗口底部浮条）；warn=true 时琥珀色，
    /// action="settings" 时浮条可点击跳转设置页（普通提示传空串）。
    /// 发射时必须把三个参数传齐：Qt 6 缺参会报错且该次提示静默丢失。
    signal statusMessage(string text, bool warn, string action)
    /// 请求删除该条目（确认框与退出/刷新编排由 Main.qml 负责）。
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
    // tagRows 用于展示（过滤 deleted）；编辑态用 editApi/editUser 草稿，
    // 不直接改 tagRows —— 「取消」时直接丢弃即可。
    property var tagRows: []
    property bool editingTags: false
    property var editApi: []        // [{name, deleted}]
    property var editUser: []       // [string]
    property string newTagText: ""
    /// 收藏状态正在写入（防连点；写入期间选择器置灰）
    property bool collectBusy: false
    /// 点击后立刻显示的状态（0 = 没有待确认的点击），用于乐观更新：
    /// 点亮按钮避免等待；写失败由 load() 清掉弹回（视觉以库/远端结果为准）。
    property int collectPending: 0
    /// 选择器当前该显示的值：待确认的点击优先，其次才是本地快照。
    readonly property int collectShown: root.collectPending
                                       || (root.subject.collectType || 0)
    /// 收藏状态选项（想看/看过/在看/搁置/抛弃）；从后端取，与海报墙筛选面板
    /// 共用一份，避免两处枚举不一致。
    readonly property var collectOptions: typeof library !== "undefined"
                                          && library && library.collectOptions
                                          ? library.collectOptions : []

    /// 载入条目并重置页面状态；会触发收藏状态回查与标签补拉。
    function load(sid) {
        root.subjectId = sid
        root.subject = library.subject(sid)
        root.episodes = library.episodes(sid)
        root.siblings = library.series_siblings(sid)
        root.resetTagState()
        // 先清收藏写入态，避免上一条目残留的 busy/pending 锁住或污染新条目；
        // 必须在 root.subject 赋值之后，否则会闪回旧条目的选中值。
        root.collectPending = 0
        root.collectBusy = false
        // 每次都让后端补齐收藏状态（缓存有则不联网，每轮最多回查一次）；
        // 别加「collectType == 0 才调」判据，也别去掉后端去重闸门，否则会自激循环。
        if (typeof library !== "undefined" && library)
            library.requestCollectType(sid)
        // 存量条目自动补拉标签（异步，已有则是空操作）；结果只写日志，下次进入自动重试。
        if (root.tagRows.length === 0 && (root.subject.bangumiId || 0) > 0
                && typeof library !== "undefined" && library)
            library.requestTagFetch(root.subjectId)
        // 按顺序对应的条目每次载入都弹警示（可点击直达设置页）：集数是按数量猜的，
        // 不如按号匹配可靠（见 scanner._align_by_order）。
        if (root.subject.epAlignOrder === true)
            root.statusMessage(
                "集数按顺序对应，可能不准确 · 点击前往设置",
                true, "settings")
        epFlick.contentY = 0
    }

    /// 只从桥接层重取 tag（不动编辑态、不清草稿）；tagsChanged 也会由本页
    /// 自身写库触发，必须保留编辑态，否则点一次 ✔ 面板就自己关了。
    function reloadTagRows() {
        if (typeof library !== "undefined" && library)
            root.tagRows = library.subjectTags(root.subjectId)
        else
            root.tagRows = []
    }

    /// 只重取集数与统计（episodesChanged 触发），不调 load() 以免滚回顶部、
    /// 退出标签编辑态和重发无关请求。
    function refreshEpisodes() {
        if (root.subjectId <= 0 || typeof library === "undefined" || !library)
            return
        root.episodes = library.episodes(root.subjectId)
    }

    /// 只重取收藏状态（subjectsChanged 触发），返回是否真的发生更新；
    /// 不调 load() 以免打断正在翻集数的用户。
    function refreshCollectType() {
        if (root.subjectId <= 0 || typeof library === "undefined" || !library)
            return false
        var fresh = library.subject(root.subjectId)
        var now = (fresh && fresh.collectType) || 0
        if (now === (root.subject.collectType || 0))
            return false
        // root.subject 是 property var 字典，原地改字段不触发绑定重算；
        // 必须复制一份改完再整体赋值。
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

    /// 重取 tag 并退出编辑态（打开页面 / 点 × 退出时调用）
    function resetTagState() {
        root.reloadTagRows()
        root.editingTags = false
        root.editApi = []
        root.editUser = []
        root.newTagText = ""
    }

    /// 展示用的 tag（去掉被删除的接口 tag）
    function activeTags() {
        var out = []
        for (let i = 0; i < root.tagRows.length; i++)
            if (!root.tagRows[i].deleted)
                out.push(root.tagRows[i].name)
        return out
    }

    /// 进入编辑态，从当前数据复制草稿；property var 数组只有整体赋值才通知
    /// 绑定，必须先在局部变量组装好再一次性赋值（push 原地修改不触发）。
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

    /// 切换接口 tag 的删除/恢复并立即写库（见 addUserTag 的说明）。
    function toggleApiTag(index) {
        var next = []
        for (let i = 0; i < root.editApi.length; i++) {
            // 必须创建新对象：直接改 t.deleted 会改到 root.editApi 里的同一对象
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

    /// 编辑态点用户 tag：移除并立即写库（用户加的没有「恢复」一说）。
    function removeUserTag(index) {
        var next = []
        for (let i = 0; i < root.editUser.length; i++)
            if (i !== index)
                next.push(root.editUser[i])
        if (!root.pushTags(root.editApi, next))
            return
        root.editUser = next
    }

    /// 把输入框文字加入用户 tag 并立即落库（tag 编辑操作一律即时提交，
    /// 退出编辑只收起面板、不回滚草稿）。
    function addUserTag() {
        var name = root.newTagText.trim()
        if (!name)
            return

        // 查重须同时覆盖用户 tag 与接口 tag：后端按 (subject_id, name) 去重，
        // 只查 editUser 时重复的接口 tag 会被静默丢弃而界面误报已添加。
        var lower = name.toLowerCase()
        for (let i = 0; i < root.editUser.length; i++) {
            if (root.editUser[i].toLowerCase() === lower) {
                root.statusMessage("标签「" + name + "」已存在", true, "")
                return
            }
        }
        for (let j = 0; j < root.editApi.length; j++) {
            if (root.editApi[j].name.toLowerCase() === lower) {
                // 已被用户删掉的接口 tag：提示可以点它恢复，而不是重复添加
                root.statusMessage(
                    root.editApi[j].deleted
                        ? "「" + name + "」已存在（已删除，点它可恢复）"
                        : "标签「" + name + "」已存在", true, "")
                return
            }
        }

        var next = root.editUser.slice()
        next.push(name)
        // 先写库：成功才更新界面（避免"界面加上了、库里没有"）
        if (!root.pushTags(root.editApi, next))
            return
        root.editUser = next
        root.newTagText = ""
        root.statusMessage("已添加标签「" + name + "」", false, "")
    }

    /// 把草稿提交给桥接层并返回是否成功；成功后不退出编辑态，
    /// 需要退出的地方显式调用 resetTagState()。
    function pushTags(apiStates, userNames) {
        if (typeof library === "undefined" || !library)
            return false
        var r = library.saveSubjectTags(root.subjectId, apiStates, userNames)
        if (!r.ok)
            root.statusMessage(r.message || "保存失败", false, "")
        return r.ok === true
    }

    /// 回车 / ✔：仅添加当前输入，不退出编辑态；空输入无操作，
    /// 退出编辑统一走 ×。
    function commitTagInput() {
        if (root.newTagText.trim() === "")
            return
        root.addUserTag()
    }

    // 点击空白让输入框交出焦点；DragThreshold 必须保留，否则铺满整页的
    // TapHandler 会抢走左键、破坏文本划选（点在可划选文字上也不会触发 tap）。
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

            // 操作按钮统一用 DetailButton（胶囊 + 悬停主题色，见 DetailButton.qml）。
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

            // 重新扫描该条目（只跑该目录）；扫描进行中禁用，ScannerBridge 也会拒绝。
            Row {
                Layout.alignment: Qt.AlignVCenter
                spacing: Theme.spacingSm

                // 纯图标模式，与其他胶囊按钮同高；tooltip 由组件自身承载，
                // 不要外套 MouseArea（会抢走 hover 事件）。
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

                // 扫描中在按钮右侧转圈（按钮自身禁用变灰）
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

            // 左列：封面 + 其下的收藏状态选择器；选择器放这里才会随封面移动，
            // 放进右侧信息区会被标签的展开/收起推着上下移动。
            Column {
                Layout.alignment: Qt.AlignTop
                spacing: Theme.spacingMd

                // 封面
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

                        // 必须给 sourceSize：否则原图整张传上 GPU 再一次双线性
                        // 缩小会严重丢细节，倍数取物理像素的 2 倍（推导见 PosterCard.qml）。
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

                // 收藏状态选择器：加载中或写入中置灰但保持显示（隐藏会让下方上移再跳回）；
                // 不要求已匹配 Bangumi，未配置 Token 时后端只写本地。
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
                        // 点当前状态必须在这里挡掉：后端值相同时直接 return 不发
                        // collectTypeChanged，collectBusy 永远解不开，选择器会一直灰着。
                        if (value === root.collectShown)
                            return
                        // 乐观更新：这一帧就点亮，失败由 collectTypeChanged → load() 弹回。
                        root.collectPending = value
                        root.collectBusy = true
                        library.setCollectType(root.subjectId, value)
                    }
                }
            }

            // 信息 + 集数
            ColumnLayout {
                Layout.fillWidth: true
                Layout.fillHeight: true
                spacing: Theme.spacingSm

                // 标题行：标题占满剩余宽度，右侧 Bangumi 链接按钮固定不拉伸。
                RowLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSm

                    // 标题：CopyableText 支持右键复制，最多显示两行高度。
                    CopyableText {
                        Layout.fillWidth: true
                        text: root.subject.title || ""
                        color: Theme.textPrimary
                        font.pixelSize: Theme.fontXl
                        font.weight: Font.DemiBold
                        // TextEdit 没有 elide/行数上限，限制两行高度并 clip 近似「最多两行」。
                        wrapMode: TextEdit.Wrap
                        Layout.maximumHeight: Theme.fontXl * 2.4
                    }

                    // 跳转 Bangumi 条目页；仅在已关联 Bangumi 时显示，
                    // 未匹配条目没有 bangumi_id（与后端 openSubjectPage 的判断一致）。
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

                        // 悬停时在图标下加一条主题色下划线，强化「可点链接」的暗示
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

                // 原名（日文/罗马音）：可划选复制，单行、超长由外层裁切（TextEdit 无 elide）。
                CopyableText {
                    Layout.fillWidth: true
                    visible: (root.subject.name || "") !== ""
                    text: root.subject.name || ""
                    color: Theme.textSecondary
                    font.pixelSize: Theme.fontMd
                }

                // 概要行（共 N 集 · 匹配状态）
                CopyableText {
                    Layout.fillWidth: true
                    text: root.buildMeta()
                    color: Theme.textTertiary
                    font.pixelSize: Theme.fontSm
                }

                // 媒体库目录：单独一行、路径本身可点开资源管理器（拼进 meta 会被
                // elide 截掉，且它需要自己的热区与悬停下划线）。
                Item {
                    id: folderRow
                    Layout.fillWidth: true
                    implicitHeight: folderLabel.implicitHeight
                    visible: (root.subject.folderPath || "") !== ""

                    /// 悬停态，由下面的覆盖层 MouseArea 上报。
                    property bool hovered: false

                    // 这里只能用普通 Text：CopyableText 内的 TextEdit 会独占 grab，
                    // 使 TapHandler 不触发；取舍是点一下打开目录而非复制路径。
                    Text {
                        id: folderLabel
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.verticalCenter: parent.verticalCenter

                        text: root.subject.folderPath || ""
                        color: folderRow.hovered ? Theme.accent
                                                 : Theme.textTertiary
                        font.pixelSize: Theme.fontSm
                        // Text 有 elide，超长路径带省略号（TextEdit 没有 elide）。
                        wrapMode: Text.NoWrap
                        elide: Text.ElideRight

                        Behavior on color {
                            ColorAnimation { duration: Theme.durFast }
                        }

                        // 下划线贴文字底边；宽度用 contentWidth 而非 implicitWidth，
                        // 否则会越过省略号拖到行尾。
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

                    // 覆盖整行的 MouseArea（声明在 Text 之后 = 在上层）独占左键，
                    // 整行可点更宽容；下面没有 TextEdit，不会抢事件。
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

                // 标签区（展示态 / 编辑态二选一）：点接口 tag 切换删除↔恢复并置灰加线，
                // 用户 tag 点击移除；无 tag 时自动补拉，拉取期间不显示占位。
                Flow {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSm
                    visible: !root.editingTags && root.tagRows.length > 0

                    // 展示 chip（tag 全删光时只剩「修改」按钮以便恢复）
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

                    // 编辑入口（tagRows 非空即显示，即使全删光）；
                    // 用 PillActionButton 与 chip 同高（24px），悬停浮起变色。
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
                    // 不加 topPadding（ColumnLayout 没有），留白由 spacing 提供；
                    // 输入框浮动标签的底色会遮住途经内容。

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

                        // 接口 tag（保留原始顺序，删过的置灰可复活）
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
                                    // 已删除的加删除线，明示"确定后不再展示"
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

                    // 显式留白：输入框浮动标签会浮到框上方约一字高，紧跟 chip 会插进其空隙；
                    // ColumnLayout 没有 topPadding。
                    Item {
                        Layout.fillWidth: true
                        Layout.preferredHeight: 12
                    }

                    // 输入框为浮动标签样式（原版见 uiverse.io alexruix/slippery-snail-18）；
                    // ✔ 仅添加、不清空编辑态，× 是唯一的退出编辑入口。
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

                            // 浮起条件：聚焦或非空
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
                                // 裸 TextInput 默认 false，不打开就选不中字（同 AppTextField）
                                selectByMouse: true
                                onTextEdited: root.newTagText = tagInput.text
                                // 回车 = 点 ✔（有内容则添加）
                                onAccepted: root.commitTagInput()
                                // Esc = 点 ×（放弃编辑退出）
                                Keys.onEscapePressed: root.resetTagState()
                            }

                            Text {
                                id: tagLabel
                                x: tagField.floated ? 10 : Theme.spacingMd
                                // 完全抬到框外（-height）而非原版 -50%：本框只有 24px 高，
                                // 上移半字会与输入内容重叠。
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

                                // 浮起时垫一层页面底色遮出边框断口（z:-1 画在父项文字之下、边框之上）
                                Rectangle {
                                    anchors.fill: parent
                                    anchors.margins: -3
                                    color: Theme.windowBg
                                    visible: tagField.floated
                                    z: -1
                                }
                            }
                        }

                        // ✔ 仅添加（输入框为空时点击无效果，不会退出）
                        PillActionButton {
                            objectName: "tagConfirmBtn"
                            text: "添加标签"
                            glyph: "✔"
                            onClicked: root.commitTagInput()
                        }

                        // × 是唯一的退出编辑入口；不是放弃修改（改动都已即时落库）。
                        PillActionButton {
                            objectName: "tagCancelBtn"
                            text: "完成编辑"
                            glyph: "✕"
                            danger: true
                            onClicked: root.resetTagState()
                        }
                    }
                }

                // 同系列切换用 Flow 而非 Row：标题长时 Row 不会折行，
                // 超出部分会溢出窗口右边永远点不到。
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
                                // 显示完整条目名：截掉与 seriesName 重复的前缀常会
                                // 删掉系列唯一辨识部分（如只剩一个「！」）。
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
                Flickable {
                    id: epFlick
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    clip: true
                    contentWidth: width
                    contentHeight: epColumn.implicitHeight
                    boundsBehavior: Flickable.StopAtBounds
                    ScrollBar.vertical: AppScrollBar { policy: ScrollBar.AsNeeded }

                    // 点列表空白处让输入框失焦：铺满内容高度、z:-1 压到集数行下方，
                    // onPressed 先清焦点再 accepted=false 交还 Flickable（同 SettingsPage）。
                    MouseArea {
                        width: epFlick.width
                        height: epFlick.contentHeight
                        z: -1
                        onPressed: function (mouse) {
                            root.forceActiveFocus()
                            mouse.accepted = false
                        }
                    }

                    Column {
                        id: epColumn
                        width: epFlick.width
                        spacing: Theme.lineThin

                        Repeater {
                            model: root.episodes

                            delegate: Rectangle {
                                required property var modelData

                                width: epColumn.width
                                height: 40
                                color: epMouse.containsMouse ? Theme.hoverFillStrong
                                                             : Theme.fade(Theme.hoverFillStrong)

                                Behavior on color { ColorAnimation { duration: Theme.durFast } }

                                Row {
                                    anchors.fill: parent
                                    anchors.leftMargin: Theme.spacingMd
                                    anchors.rightMargin: Theme.spacingMd
                                    spacing: Theme.spacingMd

                                    Text {
                                        anchors.verticalCenter: parent.verticalCenter
                                        // 固定 76 宽让各行标题左对齐；附加内容标签（如「WEB予告 #02」）可能较长
                                        width: 76
                                        text: root.fmtIndex(modelData)
                                        color: Theme.textTertiary
                                        font.pixelSize: Theme.fontSm
                                        wrapMode: Text.NoWrap
                                    }

                                    Text {
                                        anchors.verticalCenter: parent.verticalCenter
                                        width: parent.width - 76 - markLabel.width
                                               - Theme.spacingMd * 3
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
                                    opacity: 0.6
                                }

                                // 双击才播放：单击误触代价大（滚动列表时容易点到），
                                // 单击只负责 hover 高亮。
                                MouseArea {
                                    id: epMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    onDoubleClicked: root.playEpisode(modelData.id)
                                }
                            }
                        }

                        // 空状态
                        Text {
                            width: epColumn.width
                            height: 80
                            visible: root.episodes.length === 0
                            text: "没有集数"
                            color: Theme.textTertiary
                            font.pixelSize: Theme.fontMd
                            horizontalAlignment: Text.AlignHCenter
                            verticalAlignment: Text.AlignVCenter
                        }

                        // 底部留白，避免最后一行被悬浮导航遮挡
                        Item {
                            width: 1
                            height: Theme.navContentGutter
                        }
                    }
                }
            }
        }
    }

    // ---- 「删除」悬浮按钮 ----
    // 样式与海报墙的添加按钮一致（仅 danger 与图标/文案不同），必须是
    // ColumnLayout 的兄弟项，并与海报墙使用同一套位置常量。
    FloatingActionButton {
        id: deleteButton
        objectName: "deleteButton"         // 诊断/探针用
        z: 2
        icon: "trash"
        label: "删除"
        danger: true
        // 垃圾桶图标比默认大一号；只覆盖本实例，改组件属性会把海报墙按钮也放大。
        // 图标尺寸是 iconRestY/iconFlownY 的输入项，会自动重算居中与距离。
        iconSize: 26
        // 条目未加载完成时（subjectId=0）不显示，避免删了个空的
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
    /// 拼装概要行文案（共 N 集 · 匹配状态）。
    function buildMeta() {
        var parts = []
        if (root.subject.totalEps > 0)
            parts.push("共 " + root.subject.totalEps + " 集")
        // 路径不拼进这一行：整行 elide 会截掉最长的路径，且它需要独立热区（见 folderRow）。
        if (root.subject.matchState === "pending")
            parts.push("⚠ 匹配待确认，请点右上角「重新匹配」")
        else if (root.subject.matchState === "manual")
            parts.push("已手动指定")
        return parts.join(" · ")
    }

    /// 打开该条目的媒体库目录；抽成函数便于多个入口共用与自动化验证直接调用。
    function openFolder() {
        if (typeof library === "undefined" || !library)
            return
        if (!library.openSubjectFolder(root.subjectId))
            root.statusMessage("目录不存在或未设置，无法打开", true, "")
    }

    /// 集数左列显示文本：优先用 epLabel（附加内容的 epIndex 只是排序值），
    /// 否则按正片序号显示（12 → "12"、12.5 → "12.5"）。
    function fmtIndex(item) {
        if (item && item.epLabel)
            return item.epLabel
        var v = item && item.epIndex !== undefined ? item.epIndex : item
        return (Math.round(v * 100) / 100).toString()
    }

}
