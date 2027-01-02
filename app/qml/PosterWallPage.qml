pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls

// library / settingsBridge 由 Python 注入，qmllint 看不到；关闭 unqualified 告警。
// qmllint disable unqualified

// 海报墙：悬浮搜索栏/筛选排序 + Flow 网格；过滤在 QML 本地完成。
Item {
    id: root

    signal subjectClicked(int subjectId)

    signal addAnimeRequested()

    // library 由运行时注入，独立加载时用 typeof 兜底避免 ReferenceError。
    property var subjects: typeof library !== "undefined" && library
                           ? library.subjects : []

    property alias searchText: searchPill.text
    // 参与匹配与提示文案的关键词（已去首尾空白）。
    readonly property string query: root.searchText.trim()
    // 小写化的 query，避免每次匹配重复转换。
    readonly property string _q: root.query.toLowerCase()

    // ---- 标签 / 状态筛选（面板见 TagFilterPill.qml）----
    // 每类选中的 tag，形如 {"分类": "TV"}；缺省为全部。
    property var tagSelection: ({})
    // 状态筛选：""=全部 / "matched" / "unmatched"。
    property string stateFilter: ""
    readonly property int activeFacetCount: root.countFacets()
    readonly property bool hasFacetFilter: root.activeFacetCount > 0
    // 供外部「返回」入口判断筛选面板是否展开。
    readonly property bool filterOpen: filterPill.opened

    // ---- 排序（面板见 SortPill.qml）----
    // 排序方式由后端持有（需 DB 列与拼音键），QML 只显示与转发。
    readonly property string sortMode: typeof library !== "undefined" && library
                                      ? library.sortMode : "name"
    // 选项由后端提供，避免枚举与文案两处维护。
    readonly property var sortOptions: typeof library !== "undefined" && library
                                      ? library.sortOptions : []
    // 排名刷新状态，供排序面板进度行显示。
    readonly property bool rankRefreshing:
        typeof library !== "undefined" && library ? library.rankRefreshing : false
    readonly property string rankProgressText:
        typeof library !== "undefined" && library ? library.rankProgressText : ""
    readonly property string rankLastRefreshedText:
        typeof library !== "undefined" && library
        ? library.rankLastRefreshedText : ""
    readonly property bool sortOpen: sortPill.opened

    // Bangumi 总开关；关闭时隐藏「排名」排序与「刷新排名」。
    property bool bangumiEnabled: true

    // Bangumi 关闭时去掉「排名」。
    readonly property var effectiveSortOptions: {
        if (root.bangumiEnabled)
            return root.sortOptions
        var out = []
        for (let i = 0; i < root.sortOptions.length; i++) {
            if (root.sortOptions[i].value !== "score")
                out.push(root.sortOptions[i])
        }
        return out
    }

    // 读取 Bangumi 总开关；关闭且按排名排序时调用 library.setSortMode 退回按名称。
    function refreshBangumiEnabled() {
        var enabled = true
        if (typeof settingsBridge !== "undefined" && settingsBridge) {
            let v = settingsBridge.getAll()
            if (v && v["bangumi.enabled"] !== undefined) {
                let s = String(v["bangumi.enabled"]).toLowerCase()
                enabled = (s === "true" || s === "1" || s === "yes")
            }
        }
        bangumiEnabled = enabled
        if (!enabled && root.sortMode === "score"
                && typeof library !== "undefined" && library)
            library.setSortMode("name")
    }

    onVisibleChanged: if (visible) refreshBangumiEnabled()
    Component.onCompleted: refreshBangumiEnabled()

    // 关键词/标签/状态任一筛选生效即为真；各维度间为「且」。
    readonly property bool filtering: root._q.length > 0 || root.hasFacetFilter
    // 当前命中条数；无筛选时等于总数。
    readonly property int matchCount: root.countMatches(root._q)

    // 关键词、搜索框焦点或筛选/排序面板任一开启即视为搜索进行中。
    readonly property bool searchActive: root.filtering || searchPill.focused
                                         || filterPill.opened || sortPill.opened

    // 同时收起筛选与排序面板。
    function closeFilterPanel() {
        filterPill.opened = false
        sortPill.opened = false
    }

    // 按 kind 更新状态或标签筛选。
    function applyFilter(kind, title, value) {
        if (kind === "state") {
            root.stateFilter = (root.stateFilter === value) ? "" : value
            return
        }
        // var 属性必须整体换新对象才会触发绑定更新。
        var sel = ({})
        for (let k in root.tagSelection) {
            if (k !== title && root.tagSelection[k])
                sel[k] = root.tagSelection[k]
        }
        if (value && value !== (root.tagSelection[title] || ""))
            sel[title] = value
        root.tagSelection = sel
    }

    // 统计生效中的筛选维度数。
    function countFacets() {
        var n = root.stateFilter ? 1 : 0
        for (let k in root.tagSelection) {
            if (root.tagSelection[k])
                n++
        }
        return n
    }

    // 清空关键词并收起搜索胶囊；onQueryChanged 会把滚动位置带回顶部。
    function clearSearch() {
        root.searchText = ""
        searchPill.collapse()
    }

    // ---- 顶部搜索栏（悬浮层）----
    // 不占布局（z: 1），滚动时网格从下方穿过；首行留白由 Flow 的 _headerGap 承担。
    Item {
        id: headerBox
        z: 1
        anchors.top: parent.top
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.margins: Theme.pagePadding
        height: searchPill.height          // 含投影留白

        Row {
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
            spacing: Theme.spacingMd

            // 展开时槽位变宽，会把右侧搜索胶囊顶向右。
            TagFilterPill {
                id: filterPill
                objectName: "filterPill"      // 诊断/探针用

                rows: root.filterRows
                selection: root.tagSelection
                stateValue: root.stateFilter
                // 限制面板高度，避免顶到悬浮导航。
                contentMaxHeight: Math.max(120, flick.height - Theme.pagePadding * 2
                                           - Theme.navContentGutter
                                           - Theme.navButtonSize - Theme.lineThin
                                           - Theme.spacingMd)
                onPicked: function (kind, title, value) {
                    root.applyFilter(kind, title, value)
                }
                // 筛选与排序面板互斥，展开时收起另一个。
                onOpenedChanged: if (opened) sortPill.opened = false
            }

            // 放在筛选右侧，保证当前排序值始终可见。
            SortPill {
                id: sortPill
                objectName: "sortPill"        // 诊断/探针用

                current: root.sortMode
                options: root.effectiveSortOptions
                showRefresh: root.bangumiEnabled
                refreshing: root.rankRefreshing
                progressText: root.rankProgressText
                lastRefreshedText: root.rankLastRefreshedText
                // 刷新排名异步执行，面板保持展开以显示进度。
                onRefreshRequested: {
                    if (typeof library === "undefined" || !library)
                        return
                    library.refreshRank()
                }
                onPicked: function (value) {
                    if (typeof library === "undefined" || !library)
                        return
                    // 只收起筛选面板，不能调 closeFilterPanel()（会连本面板一起关）。
                    filterPill.opened = false
                    library.setSortMode(value)
                }
            }

            SearchPill {
                id: searchPill
            }

            // 0 条交给网格空状态解释，这里不重复提示。
            Text {
                anchors.verticalCenter: parent.verticalCenter
                visible: root.filtering && root.matchCount > 0
                text: "找到 " + root.matchCount + " 部"
                color: Theme.textSecondary
                font.pixelSize: Theme.fontMd
            }
        }
    }

    Flickable {
        id: flick
        // 铺满整页；搜索栏悬浮，不从顶边切走一条。
        anchors.fill: parent
        clip: true
        contentWidth: width
        // 显式计入顶部/底部留白与网格高（Flow 的 padding 不会自动计入）。
        contentHeight: Math.max(
            Theme.pagePadding + content._headerGap + content.implicitHeight
                + Theme.navContentGutter, height)
        boundsBehavior: Flickable.StopAtBounds

        ScrollBar.vertical: AppScrollBar {
            id: vbar
            policy: ScrollBar.AsNeeded
        }

        // 点空白处收起搜索胶囊与面板；放在 Flow 之前使其位于卡片下层，不挡卡片点击。
        MouseArea {
            x: 0
            y: 0
            width: flick.contentWidth
            height: flick.contentHeight
            onClicked: {
                searchPill.collapse()
                filterPill.opened = false
                sortPill.opened = false
            }
        }

        Flow {
            id: content
            // Flow 总是左对齐；按满行列数算整行宽度后偏移 x 居中，不能改窄 Flow 宽度（会改变换行点）。
            readonly property int _cardW: Theme.posterWidth
            readonly property int _spacing: Theme.posterSpacing
            readonly property int _avail: flick.width - Theme.pagePadding * 2
                                          - (vbar.visible ? vbar.width : 0)
            // 至少保留 1 列，避免除零或负宽度。
            readonly property int _cols: Math.max(1, Math.floor(
                (_avail + _spacing) / (_cardW + _spacing)))
            readonly property int _rowW: _cols * _cardW + (_cols - 1) * _spacing

            // 首行上方让出悬浮搜索栏高度。
            readonly property int _headerGap: headerBox.height + Theme.spacingMd

            x: Theme.pagePadding + Math.max(0, Math.round((_avail - _rowW) / 2))
            y: Theme.pagePadding + _headerGap
            width: _avail
            spacing: _spacing

            Repeater {
                model: root.subjects

                delegate: PosterCard {
                    id: card
                    required property var modelData
                    required property int index

                    readonly property bool _matched: !root.filtering
                                                     || root.matches(modelData)
                    // 仅视口附近（含预取边距）加载封面：Qt 异步加载后进先出，全量挂 source 会挤占首屏；过滤时全部加载。
                    readonly property bool coverWanted: {
                        if (!_matched)
                            return false
                        if (root.filtering)
                            return true
                        const row = Math.floor(index / content._cols)
                        const top = content.y
                                    + row * (card.height + content.spacing)
                        const margin = Theme.posterWidth
                        return top + card.height >= flick.contentY - margin
                               && top <= flick.contentY + flick.height + margin
                    }
                    // 首次进入视野后保持加载，滚回时不重新解码。
                    property bool coverLoaded: false
                    onCoverWantedChanged: if (coverWanted) coverLoaded = true
                    Component.onCompleted: if (coverWanted) coverLoaded = true

                    // 不匹配卡片用 visible 隐藏而非改 model：重建全部卡片会逐字卡顿。
                    visible: _matched

                    subjectId: modelData.id
                    title: modelData.title
                    coverUrl: (coverWanted || coverLoaded) ? modelData.coverUrl : ""
                    matchState: modelData.matchState
                    bangumiId: modelData.bangumiId || 0
                    posterWidth: Theme.posterWidth

                    meta: root.buildMeta(modelData)

                    onClicked: function (sid) { root.subjectClicked(sid) }
                }
            }
        }

        Column {
            anchors.centerIn: parent
            spacing: Theme.spacingSm
            visible: root.subjects.length === 0

            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: "还没有条目"
                color: Theme.textSecondary
                font.pixelSize: Theme.fontLg
            }
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: "请到「设置」中配置媒体库并扫描"
                color: Theme.textTertiary
                font.pixelSize: Theme.fontMd
            }
        }

        // 筛选无结果与空库文案分开，关键词/筛选两种成因提示也不同。
        Column {
            anchors.centerIn: parent
            spacing: Theme.spacingSm
            visible: root.filtering && root.matchCount === 0
                     && root.subjects.length > 0

            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: root.query.length > 0
                      ? "没有匹配「" + root.query + "」的动漫"
                      : "没有符合筛选条件的动漫"
                color: Theme.textSecondary
                font.pixelSize: Theme.fontLg
            }
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: root.query.length > 0 ? "换个关键词试试"
                                            : "换个标签或状态试试"
                color: Theme.textTertiary
                font.pixelSize: Theme.fontMd
            }
        }
    }

    // 与「返回顶部」上下排列、右边缘对齐；命中区仅本体，悬停只向左扩张。
    FloatingActionButton {
        id: addAnime
        objectName: "addAnimeButton"       // 诊断/探针用
        z: 2
        icon: "plus"
        label: "添加动漫"

        anchors.right: parent.right
        anchors.rightMargin: Theme.pagePadding
                            + (vbar.visible ? vbar.width : 0)
        anchors.bottom: parent.bottom
        anchors.bottomMargin: Theme.navBottomMargin + Theme.navPillHeight
                              + Theme.spacingLg

        onClicked: root.addAnimeRequested()
    }

    // 必须是 flick 的兄弟项，避免随内容滚走；按 contentY 阈值显隐。
    BackToTopButton {
        id: backToTop
        objectName: "backToTopButton"      // 诊断/探针用
        z: 2                               // 高于 headerBox(1)，与导航同层
        visible: flick.contentY > 16
        opacity: visible ? 1 : 0
        Behavior on opacity {
            NumberAnimation { duration: Theme.durFast }
        }

        anchors.right: parent.right
        anchors.rightMargin: Theme.pagePadding
                            + (vbar.visible ? vbar.width : 0)
        // 减去两侧 haloWidth 补偿描边留白，使可见间距为 14px。
        anchors.bottom: addAnime.top
        anchors.bottomMargin: Math.max(0, 14 - addAnime.haloWidth
                                          - backToTop.haloWidth)

        onClicked: scrollTopAnim.restart()
    }

    // 平滑滚回顶部，避免长列表失去位置感。
    NumberAnimation {
        id: scrollTopAnim
        target: flick
        property: "contentY"
        to: 0
        duration: Theme.durSlow * 4
        easing.type: Easing.OutCubic
    }

    // 筛选变化后回到顶部，避免内容变短后滚动位置被夹到末尾。
    onQueryChanged: flick.contentY = 0
    onTagSelectionChanged: flick.contentY = 0
    onStateFilterChanged: flick.contentY = 0

    // 滚动到指定位置（诊断用）；y 为像素，自动夹到可滚动范围。
    function scrollTo(y) {
        flick.contentY = Math.max(0, Math.min(y, flick.contentHeight - flick.height))
    }

    // 当前滚动位置与可滚动上限（诊断用）。
    readonly property real scrollY: flick.contentY
    readonly property real scrollMax: Math.max(0, flick.contentHeight - flick.height)

    // 条目是否匹配全部筛选（关键词 + 标签/状态，各维度为「且」）；q 须已小写，缺省取 _q。
    function matches(item, q) {
        if (!item)
            return false
        if (q === undefined)
            q = root._q
        return root.textMatches(item, q) && root.facetMatches(item)
    }

    // 关键词匹配 title/name/nameCn/seriesName/aliases（含别名便于按俗称搜索）；q 须已小写。
    function textMatches(item, q) {
        return str(item.title).indexOf(q) >= 0
            || str(item.name).indexOf(q) >= 0
            || str(item.nameCn).indexOf(q) >= 0
            || str(item.seriesName).indexOf(q) >= 0
            || str(item.aliases).indexOf(q) >= 0
    }

    // 标签/状态/制作公司筛选是否命中（不含关键词）。
    function facetMatches(item) {
        if (!root.hasFacetFilter)
            return true
        // 状态按 bangumiId > 0 判断，与卡片角标同判据；不能用 matchState 近似。
        if (root.stateFilter === "matched" && !(item.bangumiId > 0))
            return false
        if (root.stateFilter === "unmatched" && item.bangumiId > 0)
            return false
        // 收藏状态栏不在 filterCatalogue 中，单独判断；优先用 collectTypes，回退 item.collectType。
        var wantCollect = root.tagSelection[root.collectRowTitle] || ""
        if (wantCollect) {
            let cur = root.collectTypes[String(item.id)]
            if (cur === undefined)
                cur = item.collectType || 0
            if (String(cur) !== wantCollect)
                return false
        }
        // 制作公司栏比 studio，其余比 tag；「其他」栏不在 rows 中，需单独拼入。
        var cat = root.filterCatalogue
        var rows = cat.rows.slice()
        if (cat.other && cat.other.tags && cat.other.tags.length > 0)
            rows.push(cat.other)
        for (let i = 0; i < rows.length; i++) {
            let want = root.tagSelection[rows[i].title]
            if (!want)
                continue
            let values = rows[i].source === "studio" ? root.itemStudios(item)
                                                     : root.itemTags(item)
            if (values.indexOf(want) < 0)
                return false
        }
        return true
    }

    // 无筛选时直接返回总数，不做逐条比较。
    function countMatches(q) {
        if ((!q || q.length === 0) && !root.hasFacetFilter)
            return root.subjects.length
        var n = 0
        for (let i = 0; i < root.subjects.length; i++) {
            if (matches(root.subjects[i], q))
                n++
        }
        return n
    }

    // ---- 标签数据的取用 ----
    // subject_id（字符串）→ tag 列表，由 Python 一次传入，避免过滤时逐条查库。
    readonly property var tagsMap: typeof library !== "undefined" && library
                                  && library.tagsBySubject ? library.tagsBySubject : ({})

    // tag 同义写法归一，仅作用于海报墙筛选；表外写法原样保留到「其他」。
    readonly property var _tagSynonyms: ({
        "轻小说改": "小说改",
        "轻小说改编": "小说改",
        "轻改": "小说改",
        "小说改编": "小说改",
        "漫改": "漫画改",
        "漫画改编": "漫画改",
        "gal改": "游戏改",
        "galgame改": "游戏改",
        "游戏改编": "游戏改",
        "动画改编": "动画改",
        "影视改编": "影视改",
        "原创动画": "原创"
    })

    // tag 归一为规范写法，大小写不敏感。
    function canonicalTag(name) {
        var s = String(name)
        var hit = root._tagSynonyms[s] || root._tagSynonyms[s.toLowerCase()]
        return hit ? hit : s
    }

    // 单个条目的归一后 tag 列表（tagsMap 键为字符串 subject_id）。
    function tagsOf(id) {
        var m = root.tagsMap
        var v = m ? m[String(id)] : undefined
        if (!v)
            return []
        var out = []
        for (let i = 0; i < v.length; i++) {
            let t = root.canonicalTag(v[i])
            if (out.indexOf(t) < 0)
                out.push(t)
        }
        return out
    }

    // 卡片 tag 列表；系列卡片取各季并集。
    function itemTags(item) {
        if (!item)
            return []
        if (item.isGroup && item.childIds) {
            let out = []
            for (let i = 0; i < item.childIds.length; i++) {
                let sub = root.tagsOf(item.childIds[i])
                for (let j = 0; j < sub.length; j++) {
                    if (out.indexOf(sub[j]) < 0)
                        out.push(sub[j])
                }
            }
            return out
        }
        return root.tagsOf(item.id)
    }

    // 制作公司列表，拆分 Python 侧用 " / " 连接的名称。
    function itemStudios(item) {
        if (!item || !item.studio)
            return []
        var parts = String(item.studio).split("/")
        var out = []
        for (let i = 0; i < parts.length; i++) {
            let s = parts[i].trim()
            if (s)
                out.push(s)
        }
        return out
    }

    // ---- 筛选面板的分类目录 ----
    // 只收录库中出现过的值并隐藏空分类；词表外 tag 进「其他」，制作公司单独成栏。
    readonly property var _tagVocabulary: [
        { "title": "分类", "tags": ["TV", "WEB", "OVA", "剧场版", "动态漫画"] },
        { "title": "来源", "tags": ["原创", "漫画改", "游戏改", "小说改", "动画改", "影视改"] },
        { "title": "类型", "tags": ["科幻", "喜剧", "同人", "百合", "校园", "惊悚", "后宫",
                                  "机战", "悬疑", "恋爱", "奇幻", "推理", "运动", "耽美",
                                  "音乐", "战斗", "冒险", "萌系", "穿越", "玄幻", "乙女",
                                  "恐怖", "历史", "日常", "剧情", "武侠", "短片集",
                                  "美食", "职场"] },
        { "title": "地区", "tags": ["日本", "欧美", "中国", "美国", "韩国", "法国", "英国",
                                  "中国香港", "俄罗斯", "苏联", "捷克", "中国台湾",
                                  "马来西亚"] },
        { "title": "受众", "tags": ["BL", "GL", "子供向", "女性向", "少女向", "少年向",
                                  "青年向", "无cp"] }
    ]

    // 面板行模型：状态栏 + 各分类栏 + 其他栏，顺序即显示顺序。
    readonly property var filterRows: root.buildFilterRows()

    // 分类目录：{rows, other}。
    readonly property var filterCatalogue: root.buildCatalogue()

    // 全库作品名/别名集合（精确匹配、忽略大小写与空格），用于从「其他」栏剔除。
    readonly property var _workNames: {
        var set = ({})
        var add = function (v) {
            var s = root.str(v).replace(/\s+/g, "")
            if (s)
                set[s] = true
        }
        for (let i = 0; i < root.subjects.length; i++) {
            let it = root.subjects[i]
            if (!it)
                continue
            add(it.title)
            add(it.name)
            add(it.nameCn)
            add(it.seriesName)
            let al = root.str(it.aliases).split(" ")
            for (let j = 0; j < al.length; j++)
                add(al[j])
        }
        return set
    }

    // 判断 tag 是否作品名或别名。
    function isWorkNameTag(name) {
        if (!name)
            return false
        var key = root.str(name).replace(/\s+/g, "")
        return key !== "" && root._workNames[key] === true
    }

    // 构建面板行：状态栏 → 各分类（收藏状态插在「类型」后）→ 其他栏。
    function buildFilterRows() {
        var rows = [{
            "title": "状态",
            "kind": "state",
            "chips": [{ "label": "全部", "value": "" },
                      { "label": "已匹配", "value": "matched" },
                      { "label": "未匹配", "value": "unmatched" }]
        }]
        var cat = root.filterCatalogue
        var collectRow = root.makeCollectRow()
        var placed = false
        for (let i = 0; i < cat.rows.length; i++) {
            rows.push(root.makeTagRow(cat.rows[i]))
            if (cat.rows[i].title === root._collectRowAfter) {
                rows.push(collectRow)
                placed = true
            }
        }
        // 没有「类型」栏时放在最后一个分类栏之后。
        if (!placed)
            rows.push(collectRow)
        if (cat.other.tags.length > 0)
            rows.push(root.makeTagRow(cat.other))
        return rows
    }

    // 收藏状态栏标题，同时用作 tagSelection 的键；不叫「状态」以区分匹配状态栏。
    readonly property string collectRowTitle: "收藏状态"
    readonly property string _collectRowAfter: "类型"

    // 构建收藏状态栏；chip 值统一用字符串，因为 applyFilter 用 if (value) 判选中，0 会被当成未选。
    function makeCollectRow() {
        var chips = [{ "label": "全部", "value": "" }]
        var opts = root.collectOptions
        for (let i = 0; i < opts.length; i++) {
            chips.push({ "label": String(opts[i].text),
                         "value": String(opts[i].value) })
        }
        chips.push({ "label": "未标记", "value": "0" })
        return { "title": root.collectRowTitle, "kind": "collect", "chips": chips }
    }

    // 收藏状态选项，由后端提供。
    readonly property var collectOptions: typeof library !== "undefined"
                                          && library && library.collectOptions
                                          ? library.collectOptions : []

    // 条目主键 → 收藏状态；单独随 collectTypeChanged 更新，无需重建整墙。
    readonly property var collectTypes: typeof library !== "undefined"
                                        && library && library.collectTypes
                                        ? library.collectTypes : ({})

    // 构建单个筛选栏；首项「全部」，cat.source 决定按 tag 还是 studio 取数。
    function makeTagRow(cat) {
        var chips = [{ "label": "全部", "value": "" }]
        for (let i = 0; i < cat.tags.length; i++)
            chips.push({ "label": cat.tags[i], "value": cat.tags[i] })
        return { "title": cat.title, "kind": cat.source || "tag", "chips": chips }
    }

    // 统计 tag 覆盖数生成分类目录：词表命中成栏，其余进「其他」，制作公司单独成栏。
    function buildCatalogue() {
        // 统计每个 tag 覆盖的卡片数，用作存在判据与「其他」排序。
        var counts = ({})
        for (let i = 0; i < root.subjects.length; i++) {
            let tags = root.itemTags(root.subjects[i])
            for (let j = 0; j < tags.length; j++) {
                let t = tags[j]
                if (root.isTimeTag(t))
                    continue
                counts[t] = (counts[t] || 0) + 1
            }
        }

        var rows = []
        var used = ({})
        for (let v = 0; v < root._tagVocabulary.length; v++) {
            let vocab = root._tagVocabulary[v]
            let hits = []
            for (let k = 0; k < vocab.tags.length; k++) {
                let name = vocab.tags[k]
                if (counts[name] !== undefined) {
                    hits.push(name)
                    used[name] = true
                }
            }
            if (hits.length > 0)
                rows.push({ "title": vocab.title, "tags": hits })
        }

        var rest = []
        for (let name2 in counts) {
            if (used[name2])
                continue
            // 作品名/别名不进「其他」栏，按名找番请用搜索框。
            if (root.isWorkNameTag(name2))
                continue
            rest.push(name2)
        }
        // 热度降序，同热度按字典序保证顺序稳定。
        rest.sort(function (a, b) {
            return counts[b] - counts[a] || (a < b ? -1 : (a > b ? 1 : 0))
        })

        // source="studio" 标记数据源；一部都没有时不出这一栏。
        var studioCounts = ({})
        for (let s = 0; s < root.subjects.length; s++) {
            let studios = root.itemStudios(root.subjects[s])
            for (let m = 0; m < studios.length; m++)
                studioCounts[studios[m]] = (studioCounts[studios[m]] || 0) + 1
        }
        var studioNames = []
        for (let studio in studioCounts)
            studioNames.push(studio)
        studioNames.sort(function (a, b) {
            return studioCounts[b] - studioCounts[a] || (a < b ? -1 : (a > b ? 1 : 0))
        })
        if (studioNames.length > 0) {
            rows.push({ "title": "制作公司", "tags": studioNames,
                        "source": "studio" })
        }

        return { "rows": rows, "other": { "title": "其他", "tags": rest } }
    }

    // 时间类 tag（如 2025、2025年4月）几乎逐条唯一，不进筛选面板。
    function isTimeTag(name) {
        return /^\d{4}(年\d{1,2}月?)?$/.test(name)
    }

    // 字段转小写字符串，空值返回空串。
    function str(v) {
        return v ? String(v).toLowerCase() : ""
    }

    // 卡片副标题：分组显示部数与已看集数，单条显示总集数。
    function buildMeta(item) {
        var parts = []
        if (item.isGroup) {
            parts.push(item.childCount + " 部")
            if (item.totalEps > 0)
                parts.push("已看 " + item.watchedEps + "/" + item.totalEps)
            return parts.join(" · ")
        }
        if (item.totalEps > 0)
            parts.push("共 " + item.totalEps + " 集")
        return parts.join(" · ")
    }

    // 数据变化时不归零 contentY：重扫只改集数不改顺序，归零会让返回时跳回顶部。
    Connections {
        target: typeof library !== "undefined" && library ? library : null
        function onSubjectsChanged() {
            // 有意留空，避免被误补成归零 contentY。
        }
    }
}
