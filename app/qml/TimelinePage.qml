pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls

// library / inprogress / settingsBridge 是 Python 注入的上下文属性，静态检查看不到它们。
// qmllint disable unqualified

// 动态页：按时间倒序的观看记录（逐集一行，同一集两边都有则合并成一行）；来源分 local 与 merged，
// 页面内切换；只渲染首屏 N 条（epLimit），其余靠加载更多，但数据本身全量同步。
Item {
    id: root

    // 内容来源：local | merged，页面内切换、不持久化。
    property string source: "local"

    // Bangumi 总开关；关闭时只展示本地记录、隐藏「上传」与来源切换，并把 source 强制回 local。
    property bool bangumiEnabled: true

    // 从配置读取 Bangumi 总开关；关闭时会把 source 强制回 local。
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
        if (!enabled && source !== "local")
            source = "local"
    }

    Component.onCompleted: refreshBangumiEnabled()

    // 本地观看记录（原始、按集），由本软件播放并自动标记。
    property var localEntries: typeof library !== "undefined" && library
                               ? library.timeline(500) : []
    // Bangumi 集级观看记录（逐集、带标记时间），是 merged 模式的首选数据源；
    // 由 InProgressBridge 第二阶段并发拉取写入，条数上限 N 可在设置页调整（N=0 时为空）。
    property var bangumiEpisodes: typeof library !== "undefined" && library
                                  ? library.watchedEpisodes : []
    // Bangumi 动漫级收藏，仅用于判断是否已拉取，不直接渲染；
    // 不能用它做"集级为空时退回动漫级展示"的兜底，否则会与 N 条上限的设置语义冲突。
    property var bangumiItems: typeof library !== "undefined" && library
                               ? library.inProgress : []

    signal subjectClicked(int subjectId)

    // 请求打开「上传」小窗，由 Main.qml 接到 UploadDialog 上。
    signal uploadRequested()

    // 页面内提示，由 Main.qml 转成状态栏消息。
    signal statusMessage(string text)

    // 当前鼠标悬停行的 rowKey；放在页面级而非 delegate 内，因为 model 变化会销毁重建
    // delegate、丢失 containsMouse，且不移动鼠标就不会恢复高亮。
    property string hoveredKey: ""

    // 行的稳定标识（跨 delegate 重建不变）；episodeId 在两种来源中属不同 ID 空间，故加来源前缀。
    function rowKey(item) {
        return (item.isBangumi ? "b" : "l") + item.episodeId + "-" + item.subjectId
    }

    // 已额外加载的页数（0 = 只显示首屏 epLimit() 条）；记页数而非已显示条数，
    // 显示条数由 epLimit() + extraPages * pageStep 现算，设置一改即生效。
    property int extraPages: 0

    // 每页追加多少条；至少 50，避免首屏条数设得很小时一次只加几条。
    readonly property int pageStep: Math.max(50, epLimit())

    // 应用条数上限之前的完整列表；必须是绑定，不能被外部赋值 ——
    // 给有绑定的属性赋值会永久断开绑定，外部只能改 localEntries 等数据源（见 reload）。
    property var allEntries: buildEntries()

    // 实际渲染的列表 = 首屏 N 条 + 已加载页；拆成 allEntries + applyLimit 两步，
    // 才能算出未显示条数（hiddenByLimit）。
    property var entries: applyLimit(allEntries)

    // 未显示的条数；>0 时列表底部出现「加载更多」。
    readonly property int hiddenByLimit: allEntries.length - entries.length
    readonly property bool hasMore: hiddenByLimit > 0
    readonly property int totalCount: allEntries.length

    // 拍平成分组列表（组标题 + 数据行混排），给 ListView 当 model。
    property var flatItems: flattenGroups(entries)

    // 是否正在拉取 Bangumi 观看记录（merged 模式刷新时）。
    readonly property bool busy: typeof inprogress !== "undefined" && inprogress
                                 ? inprogress.running : false

    // 重新拉取本地观看记录并复位首屏，不直接修改 entries（会断绑定）。
    function reload() {
        refreshBangumiEnabled()
        extraPages = 0
        if (typeof library !== "undefined" && library)
            localEntries = library.timeline(500)
        if (typeof library !== "undefined" && library)
            library.reloadWatchedEpisodes()
    }

    // 切换内容来源并复位首屏；切到 merged 且两个 Bangumi 数据源都为空时自动拉一次。
    function setSource(v) {
        if (v !== "local" && v !== "merged")
            return
        if (!bangumiEnabled)
            v = "local"
        var changed = (source !== v)
        source = v
        extraPages = 0
        if (v === "merged" && changed
                && bangumiItems.length === 0 && bangumiEpisodes.length === 0)
            pullBangumi()
    }

    // 数据源变化（watchedEpsChanged）时收回首屏：epLimit 走 Slot 调用、不构成绑定依赖，
    // 改小显示条数正是靠这条链路触发重算与复位。
    Connections {
        target: typeof library !== "undefined" && library ? library : null

        function onWatchedEpsChanged() {
            root.extraPages = 0
        }
    }

    // 触发一次 Bangumi 拉取（收藏列表 → 最近 N 部集级记录）；完成后由
    // InProgressBridge 回调 reloadInProgress / reloadWatchedEpisodes 刷新绑定。
    function pullBangumi() {
        if (!bangumiEnabled)
            return
        if (typeof inprogress !== "undefined" && inprogress && !inprogress.running)
            inprogress.refresh()
    }

    // 点「刷新」：重读本地记录；merged 模式下额外拉一次 Bangumi 观看记录。
    function requestRefresh() {
        reload()
        if (source === "merged" && bangumiEnabled)
            pullBangumi()
    }

    // 构造渲染列表：本地记录逐集一行，merged 模式并入 Bangumi 集级记录，
    // 同一 (条目, 集号) 两边都有则合并成一行，最后按时间倒序。
    function buildEntries() {
        var out = []
        var seen = {}

        // ---- 1. 本地播放记录（逐集一行，两种视图一致）----
        // 不要聚合成"已看 N 集"：会与 merged 视图粒度不一致，也无法按 (条目, 集号) 与 Bangumi 记录合并。
        for (let i = 0; i < localEntries.length; i++) {
            let e = localEntries[i]
            out.push({
                // episodeId 供 rowKey() 做稳定标识（悬停高亮依赖它）。
                "episodeId": e.episodeId,
                "subjectId": e.subjectId,
                "subjectName": e.subjectName,
                "epIndex": e.epIndex,
                "epTitle": e.epTitle,
                "watchedAt": e.watchedAt,
                "isLocal": true,
                "isBangumi": false,
                "isInProgress": false
            })
        }
        // (条目, 集号) 索引，供第 2 步与 Bangumi 逐集记录合并。
        var localIndex = {}
        for (let li = 0; li < out.length; li++)
            localIndex[out[li].subjectId + "#" + out[li].epIndex] = li

        // ---- 2. Bangumi 集级记录（merged 模式）----
        // 集级为空时不退回动漫级展示：动漫级条目没有时间、只能堆末尾，且与 N 条上限语义冲突。
        if (source === "merged" && bangumiEnabled) {
            for (let j = 0; j < bangumiEpisodes.length; j++) {
                let be = bangumiEpisodes[j]
                let mkey = be.subjectId + "#" + be.epIndex
                let at = localIndex[mkey]
                if (at !== undefined) {
                    // 同一集两边都有则合并成一行：打上 isBangumi 让「本地」+「bgm」两个 tag 同时显示；
                    // 时间取 Bangumi 的以与网页一致，集标题优先用 Bangumi 的（信息更全）。
                    let row = out[at]
                    row.isBangumi = true
                    row.epTitle = be.epTitle || row.epTitle
                    row.watchedAt = be.watchedAt || row.watchedAt
                    row.inLibrary = be.inLibrary || row.inLibrary
                    continue
                }
                out.push({
                    "episodeId": be.episodeId,
                    "subjectId": be.subjectId,
                    "subjectName": be.subjectName,
                    "epIndex": be.epIndex,
                    "epTitle": be.epTitle,
                    "watchedAt": be.watchedAt,
                    "watchedEpCount": 1,
                    "isLocal": false,
                    "isBangumi": true,
                    "isInProgress": false,
                    "inLibrary": be.inLibrary
                })
            }
        }

        // ---- 3. 按时间倒序，无时间的排最后 ----
        out.sort(function (a, b) {
            var ta = a.watchedAt || ""
            var tb = b.watchedAt || ""
            if (ta && !tb) return -1
            if (!ta && tb) return 1
            if (!ta && !tb) return 0
            return ta < tb ? 1 : (ta > tb ? -1 : 0)   // ISO 串可直接按字典序比较
        })
        return out
    }

    // ============ 页头（固定，不随列表滚动）============
    // 留在 ListView 之外，列表再长也能随时点刷新/切来源。
    Column {
        id: headerBox
        anchors.top: parent.top
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.margins: Theme.pagePadding
        spacing: Theme.spacingMd

        // ---- 标题行：标题 + 状态 + 来源切换 + 刷新 ----
        Row {
            width: parent.width
            spacing: Theme.spacingMd

            Column {
                width: parent.width
                       - (uploadBtn.visible ? uploadBtn.width + Theme.spacingMd : 0)
                       - (sourceSeg.visible ? sourceSeg.width + Theme.spacingMd : 0)
                       - refreshBtn.width - Theme.spacingMd
                spacing: 2

                Text {
                    text: "动态"
                    color: Theme.textPrimary
                    font.pixelSize: Theme.fontXl
                    font.weight: Font.DemiBold
                }

                Text {
                    width: parent.width
                    text: root.headerText()
                    color: Theme.textTertiary
                    font.pixelSize: Theme.fontSm
                    elide: Text.ElideRight
                }
            }

            // 「上传」把本地看过、Bangumi 未标的集补传；放这里因为时间线才是"看过什么"的完整视图。
            AppButton {
                id: uploadBtn
                objectName: "timelineUploadBtn"
                anchors.verticalCenter: parent.verticalCenter
                visible: root.bangumiEnabled
                text: "上传"
                onClicked: root.uploadRequested()
            }

            // 内容来源切换，页面内即时生效、不写配置；Bangumi 关闭时隐藏。
            SegmentedControl {
                id: sourceSeg
                objectName: "timelineSourceSeg"
                anchors.verticalCenter: parent.verticalCenter
                visible: root.bangumiEnabled
                options: [
                    { "label": "仅本地", "value": "local" },
                    { "label": "全部记录", "value": "merged" }
                ]
                currentValue: root.source
                onSelected: function (value) {
                    root.setSource(value)
                }
            }

            AppButton {
                id: refreshBtn
                anchors.verticalCenter: parent.verticalCenter
                text: root.busy ? "刷新中…" : "刷新"
                enabled: !root.busy
                onClicked: root.requestRefresh()
            }
        }

        Rectangle {
            width: parent.width
            height: Theme.lineThin
            color: Theme.border
        }
    }

    // ============ 记录列表 ============
    // 用 ListView 而非 Repeater：Repeater 不回收 delegate，model 一变就重建全部行，
    // 行数上千后「加载更多」会明显卡。
    ListView {
        id: listView
        objectName: "timelineList"
        anchors.top: headerBox.bottom
        anchors.topMargin: Theme.spacingMd
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.leftMargin: Theme.pagePadding
        anchors.rightMargin: Theme.pagePadding
        clip: true
        model: root.flatItems
        spacing: Theme.lineThin
        boundsBehavior: Flickable.StopAtBounds
        // 底部留出导航浮层高度，避免最后几行被挡住。
        bottomMargin: Theme.navContentGutter

        ScrollBar.vertical: AppScrollBar {
            id: vbar
            policy: ScrollBar.AsNeeded
        }

        // 滚到底自动加载下一页；页脚按钮作为显式兜底，避免自动加载在触控板/滚轮下失灵。
        onAtYEndChanged: {
            if (atYEnd && root.hasMore)
                root.loadMore()
        }

        delegate: Column {
            id: cell
            required property var modelData

            // modelData = {item, headerLabel}（见 flattenGroups）。
            width: listView.width - (vbar.visible ? vbar.width : 0)
            spacing: Theme.lineThin

            // 组标题（今天 / 昨天 / 日期），只在该组第一行上方出现。
            Text {
                width: cell.width
                visible: modelData.headerLabel !== ""
                text: modelData.headerLabel
                topPadding: Theme.spacingSm
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSm
                font.weight: Font.DemiBold
            }

            Rectangle {
                id: rowRect
                width: cell.width
                height: 48
                // 高亮取 containsMouse 与 hoveredKey 的或：前者在 delegate 重建后丢失，后者单独用会被旧 exited 清掉；
                // 静止态用 Theme.fade(...) 而非 "transparent"：后者是黑色透明，渐变时会先扫过深灰。
                color: (rowMouse.containsMouse
                        || root.hoveredKey === root.rowKey(modelData))
                       ? Theme.hoverFillStrong
                       : Theme.fade(Theme.hoverFillStrong)

                Behavior on color { ColorAnimation { duration: Theme.durFast } }

                Row {
                    anchors.fill: parent
                    anchors.leftMargin: Theme.spacingMd
                    anchors.rightMargin: Theme.spacingMd
                    spacing: Theme.spacingSm

                    // 序号徽标放进固定列宽的槽位，让各行动漫名左边缘上下对齐并与徽标拉开距离。
                    Item {
                        id: epBadgeSlot
                        anchors.verticalCenter: parent.verticalCenter
                        width: Math.max(76, epBadge.width)
                        height: 20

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
                                text: "EP" + root.fmtIndex(modelData.item.epIndex)
                                color: Theme.accent
                                font.pixelSize: Theme.fontXs
                            }
                        }
                    }

                    Text {
                        anchors.verticalCenter: parent.verticalCenter
                        width: Math.round((parent.width - 84) * 0.42)
                        text: modelData.item.subjectName
                        color: Theme.textPrimary
                        font.pixelSize: Theme.fontMd
                        elide: Text.ElideRight
                    }

                    // 中列：集标题；本地记录无集名时写「本地观看」，不留空列。
                    Text {
                        id: epCountLabel
                        anchors.verticalCenter: parent.verticalCenter
                        width: Math.max(implicitWidth, 56)
                        text: modelData.item.epTitle
                              || (modelData.item.isBangumi ? ""
                                                           : "本地观看")
                        color: Theme.textTertiary
                        font.pixelSize: Theme.fontSm
                        elide: Text.ElideRight
                    }

                    Row {
                        anchors.verticalCenter: parent.verticalCenter
                        spacing: Theme.spacingXs

                        // 「本地」tag 用主题色底，与「bgm」的中性描边区分。
                        Rectangle {
                            anchors.verticalCenter: parent.verticalCenter
                            visible: modelData.item.isLocal === true
                            width: localLabel.implicitWidth + 8
                            height: 16
                            radius: 2
                            color: Theme.accentSoft

                            Text {
                                id: localLabel
                                anchors.centerIn: parent
                                text: "本地"
                                color: Theme.accent
                                font.pixelSize: Theme.fontXs
                            }
                        }

                        // 「bgm」tag：来自 Bangumi 的集级记录；两个 tag 同时出现表示已本地看过且已同步。
                        Rectangle {
                            anchors.verticalCenter: parent.verticalCenter
                            visible: modelData.item.isBangumi === true
                            width: bgmLabel.implicitWidth + 8
                            height: 16
                            radius: 2
                            color: "transparent"
                            border.width: Theme.lineThin
                            border.color: Theme.border

                            Text {
                                id: bgmLabel
                                anchors.centerIn: parent
                                text: "bgm"
                                color: Theme.textTertiary
                                font.pixelSize: Theme.fontXs
                            }
                        }

                        Text {
                            id: timeLabel
                            anchors.verticalCenter: parent.verticalCenter
                            text: root.fmtTime(modelData.item.watchedAt)
                            color: Theme.textTertiary
                            font.pixelSize: Theme.fontSm
                        }
                    }
                }

                Rectangle {
                    anchors.bottom: parent.bottom
                    width: parent.width
                    height: Theme.lineThin
                    color: Theme.border
                    opacity: 0.5
                }

                MouseArea {
                    id: rowMouse
                    anchors.fill: parent
                    hoverEnabled: true

                    onEntered: root.hoveredKey = root.rowKey(modelData.item)
                    onExited: {
                        // 只清自己那一行：delegate 重建时旧的 exited 可能晚于新的 entered。
                        if (root.hoveredKey === root.rowKey(modelData.item))
                            root.hoveredKey = ""
                    }

                    // 未入库条目（subjectId == 0）没有本地详情页，用箭头光标提示不可点。
                    readonly property bool clickable: modelData.item.subjectId > 0
                    cursorShape: clickable ? Qt.PointingHandCursor
                                           : Qt.ArrowCursor
                    onClicked: {
                        if (clickable)
                            root.subjectClicked(modelData.item.subjectId)
                        else
                            // 未入库条目明确提示，避免像点了没反应。
                            root.statusMessage(
                                "「" + modelData.item.subjectName
                                + "」未入库，无法打开详情")
                    }
                }
            }
        }

        // ---- 页脚：加载更多 / 已显示全部 ----
        // 用 ListView 的 footer 而非列表外另放一块，使其随列表滚动、底部不留空白。
        footer: Column {
            width: listView.width
            spacing: Theme.spacingSm

            Item { width: 1; height: Theme.spacingMd }

            AppButton {
                anchors.horizontalCenter: parent.horizontalCenter
                visible: root.hasMore
                text: "加载更多（还有 " + root.hiddenByLimit + " 条）"
                onClicked: root.loadMore()
            }

            Text {
                width: parent.width
                visible: root.entries.length > 0 && !root.hasMore
                text: "已显示全部 " + root.totalCount + " 条"
                color: Theme.textTertiary
                font.pixelSize: Theme.fontSm
                horizontalAlignment: Text.AlignHCenter
            }

            Item { width: 1; height: Theme.spacingSm }
        }
    }

    // ---- 空状态（覆盖在列表区域）----
    Column {
        anchors.top: headerBox.bottom
        anchors.topMargin: Theme.spacingMd
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.leftMargin: Theme.pagePadding
        anchors.rightMargin: Theme.pagePadding
        spacing: Theme.spacingSm
        visible: root.entries.length === 0

        Item { width: 1; height: 60 }

        Text {
            anchors.horizontalCenter: parent.horizontalCenter
            text: "还没有观看记录"
            color: Theme.textSecondary
            font.pixelSize: Theme.fontLg
        }

        Text {
            width: parent.width
            text: root.emptyHint()
            color: Theme.textTertiary
            font.pixelSize: Theme.fontMd
            horizontalAlignment: Text.AlignHCenter
            wrapMode: Text.WordWrap
            lineHeight: 1.5
        }
    }

    // 空状态说明文案；同步范围是全部收藏状态，所以为空只可能是还没同步过或确实没标过单集。
    function emptyHint() {
        if (source !== "merged")
            return "播放剧集并在 PotPlayer 中看完后，这里会留下记录"
        if (bangumiItems.length > 0)
            // 这里是普通 Text（AutoText = 纯文本），不支持加粗，不能写 Markdown/HTML 标记。
            return "还没有逐集记录\n"
                 + "动态页收录的是「逐集」标记（Bangumi 网页上「看过 ep.5」那种）；"
                 + "只标了整部番状态、没标过单集的条目不会出现在这里。\n"
                 + "点右上角「刷新」同步一次（首次会拉取全部收藏，约十几秒）。"
        return "暂无内容 —— 点右上角「刷新」同步 Bangumi 观看记录"
    }

    // 按首屏条数 N（bangumi.ep_timeline_count）截取整页列表，cap = N + extraPages * pageStep；
    // 仅 merged 模式生效；N <= 0 时只隐藏 Bangumi 部分，本地记录照常显示。
    function applyLimit(list) {
        if (source !== "merged" || !bangumiEnabled)
            return list
        var n = epLimit()
        if (n <= 0) {
            // N=0：只藏掉 Bangumi 部分，不删数据，把 N 调回来即可立即恢复显示。
            return list.filter(function (e) { return !e.isBangumi })
        }
        var cap = n + extraPages * pageStep
        return list.length <= cap ? list : list.slice(0, cap)
    }

    // 追加一页（滚动到底或点「加载更多」时调用）。
    function loadMore() {
        if (hasMore)
            extraPages += 1
    }

    // 「集级记录条数」的数值形态，取不到或非法时返回 0（不设上限）；
    // getAll() 是 Slot 调用、不构成绑定依赖，其刷新依赖 reloadWatchedEpisodes 触发上层重算。
    function epLimit() {
        if (typeof settingsBridge === "undefined" || !settingsBridge)
            return 0
        var v = settingsBridge.getAll()
        if (!v || v["bangumi.ep_timeline_count"] === undefined)
            return 0
        var n = parseInt(v["bangumi.ep_timeline_count"], 10)
        return (isNaN(n) || n < 0) ? 0 : n
    }

    // 读取「集级记录条数」设置，仅用于文案展示。
    function epCountSetting() {
        if (typeof settingsBridge === "undefined" || !settingsBridge)
            return "N"
        var v = settingsBridge.getAll()
        return (v && v["bangumi.ep_timeline_count"] !== undefined)
                ? v["bangumi.ep_timeline_count"] : "N"
    }

    // ---- 分组：按最近观看日期切组并拍平成 ListView 的 model ----
    // 每项为 {item, headerLabel}，headerLabel 非空表示该行是组首、上方要画组标题。
    function flattenGroups(list) {
        if (!list || list.length === 0)
            return []
        var out = []
        var curLabel = ""
        for (let i = 0; i < list.length; i++) {
            let item = list[i]
            let label = dayLabel(item.watchedAt)
            // 组标题并进该组第一行而非插入独立标题项，避免用 DelegateChooser 分派两种 delegate。
            let first = (i === 0 || label !== curLabel)
            out.push({
                "item": item,
                "headerLabel": first ? label : ""
            })
            curLabel = label
        }
        return out
    }

    // 把 ISO 时间串转成组名，按距今多久分档（今天/昨天/前天/本周/上周/本月/上月/按月）；
    // 不按天分档是为了避免大量只含 1~2 条的碎片组；周以周一为界。
    function dayLabel(iso) {
        var d = parseDate(iso)
        if (!d)
            return "未知日期"
        var today = new Date()
        var d0 = startOfDay(d)
        var days = Math.floor((startOfDay(today) - d0) / 86400000)
        if (days <= 0)
            return "今天"
        if (days === 1)
            return "昨天"
        if (days === 2)
            return "前天"

        // 本周：本周一 00:00 起；未来时刻已在上面归入"今天"。
        var thisWeek = weekStart(today)
        if (d0.getTime() >= thisWeek.getTime())
            return "本周"
        // 上周：上周一 ~ 本周日。
        if (d0.getTime() >= addDays(thisWeek, -7).getTime())
            return "上周"

        // 本月：与今天同月且未被本周/上周覆盖；必须在"上周"之后判断，跨月的一周可能整周属上月。
        if (d.getFullYear() === today.getFullYear()
                && d.getMonth() === today.getMonth())
            return "本月"
        // 上月：不早于上个月 1 号（更早的按月归档）。
        if (d0.getTime() >= monthStart(today, 1).getTime())
            return "上月"

        return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + " 月"
    }

    // 所在自然周的周一 00:00；JS 的 getDay() 周日为 0，故先 +6 再取模。
    function weekStart(d) {
        var s = startOfDay(d)
        var back = (s.getDay() + 6) % 7
        return new Date(s.getFullYear(), s.getMonth(), s.getDate() - back)
    }

    // 日期加减天数，Date 构造器会自动处理跨月/跨年。
    function addDays(d, n) {
        return new Date(d.getFullYear(), d.getMonth(), d.getDate() + n)
    }

    // n 个月前的那个月的 1 号。
    function monthStart(d, n) {
        return new Date(d.getFullYear(), d.getMonth() - n, 1)
    }

    // 相对时间：刚刚 / N 分钟前 / N 小时前 / HH:MM / MM-DD；
    // 当天的记录用"N 小时前"比 HH:MM 更直观。
    function fmtTime(iso) {
        var d = parseDate(iso)
        if (!d)
            return ""
        var now = new Date()
        var sec = (now - d) / 1000
        if (sec < 0)
            return pad2(d.getHours()) + ":" + pad2(d.getMinutes())
        if (sec < 60)
            return "刚刚"
        if (sec < 3600)
            return Math.floor(sec / 60) + " 分钟前"
        if (startOfDay(d).getTime() === startOfDay(now).getTime())
            return Math.floor(sec / 3600) + " 小时前"
        return pad2(d.getMonth() + 1) + "-" + pad2(d.getDate())
    }

    function startOfDay(d) {
        return new Date(d.getFullYear(), d.getMonth(), d.getDate())
    }

    // 解析 ISO 时间串；带时区偏移的能识别，不带时区的按本地时间处理
    // （软件单机使用，误差可接受）。
    function parseDate(iso) {
        if (!iso)
            return null
        var d = new Date(iso)
        if (isNaN(d.getTime()))
            return null
        return d
    }

    function pad2(n) {
        return n < 10 ? "0" + n : "" + n
    }

    function fmtIndex(v) {
        return (Math.round(v * 100) / 100).toString()
    }

    // 标题下的说明文字，按当前模式给出不同口径的统计（本地条数 / Bangumi 逐集条数 / 已显示-全部）；
    // 不报"同步了多少部"，避免与「显示条数」并排出现两个含义不同的数字。
    function headerText() {
        var parts = []
        if (source === "local") {
            if (entries.length > 0)
                parts.push("本地 " + entries.length + " 条")
            else
                parts.push("暂无观看记录")
            return parts.join(" · ")
        }

        if (localEntries.length > 0)
            parts.push("本地 " + localEntries.length + " 条")
        if (bangumiEpisodes.length > 0)
            parts.push("Bangumi 逐集 " + bangumiEpisodes.length + " 条")
        else
            parts.push("未同步逐集记录")
        // 列表被截取时说清口径，否则看起来像数据丢了。
        if (hiddenByLimit > 0)
            parts.push("已显示 " + entries.length + " / " + totalCount + " 条")
        return parts.join(" · ")
    }

    // 滚动到指定位置（截图/诊断用）；y 为像素，会被夹到可滚动范围内。
    function scrollTo(y) {
        listView.contentY = Math.max(
            0, Math.min(y, listView.contentHeight - listView.height))
    }
}
