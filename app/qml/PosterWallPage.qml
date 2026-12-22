pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls

// library / settingsBridge 是 Python 注入的上下文属性，静态检查看不到它们。
// qmllint disable unqualified

// 海报墙：顶部搜索栏 + Flow 流式网格。
// 搜索栏与底部导航为悬浮层（z: 1），网格铺满整页；过滤在 QML 侧本地完成，不新增桥接接口。
Item {
    id: root

    signal subjectClicked(int subjectId)

    // 表示用户请求添加动漫；弹窗创建与后端调用统一由 Main.qml 处理。
    signal addAnimeRequested()

    // library 是运行时注入的上下文属性，单独加载本文件时不存在，用 typeof 兜底避免 ReferenceError。
    property var subjects: typeof library !== "undefined" && library
                           ? library.subjects : []

    // 搜索关键词，与顶部搜索胶囊的输入内容同一条数据。
    property alias searchText: searchPill.text
    // 去掉首尾空白后的关键词，参与匹配与提示文案。
    readonly property string query: root.searchText.trim()
    // 小写化后的关键词，免去每次匹配重复转换。
    readonly property string _q: root.query.toLowerCase()

    // ---- 标签 / 状态筛选（面板见 TagFilterPill.qml）----
    // 每类选中的 tag，形如 {"分类": "TV"}；缺省表示该类看"全部"。
    property var tagSelection: ({})
    // 状态筛选：""（全部）/ "matched"（已匹配）/ "unmatched"（未匹配）。
    property string stateFilter: ""
    // 生效中的筛选维度数（标签栏 + 状态栏）。
    readonly property int activeFacetCount: root.countFacets()
    // 是否有标签/状态维度的筛选（不含关键词）。
    readonly property bool hasFacetFilter: root.activeFacetCount > 0
    // 筛选面板是否展开，供外部"返回"入口判断。
    readonly property bool filterOpen: filterPill.opened

    // ---- 排序（面板见 SortPill.qml）----
    // 当前排序方式（"name" / "score" / "date"）；状态由后端持有（需 DB 列与拼音键），
    // QML 只负责显示与转发。
    readonly property string sortMode: typeof library !== "undefined" && library
                                      ? library.sortMode : "name"
    // 排序选项，由后端提供，避免枚举值与文案两处维护。
    readonly property var sortOptions: typeof library !== "undefined" && library
                                      ? library.sortOptions : []
    // 排名刷新状态，供排序面板底部进度行显示。
    readonly property bool rankRefreshing:
        typeof library !== "undefined" && library ? library.rankRefreshing : false
    readonly property string rankProgressText:
        typeof library !== "undefined" && library ? library.rankProgressText : ""
    readonly property string rankLastRefreshedText:
        typeof library !== "undefined" && library
        ? library.rankLastRefreshedText : ""
    // 排序面板是否展开；与筛选面板互斥。
    readonly property bool sortOpen: sortPill.opened

    // Bangumi 总开关；关闭时隐藏「排名」排序与「刷新排名」。
    property bool bangumiEnabled: true

    // 实际展示的排序选项，Bangumi 关闭时去掉「排名」。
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

    // 从配置读取 Bangumi 总开关；关闭且当前按排名排序时会调用 library.setSortMode 退回按名称。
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

    // 过滤是否生效：关键词/标签/制作公司/状态任一维度有筛选条件即为真；
    // 匹配时各维度之间是"且"（见 matches）。
    readonly property bool filtering: root._q.length > 0 || root.hasFacetFilter
    // 命中条数，用于"找到 N 部"提示；过滤关闭时等于总数。
    readonly property int matchCount: root.countMatches(root._q)

    // 搜索是否"进行中"：有关键词、搜索框有焦点，或筛选/排序面板展开；
    // 供外部"返回"入口判断是退出搜索/筛选还是放行。
    readonly property bool searchActive: root.filtering || searchPill.focused
                                         || filterPill.opened || sortPill.opened

    // 收起筛选与排序面板（外部"返回"入口用，见 Main.qml）。
    // 两个浮层一并收起，只关一个会显得按键没反应。
    function closeFilterPanel() {
        filterPill.opened = false
        sortPill.opened = false
    }

    // 面板某项被点中：kind 决定写入哪份筛选状态（见 TagFilterPill.rows）。
    function applyFilter(kind, title, value) {
        if (kind === "state") {
            // 再点一次已选中的等于取消（等价于点"全部"）。
            root.stateFilter = (root.stateFilter === value) ? "" : value
            return
        }
        // 必须整体换新对象：QML 的 var 属性就地修改不触发变更通知，
        // 而 matchCount 与 Repeater 的 visible 都绑定在它上面。
        var sel = ({})
        for (let k in root.tagSelection) {
            if (k !== title && root.tagSelection[k])
                sel[k] = root.tagSelection[k]
        }
        if (value && value !== (root.tagSelection[title] || ""))
            sel[title] = value
        root.tagSelection = sel
    }

    // 统计生效中的筛选维度数（标签栏 + 状态栏）。
    function countFacets() {
        var n = root.stateFilter ? 1 : 0
        for (let k in root.tagSelection) {
            if (root.tagSelection[k])
                n++
        }
        return n
    }

    // 清空关键词并收起搜索胶囊；清空会触发 onQueryChanged，顺带把滚动位置带回顶部。
    function clearSearch() {
        root.searchText = ""
        searchPill.collapse()
    }

    // ---- 顶部搜索栏（悬浮层）----
    // 不占布局（z: 1），网格铺满整页、滚动时从胶囊下方穿过；
    // 首行留白由 Flow 的 _headerGap 承担。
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

            // 标签/状态筛选：展开时槽位变宽，会把右侧搜索胶囊顶向右（实现见 TagFilterPill.qml）。
            TagFilterPill {
                id: filterPill
                objectName: "filterPill"      // 诊断/探针用

                rows: root.filterRows
                selection: root.tagSelection
                stateValue: root.stateFilter
                // 限制面板高度避免顶到悬浮导航：页面高减去上下留白、导航让位与顶部条等。
                contentMaxHeight: Math.max(120, flick.height - Theme.pagePadding * 2
                                           - Theme.navContentGutter
                                           - Theme.navButtonSize - Theme.lineThin
                                           - Theme.spacingMd)
                onPicked: function (kind, title, value) {
                    root.applyFilter(kind, title, value)
                }
                // 两个面板互斥：筛选展开时自动收起排序（反向由 SortPill.onPicked 处理）。
                onOpenedChanged: if (opened) sortPill.opened = false
            }

            // 排序与筛选同一套视觉；放在筛选右侧而非塞进面板，因为当前排序值需一直可见。
            SortPill {
                id: sortPill
                objectName: "sortPill"        // 诊断/探针用

                current: root.sortMode
                options: root.effectiveSortOptions
                showRefresh: root.bangumiEnabled
                refreshing: root.rankRefreshing
                progressText: root.rankProgressText
                lastRefreshedText: root.rankLastRefreshedText
                // 刷新排名由后端异步执行，结果经状态栏与列表刷新体现；面板保持展开以显示进度。
                onRefreshRequested: {
                    if (typeof library === "undefined" || !library)
                        return
                    library.refreshRank()
                }
                onPicked: function (value) {
                    if (typeof library === "undefined" || !library)
                        return
                    // 不能调 closeFilterPanel()，它会把本面板也收起；这里只需关掉筛选面板。
                    filterPill.opened = false
                    library.setSortMode(value)
                }
            }

            SearchPill {
                id: searchPill
                // 同行右侧还挂着"找到 N 部"，胶囊自身宽度固定，展开在槽内进行。
            }

            // 命中数量仅在筛出结果时出现；0 条交给网格空状态解释，避免重复报"找到 0 部"。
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
        // 铺满整页：搜索栏是悬浮层（见 headerBox），不从顶边切走一条。
        anchors.fill: parent
        clip: true
        contentWidth: width
        // 内容高度 = 顶部留白 + 网格高 + 底部留白；显式设置后 Flow 的 padding 不会自动计入。
        contentHeight: Math.max(
            Theme.pagePadding + content._headerGap + content.implicitHeight
                + Theme.navContentGutter, height)
        boundsBehavior: Flickable.StopAtBounds

        ScrollBar.vertical: AppScrollBar {
            id: vbar
            policy: ScrollBar.AsNeeded
        }

        // 点空白处收起搜索胶囊与面板（有搜索内容时胶囊不收，见 SearchPill.collapse）；
        // 声明在 Flow 之前使其位于卡片下层，点卡片仍走卡片自身点击。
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
            // Flow 无对齐属性、总是左对齐，故按满行列数算出整行宽度并做 x 偏移居中；
            // 不能改窄 Flow 的 width 来居中，否则换行点会变。
            readonly property int _cardW: Theme.posterWidth
            readonly property int _spacing: Theme.posterSpacing
            readonly property int _avail: flick.width - Theme.pagePadding * 2
                                          - (vbar.visible ? vbar.width : 0)
            // 这一行最多能放几列（至少 1 列，避免除零或负宽度）。
            readonly property int _cols: Math.max(1, Math.floor(
                (_avail + _spacing) / (_cardW + _spacing)))
            readonly property int _rowW: _cols * _cardW + (_cols - 1) * _spacing

            // 首行上方让出悬浮搜索栏的高度，使静止时首行不被胶囊压住。
            readonly property int _headerGap: headerBox.height + Theme.spacingMd

            x: Theme.pagePadding + Math.max(0, Math.round((_avail - _rowW) / 2))
            y: Theme.pagePadding + _headerGap
            width: _avail
            spacing: _spacing

            Repeater {
                // model 始终是全量列表，过滤靠 delegate 的 visible 实现。
                model: root.subjects

                delegate: PosterCard {
                    required property var modelData

                    // 不匹配的卡片用 visible 隐藏而非从 model 剔除：
                    // 改 model 会销毁重建全部卡片（重新解码封面），每敲一个字就卡一次。
                    visible: !root.filtering || root.matches(modelData)

                    subjectId: modelData.id
                    title: modelData.title
                    coverUrl: modelData.coverUrl
                    matchState: modelData.matchState
                    bangumiId: modelData.bangumiId || 0
                    posterWidth: Theme.posterWidth

                    meta: root.buildMeta(modelData)

                    onClicked: function (sid) { root.subjectClicked(sid) }
                }
            }
        }

        // 空状态：整体居中，避免文字贴左上角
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

        // 筛选无结果（库有数据但没匹配上）与"还没有条目"是两回事，文案分开；
        // 关键词与标签/状态两种成因的提示也不同，避免指错方向。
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

    // 「添加动漫」悬浮按钮：与「返回顶部」上下排列、右边缘对齐；
    // 两者命中区只覆盖本体矩形（不含描边），悬停时只向左扩张，互不干扰。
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

    // 「返回顶部」悬浮按钮：必须是 flick 的兄弟项，放进 content 会被一起滚走；
    // 显隐用 contentY > 阈值判断，避免内容只比视口高一点时没滚动就出现。
    BackToTopButton {
        id: backToTop
        objectName: "backToTopButton"      // 诊断/探针用
        z: 2                               // 高于 headerBox(1)，与导航同层
        visible: flick.contentY > 16
        opacity: visible ? 1 : 0
        // 淡入淡出统一用较快的 durFast，更跟手。
        Behavior on opacity {
            NumberAnimation { duration: Theme.durFast }
        }

        anchors.right: parent.right
        anchors.rightMargin: Theme.pagePadding
                            + (vbar.visible ? vbar.width : 0)
        // 垂直锚在「添加动漫」上方；组件根项每侧多出 haloWidth 给描边留白，
        // 故 bottomMargin 减去两侧 haloWidth，保证可见间距为 14px。
        anchors.bottom: addAnime.top
        anchors.bottomMargin: Math.max(0, 14 - addAnime.haloWidth
                                          - backToTop.haloWidth)

        // 点击只启动滚动动画，滚动行为归本页处理（见 scrollTopAnim）。
        onClicked: scrollTopAnim.restart()
    }

    // 平滑滚回顶部；不用瞬时置零，避免长列表里失去位置感。
    NumberAnimation {
        id: scrollTopAnim
        target: flick
        property: "contentY"
        to: 0
        duration: Theme.durSlow * 4
        easing.type: Easing.OutCubic
    }

    // 筛选项变化时回到顶部：过滤后内容变短，原滚动位置会被夹到末尾，看到的是最后几部。
    onQueryChanged: flick.contentY = 0
    onTagSelectionChanged: flick.contentY = 0
    onStateFilterChanged: flick.contentY = 0

    // 滚动到指定位置（截图/诊断用）；y 为像素，会被夹到可滚动范围内。
    function scrollTo(y) {
        flick.contentY = Math.max(0, Math.min(y, flick.contentHeight - flick.height))
    }

    // 当前滚动位置与可滚动上限（截图、自动化核对用）。
    readonly property real scrollY: flick.contentY
    readonly property real scrollMax: Math.max(0, flick.contentHeight - flick.height)

    // 条目是否匹配当前筛选（关键词 + 标签 + 状态，各维度为"且"）；
    // q 须已小写化，缺省取 root._q。
    function matches(item, q) {
        if (!item)
            return false
        if (q === undefined)
            q = root._q
        return root.textMatches(item, q) && root.facetMatches(item)
    }

    // 关键词是否命中（q 须已小写化）；查 title/name/nameCn/seriesName/aliases 五个字段，
    // 纳入别名是因为用户常只记得俗称而非正式全名。
    function textMatches(item, q) {
        return str(item.title).indexOf(q) >= 0
            || str(item.name).indexOf(q) >= 0
            || str(item.nameCn).indexOf(q) >= 0
            || str(item.seriesName).indexOf(q) >= 0
            || str(item.aliases).indexOf(q) >= 0
    }

    // 标签/状态/制作公司筛选是否命中（不含关键词）；多个筛选栏之间是"且"。
    function facetMatches(item) {
        if (!root.hasFacetFilter)
            return true
        // 状态按是否连上 Bangumi（bangumiId > 0）判断，与卡片角标同一判据；
        // 不能用 matchState 近似，否则纯本地条目（manual）会被误算成已匹配。
        if (root.stateFilter === "matched" && !(item.bangumiId > 0))
            return false
        if (root.stateFilter === "unmatched" && item.bangumiId > 0)
            return false
        // 收藏状态栏单独判断：它不来自 tag 统计，不在 filterCatalogue 里；
        // 值取自 root.collectTypes（"1"~"5" 为状态、"0" 为未标记），不用可能过期的 item.collectType。
        var wantCollect = root.tagSelection[root.collectRowTitle] || ""
        if (wantCollect) {
            let cur = root.collectTypes[String(item.id)]
            if (cur === undefined)
                cur = item.collectType || 0
            if (String(cur) !== wantCollect)
                return false
        }
        // 按键遍历目录：制作公司栏比 studio 字段，其余栏比 tag；
        // 「其他」栏不在 cat.rows 里，须单独拼入，否则点它里面的标签完全不过滤。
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

    // 命中条数；无任何筛选时直接返回总数，不做逐条比较。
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
    // 条目 id → tag 名列表，由 Python 侧一次查全量传入（LibraryBridge.tagsBySubject，
    // 键为字符串形式的 subject_id）；逐条查库会让每次过滤跑 N 条 SQL。
    readonly property var tagsMap: typeof library !== "undefined" && library
                                  && library.tagsBySubject ? library.tagsBySubject : ({})

    // tag 同义写法 → 规范写法，仅作用于海报墙筛选（存储与详情页展示不变）；
    // 表外写法原样保留，照旧进"其他"栏。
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

    // tag → 规范写法，大小写不敏感。
    function canonicalTag(name) {
        var s = String(name)
        var hit = root._tagSynonyms[s] || root._tagSynonyms[s.toLowerCase()]
        return hit ? hit : s
    }

    // 单个条目的 tag（tagsMap 的键是字符串形式的 subject_id）；同义写法在此归一，
    // 目录计数与筛选匹配都用归一后的名字。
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

    // 一张卡片的 tag 列表；系列卡片取各季并集，任一季度带该 tag 即可筛出。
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

    // 条目/系列的制作公司列表，取自 studio 字段（Bangumi infobox 的「动画制作」）；
    // 合作署名在 Python 侧已用 " / " 连接，这里拆开以便按任一家筛到。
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
    // 分类词表照参考图（分类/来源/类型/地区/受众），只收录库里实际出现过的值，空分类整行不显示；
    // 词表外 tag 进末尾单独一栏"其他"（按出现次数降序），制作公司单独成栏并排在最后。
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

    // 面板行模型（TagFilterPill.rows）：状态栏 + 各分类栏 + 其他栏；
    // 顺序即显示顺序，"其他"栏最长故放最后。
    readonly property var filterRows: root.buildFilterRows()

    // 分类目录：{rows: [{title, tags}], other: {title, tags}}。
    readonly property var filterCatalogue: root.buildCatalogue()

    // 全库作品名集合，用于把"其他"栏里的作品名/别名 tag（如「无职转生」「CLANNAD」）剔除；
    // 只做完全匹配（忽略大小写与空格），不做包含匹配，避免误杀「轻音」这类题材俗称。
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
            // aliases 是空格拼接的一串，逐个拆开
            let al = root.str(it.aliases).split(" ")
            for (let j = 0; j < al.length; j++)
                add(al[j])
        }
        return set
    }

    // 判断 tag 是否是作品名或别名（从"其他"栏剔除）。
    function isWorkNameTag(name) {
        if (!name)
            return false
        var key = root.str(name).replace(/\s+/g, "")
        return key !== "" && root._workNames[key] === true
    }

    // 构建面板行：状态栏 → 各分类栏（收藏状态插在「类型」之后）→ 其他栏。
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
            // 收藏状态栏紧跟「类型」之后。
            if (cat.rows[i].title === root._collectRowAfter) {
                rows.push(collectRow)
                placed = true
            }
        }
        // 兜底：库里没有「类型」栏时，放在最后一个分类栏之后。
        if (!placed)
            rows.push(collectRow)
        if (cat.other.tags.length > 0)
            rows.push(root.makeTagRow(cat.other))
        return rows
    }

    // 收藏状态栏标题，同时是 tagSelection 的键与 facetMatches 的依据；
    // 不叫「状态」是为了与第一行的匹配状态栏区分。
    readonly property string collectRowTitle: "收藏状态"
    // 收藏状态栏插在哪个分类栏之后（见 buildFilterRows）。
    readonly property string _collectRowAfter: "类型"

    // 构建收藏状态栏（全部 + 各状态 + 未标记）；chip 值一律用字符串，
    // 因为 applyFilter 用 if (value) 判断选中，数字 0 会被当成未选而永远点不中。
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

    // 收藏状态可选项（想看/看过/…），由后端提供（见 LibraryBridge.collectOptions）。
    readonly property var collectOptions: typeof library !== "undefined"
                                          && library && library.collectOptions
                                          ? library.collectOptions : []

    // 条目主键 → 收藏状态，供收藏状态栏筛选；单独一份随 collectTypeChanged 更新，
    // 不用等整墙重取（那会重建全部卡片）。
    readonly property var collectTypes: typeof library !== "undefined"
                                        && library && library.collectTypes
                                        ? library.collectTypes : ({})

    // 一个筛选栏 → 面板行（首项固定是"全部"= 清空本栏）；
    // cat.source 决定面板与匹配按哪个字段取数（"tag" / "studio"）。
    function makeTagRow(cat) {
        var chips = [{ "label": "全部", "value": "" }]
        for (let i = 0; i < cat.tags.length; i++)
            chips.push({ "label": cat.tags[i], "value": cat.tags[i] })
        return { "title": cat.title, "kind": cat.source || "tag", "chips": chips }
    }

    // 统计 tag 覆盖数并生成分类目录：词表命中的按词表成栏，其余进"其他"，制作公司单独成栏。
    function buildCatalogue() {
        // 先统计每个 tag 覆盖的卡片数：既是"本库有没有"的判据，也是"其他"栏排序依据。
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
            // 作品名/别名不进"其他"栏，只在此剔除，不影响 tag 数据本身（详情页仍显示）；
            // 按作品名找番请用搜索框（走 textMatches）。
            if (root.isWorkNameTag(name2))
                continue
            rest.push(name2)
        }
        // 热度降序；同热度按字典序兜底，保证每次重建面板时 chip 顺序稳定。
        rest.sort(function (a, b) {
            return counts[b] - counts[a] || (a < b ? -1 : (a > b ? 1 : 0))
        })

        // 制作公司栏用 source 标记数据源（studio 字段而非 tag）；一部都没有时不出这一栏。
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

    // 判断是否为时间类 tag（"2025"、"2025年4月"），这类 tag 不进筛选面板：
    // 几乎逐条唯一，放进去既占地方又筛不出什么。
    function isTimeTag(name) {
        return /^\d{4}(年\d{1,2}月?)?$/.test(name)
    }

    // 取字段的小写字符串；字段可能缺失或为 null，直接 .toLowerCase() 会抛。
    function str(v) {
        return v ? String(v).toLowerCase() : ""
    }

    // 卡片副标题文案：分组显示部数与已看集数，单条显示总集数。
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

    // 数据变化时有意不做任何事：不能把 contentY 归零，单条目重扫（会触发 subjectsChanged）
    // 只改集数不改顺序，归零会让用户从详情页返回时看到海报墙跳回顶部。
    Connections {
        target: typeof library !== "undefined" && library ? library : null
        function onSubjectsChanged() {
            // 有意留空：保留空实现以免被误以为遗漏而补回归零。
        }
    }
}
