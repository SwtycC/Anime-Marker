pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls

// rss / library / settingsBridge 是 Python 注入的上下文属性，静态检查看不到它们。
// qmllint disable unqualified

// 订阅页：RSS 订阅源管理与下载记录。
// 顶部「添加订阅」展开内联表单；每条显示名称/地址/绑定条目/判新规则/下载统计/开关，
// 行尾操作为下载器、绑定、编辑、删除。
Item {
    id: root

    // 防御性写法：上下文属性在独立加载本文件时不存在（同 PosterWallPage）
    property var sources: typeof rss !== "undefined" && rss ? rss.sources : []
    property var downloads: typeof rss !== "undefined" && rss ? rss.downloads : []
    // 可绑定的本地条目（有 bangumi_id 的才算）
    property var linkableSubjects: typeof library !== "undefined" && library
                                   ? library.subjects.filter(function (s) {
                                         return s.bangumiId > 0
                                     })
                                   : []
    // 绑定弹窗里搜索框的关键词（存成小写，比较时不再重复转）
    property string bindQuery: ""

    /// 「下载完自动扫描」解析不出对应条目的记录，按订阅聚合（sourceId → count）。
    /// 这类记录会永久卡在「下完了却扫不进库」，还会被 new_only 当成新集重复下发；
    /// 唯一自愈手段是用户重新绑定该订阅，故必须让他看得见。
    readonly property var unresolvedMap: {
        const m = ({})
        const list = (typeof rss !== "undefined" && rss)
                     ? rss.unresolvedDownloads : []
        for (let i = 0; i < list.length; ++i)
            m[list[i].sourceId] = list[i].count
        return m
    }

    /// 某个订阅有多少条记录解析不出条目（0 = 正常）。
    function unresolvedCount(sourceId) {
        return root.unresolvedMap[sourceId] || 0
    }
    // 过滤后的可绑定条目（绑定弹窗列表用），口径同海报墙：标题/原名/中文名/系列名/别名。
    // 必须写成 property 而非函数：property 参与绑定追踪，搜索词变化时才会重算。
    readonly property var filteredLinkableSubjects: {
        const q = root.bindQuery
        if (q === "")
            return root.linkableSubjects
        const out = []
        for (let i = 0; i < root.linkableSubjects.length; i++) {
            const s = root.linkableSubjects[i]
            if (root.subjectMatches(s, q))
                out.push(s)
        }
        return out
    }

    property bool addFormVisible: false
    property int editingId: 0          // 0 = 新增模式
    property int bindingId: 0          // 正在选绑定条目的订阅 ID
    property bool showDownloads: false
    // 轮询状态（来自 RssBridge 的 Property，检查中/上次结果）
    readonly property bool pollRunning: typeof rss !== "undefined" && rss
                                        ? rss.pollRunning : false
    readonly property string pollStatus: typeof rss !== "undefined" && rss
                                        ? rss.pollStatus : ""

    signal statusMessage(string text)

    /// 请求打开某个本地条目的详情页（由 Main.qml 接）。
    /// 传本地主键 localSubjectId（与详情页 load(sid) 同一 id 空间）；未绑定时为 0，标签不可点。
    signal subjectClicked(int subjectId)

    Flickable {
        id: flick
        anchors.fill: parent
        clip: true
        contentWidth: width
        contentHeight: Math.max(
            Theme.pagePadding + content.implicitHeight
                + Theme.navContentGutter, height)
        boundsBehavior: Flickable.StopAtBounds

        ScrollBar.vertical: AppScrollBar {
            id: vbar
            policy: ScrollBar.AsNeeded
        }

        Column {
            id: content
            x: Theme.pagePadding
            y: Theme.pagePadding
            width: flick.width - Theme.pagePadding * 2
                   - (vbar.visible ? vbar.width : 0)
            spacing: Theme.spacingMd

            // ---- 标题行 ----
            Row {
                width: parent.width
                spacing: Theme.spacingMd

                // 宽度 = 行宽 − 所有右侧按钮 − 间距；以后加按钮必须同步这里。
                Column {
                    width: parent.width - pollBtn.width - addBtn.width
                           - downloadBtn.width - Theme.spacingMd * 3
                    spacing: 2

                    Text {
                        text: "订阅"
                        color: Theme.textPrimary
                        font.pixelSize: Theme.fontXl
                        font.weight: Font.DemiBold
                    }

                    // 状态行：条数 + 上次检查时间/结果（见 RssBridge.pollStatus）。
                    Text {
                        width: parent.width
                        text: {
                            var n = root.sources.length
                            var head = n > 0 ? n + " 个订阅源"
                                             : "尚无订阅源，点右侧「添加订阅」开始"
                            var st = root.pollStatus
                            return st ? head + " · " + st : head
                        }
                        color: root.pollRunning ? Theme.accent
                                                : Theme.textTertiary
                        font.pixelSize: Theme.fontSm
                        elide: Text.ElideRight
                    }
                }

                // 「立即检查」：手动触发一次轮询；检查期间禁用，后端也拒绝并发。
                AppButton {
                    id: pollBtn
                    objectName: "rssPollBtn"
                    anchors.verticalCenter: parent.verticalCenter
                    text: root.pollRunning ? "检查中…" : "立即检查"
                    enabled: !root.pollRunning
                    onClicked: {
                        if (typeof rss !== "undefined" && rss)
                            rss.requestPoll()
                    }
                }

                AppButton {
                    id: downloadBtn
                    anchors.verticalCenter: parent.verticalCenter
                    text: root.showDownloads ? "隐藏记录" : "下载记录"
                    onClicked: {
                        root.showDownloads = !root.showDownloads
                        // 打开记录时顺手拉一次进度（失败静默），否则要等下一次轮询。
                        if (root.showDownloads && typeof rss !== "undefined" && rss)
                            rss.refreshTorrents()
                    }
                }

                AppButton {
                    id: addBtn
                    anchors.verticalCenter: parent.verticalCenter
                    text: root.addFormVisible ? "取消" : "添加订阅"
                    onClicked: {
                        root.addFormVisible = !root.addFormVisible
                        // 只切换 addFormVisible，不影响编辑状态。
                        if (root.addFormVisible)
                            addForm.setValues("", "", "new_only")
                    }
                }
            }

            Rectangle {
                width: parent.width
                height: Theme.lineThin
                color: Theme.border
            }

            // ---- 新增表单（只服务新增；编辑表单在卡片下方内联展开）----
            SubscriptionForm {
                id: addForm
                objectName: "subAddForm"
                width: parent.width
                // 只看 addFormVisible：新增与编辑是独立面板，可同时在屏幕上。
                visible: root.addFormVisible
                title: "添加订阅"
                ruleValue: "new_only"
                onSubmitted: function (name, url, rule) {
                    root.saveForm(0, name, url, rule)
                }
                onCancelled: {
                    root.addFormVisible = false
                }
            }

            // ---- 订阅源列表 ----
            Column {
                id: listColumn
                width: parent.width
                spacing: Theme.spacingSm

                Repeater {
                    model: root.sources

                    delegate: Rectangle {
                        id: sourceCard
                        required property var modelData

                        readonly property bool editing: root.editingId === modelData.id

                        width: listColumn.width
                        height: cardColumn.implicitHeight + Theme.spacingMd * 2
                        color: Theme.surfaceBg
                        border.width: Theme.lineThin
                        // 编辑中的卡片描边换成主题色：一眼看出在改哪一条
                        border.color: editing ? Theme.accent : Theme.border
                        radius: Theme.radiusMd

                        Column {
                            id: cardColumn
                            anchors.left: parent.left
                            anchors.right: parent.right
                            anchors.verticalCenter: parent.verticalCenter
                            anchors.margins: Theme.spacingMd
                            spacing: Theme.spacingXs

                            // 第一行：名称 + 绑定 + 开关 + 操作
                            Row {
                                width: parent.width
                                spacing: Theme.spacingSm

                                Text {
                                    anchors.verticalCenter: parent.verticalCenter
                                    width: Math.min(implicitWidth, parent.width * 0.4)
                                    text: sourceCard.modelData.name
                                    color: sourceCard.modelData.enabled
                                           ? Theme.textPrimary : Theme.textTertiary
                                    font.pixelSize: Theme.fontMd
                                    font.weight: Font.DemiBold
                                    elide: Text.ElideRight
                                }

                                // 绑定标签（点击进入详情页）：悬停底色往主题色压深 + 手型光标，
                                // 用 mix 而非降透明度以保持不透明。
                                Rectangle {
                                    id: bindChip
                                    anchors.verticalCenter: parent.verticalCenter
                                    visible: sourceCard.modelData.subjectName !== ""
                                    width: bindLabel.implicitWidth + Theme.spacingMd
                                    height: 20
                                    radius: Theme.radiusSm
                                    color: bindChip.hovered
                                           ? Theme.mix(Theme.accentSoft,
                                                       Theme.accent, 0.45)
                                           : Theme.accentSoft

                                    /// 未绑定（localSubjectId=0）时不可点，避免将来改显示条件后点到无效 id。
                                    readonly property bool clickable:
                                        (sourceCard.modelData.localSubjectId || 0) > 0
                                    readonly property bool hovered:
                                        bindChipMouse.containsMouse && clickable

                                    Behavior on color {
                                        ColorAnimation { duration: Theme.durFast }
                                    }

                                    Text {
                                        id: bindLabel
                                        anchors.centerIn: parent
                                        text: "→ " + sourceCard.modelData.subjectName
                                        color: Theme.accent
                                        font.pixelSize: Theme.fontXs
                                        elide: Text.ElideRight
                                    }

                                    MouseArea {
                                        id: bindChipMouse
                                        anchors.fill: parent
                                        hoverEnabled: true
                                        enabled: bindChip.clickable
                                        cursorShape: Qt.PointingHandCursor
                                        onClicked: root.subjectClicked(
                                            sourceCard.modelData.localSubjectId || 0)
                                        // 不挂 ToolTip：底色加深 + 手型光标已足够表意。
                                    }
                                }

                                // ---- 弹簧：把「启用」推到最右侧 ----
                                // Row 不认 Layout.fillWidth（那是 RowLayout 的附加属性），只能用显式宽度：
                                // 弹簧放在倒数第二，width = 父宽 − 自身 x − 开关宽 − 间距。
                                Item {
                                    id: spring
                                    height: 1
                                    width: Math.max(0,
                                                    parent.width - x
                                                    - enableBox.width
                                                    - Theme.spacingSm)
                                }

                                CheckBoxLine {
                                    id: enableBox
                                    anchors.verticalCenter: parent.verticalCenter
                                    text: checked ? "启用" : "停用"
                                    checked: sourceCard.modelData.enabled
                                    onToggled: function (v) {
                                        if (typeof rss !== "undefined" && rss)
                                            rss.setEnabled(sourceCard.modelData.id, v)
                                    }
                                }
                            }

                            // 第二行：地址
                            Text {
                                width: parent.width
                                text: sourceCard.modelData.url
                                color: Theme.textTertiary
                                font.pixelSize: Theme.fontSm
                                elide: Text.ElideMiddle
                            }

                            // 第三行：规则 + 统计 + 错误
                            Row {
                                width: parent.width
                                spacing: Theme.spacingMd

                                Text {
                                    anchors.verticalCenter: parent.verticalCenter
                                    text: sourceCard.modelData.ruleLabel
                                    color: Theme.textSecondary
                                    font.pixelSize: Theme.fontSm
                                }

                                Text {
                                    anchors.verticalCenter: parent.verticalCenter
                                    visible: sourceCard.modelData.downloadCount > 0
                                    text: "下载 " + sourceCard.modelData.downloadCount
                                          + "（完成 " + sourceCard.modelData.completedCount
                                          + (sourceCard.modelData.failedCount > 0
                                             ? " · 失败 " + sourceCard.modelData.failedCount
                                             : "")
                                          + "）"
                                    color: sourceCard.modelData.failedCount > 0
                                           ? Theme.dangerColor : Theme.textTertiary
                                    font.pixelSize: Theme.fontSm
                                }

                                Text {
                                    anchors.verticalCenter: parent.verticalCenter
                                    width: parent.width - x
                                    visible: sourceCard.modelData.lastError !== ""
                                    text: "⚠ " + sourceCard.modelData.lastError
                                    color: Theme.dangerColor
                                    font.pixelSize: Theme.fontSm
                                    elide: Text.ElideRight
                                }
                            }

                            // ---- 第三行半：「下载完自动扫描」找不到条目的记录 ----
                            // 这类记录不会自动入库，还会被 new_only 当成新集重复下发，只能靠重新绑定。
                            // 用被动文字不弹窗（它来自后台轮询）；绑定一变后端会自动补扫。
                            Text {
                                width: parent.width
                                visible: root.unresolvedCount(sourceCard.modelData.id) > 0
                                text: "⚠ 有 "
                                      + root.unresolvedCount(sourceCard.modelData.id)
                                      + " 条下载记录找不到对应条目"
                                      + "（本订阅的绑定条目可能已被删除）——"
                                      + " 请点「绑定」重新绑定"
                                color: Theme.warningColor
                                font.pixelSize: Theme.fontSm
                                wrapMode: Text.WordWrap
                            }

                            // 第四行：操作按钮
                            Row {
                                spacing: Theme.spacingSm
                                topPadding: Theme.spacingXs

                                // 「下载器」放在三个按钮左边：它管下载行为，与右侧的订阅管理动作性质不同。
                                AppButton {
                                    objectName: "subDownloaderBtn"
                                    text: "下载器"
                                    onClicked: downloaderDialog.open(sourceCard.modelData)
                                }

                                AppButton {
                                    text: sourceCard.modelData.subjectName !== ""
                                          ? "改绑定" : "绑定条目"
                                    onClicked: {
                                        root.bindingId = sourceCard.modelData.id
                                        // 清掉上次的搜索词与新建栏内容，避免旧关键词/旧回显残留。
                                        root.bindQuery = ""
                                        bindSearch.text = ""
                                        newSubjectField.text = ""
                                        bindDialog.clearMatchInfo()
                                        bindDialog.open()
                                    }
                                }

                                // 「编辑 / 取消」同一颗按钮：编辑中时文案变「取消」。
                                AppButton {
                                    objectName: "subEditBtn"
                                    text: sourceCard.editing ? "取消" : "编辑"
                                    onClicked: {
                                        if (sourceCard.editing) {
                                            root.editingId = 0
                                            return
                                        }
                                        root.editingId = sourceCard.modelData.id
                                        // 不要收掉「添加」表单：两者是独立面板，同时打开没问题。
                                        // 用 setValues 预填：表单已抽成组件，外部只能通过其方法填值。
                                        editForm.setValues(sourceCard.modelData.name,
                                                           sourceCard.modelData.url,
                                                           sourceCard.modelData.rule)
                                    }
                                }

                                AppButton {
                                    text: "删除"
                                    variant: "normal"
                                    onClicked: root.confirmDelete(sourceCard.modelData)
                                }
                            }

                            // ---- 编辑表单：内联在被编辑的卡片下方，点哪条改哪条 ----
                            SubscriptionForm {
                                id: editForm
                                width: parent.width
                                visible: sourceCard.editing
                                title: "编辑订阅"
                                onSubmitted: function (name, url, rule) {
                                    root.saveForm(sourceCard.modelData.id, name, url, rule)
                                }
                                onCancelled: {
                                    root.editingId = 0
                                }
                            }
                        }
                    }
                }
            }

            // ---- 空状态 ----
            Column {
                width: parent.width
                height: 180
                visible: root.sources.length === 0
                spacing: Theme.spacingSm

                Item { width: 1; height: 40 }

                Text {
                    anchors.horizontalCenter: parent.horizontalCenter
                    text: "还没有订阅源"
                    color: Theme.textSecondary
                    font.pixelSize: Theme.fontLg
                }

                Text {
                    anchors.horizontalCenter: parent.horizontalCenter
                    text: "添加 RSS 订阅后，可以把更新与本地媒体库联动"
                    color: Theme.textTertiary
                    font.pixelSize: Theme.fontMd
                }
            }

            // ---- 下载记录 ----
            Column {
                width: parent.width
                spacing: Theme.spacingSm
                visible: root.showDownloads

                Rectangle {
                    width: parent.width
                    height: Theme.lineThin
                    color: Theme.border
                }

                Text {
                    topPadding: Theme.spacingSm
                    text: "下载记录"
                    color: Theme.textPrimary
                    font.pixelSize: Theme.fontLg
                    font.weight: Font.DemiBold
                }

                Text {
                    width: parent.width
                    visible: root.downloads.length === 0
                    // 文案随有无订阅源变化，避免引导语与实际状态不符。
                    text: root.sources.length === 0
                          ? "还没有订阅源，添加并启用后会自动检查新集"
                          : "暂无下载记录 —— 点右上角「立即检查」试一次"
                    color: Theme.textTertiary
                    font.pixelSize: Theme.fontSm
                    wrapMode: Text.WordWrap
                }

                Repeater {
                    model: root.downloads

                    delegate: Rectangle {
                        id: downloadRow
                        required property var modelData

                        width: parent.width
                        // 高度 = 基础行 + 进度条行 + 失败原因行（两者可能同时出现）。
                        height: 36
                                + (downloadRow.modelData.progress >= 0 ? 20 : 0)
                                + (downloadRow.modelData.lastError !== "" ? 20 : 0)
                        color: "transparent"

                        Row {
                            anchors.fill: parent
                            spacing: Theme.spacingMd

                            Text {
                                anchors.verticalCenter: parent.verticalCenter
                                width: 60
                                text: "EP" + root.fmtIndex(downloadRow.modelData.epIndex)
                                color: Theme.accent
                                font.pixelSize: Theme.fontSm
                            }

                            // 标题 + 进度条（竖排）
                            Column {
                                anchors.verticalCenter: parent.verticalCenter
                                width: parent.width - 60 - rightPart.width
                                       - Theme.spacingMd * 2
                                spacing: 3

                                Text {
                                    width: parent.width
                                    text: downloadRow.modelData.torrentTitle
                                    color: Theme.textPrimary
                                    font.pixelSize: Theme.fontSm
                                    elide: Text.ElideRight
                                }

                                // 只在拿到真实进度时显示（progress < 0 = 没查到），
                                // 否则 0% 空条会让人以为卡住了。
                                Row {
                                    width: parent.width
                                    spacing: Theme.spacingXs
                                    visible: downloadRow.modelData.progress >= 0

                                    Rectangle {
                                        anchors.verticalCenter: parent.verticalCenter
                                        width: parent.width - pctText.width
                                               - Theme.spacingXs
                                        height: 4
                                        radius: height / 2
                                        color: Theme.surfaceAlt

                                        Rectangle {
                                            width: Math.round(parent.width
                                                   * Math.max(0, Math.min(
                                                         1,
                                                         downloadRow.modelData.progress)))
                                            height: parent.height
                                            radius: height / 2
                                            color: downloadRow.modelData.progress >= 1
                                                   ? Theme.successColor
                                                   : Theme.accent
                                            Behavior on width {
                                                NumberAnimation {
                                                    duration: Theme.durFast
                                                }
                                            }
                                        }
                                    }

                                    Text {
                                        id: pctText
                                        anchors.verticalCenter: parent.verticalCenter
                                        text: Math.round(
                                                  downloadRow.modelData.progress * 100)
                                              + "%"
                                        color: Theme.textTertiary
                                        font.pixelSize: Theme.fontXs
                                    }
                                }

                                // 失败原因直接显示在记录上，不必翻日志。
                                Text {
                                    width: parent.width
                                    visible: downloadRow.modelData.lastError !== ""
                                    text: "⚠ " + downloadRow.modelData.lastError
                                    color: Theme.dangerColor
                                    font.pixelSize: Theme.fontXs
                                    elide: Text.ElideRight
                                }
                            }

                            // 右侧：状态 + 「下发」按钮
                            Row {
                                id: rightPart
                                anchors.verticalCenter: parent.verticalCenter
                                spacing: Theme.spacingSm

                                Text {
                                    anchors.verticalCenter: parent.verticalCenter
                                    text: downloadRow.modelData.stateLabel !== ""
                                          ? downloadRow.modelData.stateLabel
                                          : downloadRow.modelData.statusLabel
                                    color: downloadRow.modelData.status === "failed"
                                           ? Theme.dangerColor : Theme.textTertiary
                                    font.pixelSize: Theme.fontSm
                                }

                                // 「下发」只对待确认记录显示：已下发的再点只会重复添加同一种子。
                                AppButton {
                                    anchors.verticalCenter: parent.verticalCenter
                                    visible: downloadRow.modelData.canPush
                                    text: "下发"
                                    onClicked: {
                                        if (typeof rss !== "undefined" && rss)
                                            rss.requestPush(downloadRow.modelData.id)
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    // ---- 绑定条目弹窗 ----
    Dialog {
        id: bindDialog
        objectName: "bindDialog"        // 诊断/探针用
        modal: true
        anchors.centerIn: parent
        width: 420
        padding: Theme.spacingLg
        title: "绑定本地条目"

        /// 把推断出的名称写进「新建条目」输入框。
        /// newSubjectField 对文件根作用域不可见，故在此暴露方法供外层调用。
        function setName(value) {
            newSubjectField.text = value || ""
            filledName = value || ""
        }

        /// 「获取」的识别回显（由 rss.matchPreviewed 写入）。
        /// 让用户在点「新建并绑定」前看到匹配到哪一部及原名/别名，认错可当场改名。
        property string matchInfo: ""
        property bool matchOk: false
        /// Bangumi 总开关（关闭时"新建时匹配"禁用）
        property bool bangumiEnabled: true

        onAboutToShow: {
            var s = "true"
            if (typeof settingsBridge !== "undefined" && settingsBridge)
                s = String(settingsBridge.getValue("bangumi.enabled", "true")).toLowerCase()
            bangumiEnabled = (s === "true" || s === "1" || s === "yes")
        }
        /// 回显仅在输入框仍等于它时显示：改了名字那次识别即作废（后端判据相同）。
        property string filledName: ""

        function setMatchInfo(ok, text) {
            matchOk = ok
            matchInfo = text || ""
        }

        function clearMatchInfo() {
            matchInfo = ""
            filledName = ""
        }

        background: Rectangle {
            color: Theme.surfaceBg
            border.width: Theme.lineThin
            border.color: Theme.border
            radius: Theme.radiusMd
        }

        contentItem: Column {
            spacing: Theme.spacingSm

            Text {
                text: "选择该订阅对应的本地动漫："
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSm
            }

            // ---- 搜索框 ----
            // 可绑定条目是整个媒体库，铺开太长；后端已把标题/原名/别名拼成 searchText，
            // 这里一个 indexOf 即可按各语言名搜索。
            AppTextField {
                id: bindSearch
                objectName: "bindSearchField"
                width: parent.width
                placeholder: "输入关键词筛选（支持别名）"
                // 单向写入 root.bindQuery，直接绑 text 会形成循环。
                onEdited: root.bindQuery = bindSearch.text.trim().toLowerCase()
            }

            Flickable {
                width: parent.width
                height: 260
                clip: true
                contentHeight: bindList.implicitHeight
                boundsBehavior: Flickable.StopAtBounds
                ScrollBar.vertical: AppScrollBar { policy: ScrollBar.AsNeeded }

                Column {
                    id: bindList
                    width: parent.width
                    spacing: Theme.lineThin

                    Repeater {
                        model: root.filteredLinkableSubjects

                        delegate: Rectangle {
                            id: bindRow
                            required property var modelData

                            width: bindList.width
                            height: 32
                            color: bindRowMouse.containsMouse ? Theme.hoverFill
                                                              : "transparent"

                            Text {
                                anchors.verticalCenter: parent.verticalCenter
                                anchors.left: parent.left
                                anchors.leftMargin: Theme.spacingSm
                                width: parent.width - Theme.spacingLg
                                text: bindRow.modelData.title
                                color: Theme.textPrimary
                                font.pixelSize: Theme.fontSm
                                elide: Text.ElideRight
                            }

                            MouseArea {
                                id: bindRowMouse
                                anchors.fill: parent
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: {
                                    if (typeof rss !== "undefined" && rss)
                                        rss.linkSubject(root.bindingId,
                                                        bindRow.modelData.id)
                                    bindDialog.close()
                                }
                            }
                        }
                    }
                }
            }

            // 空态分两种：无可绑定条目 vs 被搜索词过滤光，文案必须不同。
            Text {
                width: parent.width
                visible: root.filteredLinkableSubjects.length === 0
                text: root.linkableSubjects.length === 0
                      ? "没有已匹配 Bangumi 的条目，请先扫描媒体库"
                      : "没有匹配「" + bindSearch.text + "」的条目"
                color: Theme.textTertiary
                font.pixelSize: Theme.fontSm
                wrapMode: Text.WordWrap
            }

            // ---- 新建条目（「全部下载」场景）----
            // 该规则下订阅源往往还没有本地条目，故提供从订阅源直接建条目的入口；
            // 名称可先「获取」再改，Bangumi 关闭时跳过匹配。
            Rectangle {
                width: parent.width
                height: Theme.lineThin
                color: Theme.border
            }

            Text {
                width: parent.width
                text: "找不到想要的条目？可以从该订阅源新建一个："
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSm
                wrapMode: Text.WordWrap
            }

            Row {
                width: parent.width
                spacing: Theme.spacingSm

                AppTextField {
                    id: newSubjectField
                    objectName: "newSubjectNameField"
                    width: parent.width - fetchBtn.width - createBtn.width
                           - Theme.spacingSm * 2
                    placeholder: "条目名（可先「获取」再改）"
                }

                AppButton {
                    id: fetchBtn
                    text: "获取"
                    onClicked: {
                        if (typeof rss === "undefined" || !rss)
                            return
                        var src = root.sourceById(root.bindingId)
                        if (!src || src.url === "") {
                            root.statusMessage("该订阅还没填地址，请先编辑补充")
                            return
                        }
                        // 两次网络请求需要即时反馈，否则用户以为没点到又点一次。
                        bindDialog.setMatchInfo(true, "正在识别（抓订阅源 + 匹配 Bangumi）…")
                        rss.suggestSubjectName(src.url)
                    }
                }

                AppButton {
                    id: createBtn
                    text: "新建并绑定"
                    variant: "primary"
                    enabled: newSubjectField.text.trim() !== ""
                    onClicked: {
                        if (typeof rss === "undefined" || !rss)
                            return
                        // 不要写 root.matchBox：matchBox 是本组件作用域的 id，root 上没有该属性，
                        // 取 .checked 会抛 TypeError 并中断 onClicked（表现为点了没反应）。
                        rss.createSubjectFromSource(
                            root.bindingId, newSubjectField.text.trim(),
                            matchBox.checked)
                        bindDialog.close()
                    }
                }
            }

            // ---- 「获取」识别 + 预匹配回显 ----
            // 说明认出的名字与匹配到哪一部（含原名与别名数）；改名后该行自动消失。
            Text {
                objectName: "bindMatchInfo"
                width: parent.width
                visible: bindDialog.matchInfo !== ""
                         && newSubjectField.text.trim() === bindDialog.filledName
                text: bindDialog.matchInfo
                // 匹配到 = 强调色（"认对了"），没匹配/失败 = 次要色（别当成错误）
                color: bindDialog.matchOk ? Theme.accent : Theme.textTertiary
                font.pixelSize: Theme.fontSm
                wrapMode: Text.WordWrap
            }

            CheckBoxLine {
                id: matchBox
                objectName: "matchOnCreateBox"
                // 默认勾上（Bangumi 关闭时禁用并置为未勾选）
                checked: bindDialog.bangumiEnabled
                enabled: bindDialog.bangumiEnabled
                text: bindDialog.bangumiEnabled
                      ? "新建时匹配 Bangumi（拉取封面、集数、tag）"
                      : "Bangumi 已关闭，仅新建本地条目（不匹配）"
            }

            Row {
                anchors.right: parent.right
                spacing: Theme.spacingSm

                AppButton {
                    text: "解除绑定"
                    visible: root.currentBindingName() !== ""
                    onClicked: {
                        if (typeof rss !== "undefined" && rss)
                            rss.linkSubject(root.bindingId, 0)
                        bindDialog.close()
                    }
                }
            }
        }
    }

    // ---- 下载器弹窗（标题过滤 + 保存到指定条目目录）----
    RssDownloaderDialog {
        id: downloaderDialog
        objectName: "rssDownloaderDialog"
    }

    // ---- 删除确认弹窗 ----
    Dialog {
        id: deleteDialog
        modal: true
        anchors.centerIn: parent
        width: 360
        padding: Theme.spacingLg
        title: "删除订阅"

        property int targetId: 0
        property string targetName: ""

        background: Rectangle {
            color: Theme.surfaceBg
            border.width: Theme.lineThin
            border.color: Theme.border
            radius: Theme.radiusMd
        }

        contentItem: Column {
            spacing: Theme.spacingMd

            Text {
                width: parent.width
                text: "确定删除订阅「" + deleteDialog.targetName + "」？\n"
                      + "其下载记录也会一并删除。"
                color: Theme.textPrimary
                font.pixelSize: Theme.fontSm
                wrapMode: Text.WordWrap
            }

            Row {
                anchors.right: parent.right
                spacing: Theme.spacingSm

                AppButton {
                    text: "取消"
                    onClicked: deleteDialog.close()
                }

                AppButton {
                    text: "删除"
                    // 不可逆操作用红色 variant，避免用户顺手点下去。
                    variant: "danger"
                    onClicked: {
                        if (typeof rss !== "undefined" && rss)
                            rss.removeSource(deleteDialog.targetId)
                        deleteDialog.close()
                    }
                }
            }
        }
    }

    // ---- 逻辑 ----
    /// 保存表单（新增或更新），参数由表单的 submitted 信号传入。
    function saveForm(id, name, url, rule) {
        if (typeof rss === "undefined" || !rss)
            return
        if (id > 0)
            rss.updateSource(id, name, url, rule, true)
        else
            rss.addSource(name, url, rule)
        root.addFormVisible = false
        root.editingId = 0
    }

    function confirmDelete(item) {
        deleteDialog.targetId = item.id
        deleteDialog.targetName = item.name
        deleteDialog.open()
    }

    function currentBindingName() {
        for (let i = 0; i < root.sources.length; i++) {
            if (root.sources[i].id === root.bindingId)
                return root.sources[i].subjectName
        }
        return ""
    }

    /// 按 id 取订阅源（新建条目时用它抓名称）。
    function sourceById(id) {
        for (let i = 0; i < root.sources.length; i++) {
            if (root.sources[i].id === id)
                return root.sources[i]
        }
        return null
    }

    function fmtIndex(v) {
        return (Math.round(v * 100) / 100).toString()
    }

    /// 关键词是否命中该条目（q 已小写化）；口径同海报墙：标题/原名/中文名/系列名/别名。
    function subjectMatches(item, q) {
        if (!item)
            return false
        function has(v) {
            return String(v === undefined || v === null ? "" : v)
                       .toLowerCase().indexOf(q) >= 0
        }
        return has(item.title) || has(item.name) || has(item.nameCn)
            || has(item.seriesName) || has(item.aliases)
    }

    /// 滚动到指定位置（截图/诊断用）
    function scrollTo(y) {
        flick.contentY = Math.max(0, Math.min(y, flick.contentHeight - flick.height))
    }

    // 桥接层消息 → 状态栏
    Connections {
        target: typeof rss !== "undefined" && rss ? rss : null
        function onMessage(text) { root.statusMessage(text) }
        function onFailed(msg) { root.statusMessage(msg) }
        // 推断出的番名 → 自动填入名称框。suggestSubjectName 有三个调用方（新增表单、
        // 编辑表单、绑定弹窗），信号不带发起方，故三处都写（同一时刻只有一处可见）。
        // editForm 在 Repeater delegate 内部，无订阅时为 undefined，访问会抛异常并中断
        // handler，所以每个目标各自 try 包裹；bindDialog.setName 同理（id 对根作用域不可见）。
        function onTitleSuggested(sourceId, name) {
            try { addForm.setNameOnly(name) } catch (e) { /* 表单还没建 */ }
            try { editForm.setNameOnly(name) } catch (e) { /* delegate 未创建 */ }
            try { bindDialog.setName(name) } catch (e) { /* 同上 */ }
        }
        // 「获取」的预匹配结果 → 弹窗小字；弹窗未打开时写入无副作用，下次打开会清掉。
        function onMatchPreviewed(ok, text) {
            try { bindDialog.setMatchInfo(ok, text) } catch (e) { /* 同上 */ }
        }
    }

    // 切进本页时拉一次 qBittorrent 进度：数据源只在变更时通知，离开期间进度会过期。
    onVisibleChanged: {
        if (visible && typeof rss !== "undefined" && rss)
            rss.refreshTorrents()
    }

    // ---- 下载进度自动刷新 ----
    // 仅在记录面板打开且本页可见时运行，避免在别的页面空耗请求；
    // 刷新异步且内部有重入保护，间隔设短也不会堆积。
    Timer {
        id: progressTimer
        interval: 5000
        repeat: true
        running: root.showDownloads && root.visible
        onTriggered: {
            if (typeof rss !== "undefined" && rss)
                rss.refreshTorrents()
        }
    }
}
