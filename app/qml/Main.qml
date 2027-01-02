pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

// 上下文属性由 Python 注入，qmllint 看不到，整文件关闭 unqualified 告警。
// qmllint disable unqualified
// 按需加载的页面/弹窗取 Loader.item 只推导为 QObject，静态查不到其成员。
// qmllint disable missing-property

// 主窗口：StatusBar 占布局底栏；NavBar 为 overlay，手动定位避免进入布局流。
ApplicationWindow {
    id: window

    // 启动尺寸/位置由 Python 注入，首帧即最终尺寸；缺失时回退安全值，加载后由 _fit_window_to_columns 纠正。
    readonly property var _startupSize:
        (typeof windowStartup !== "undefined" && windowStartup)
        ? windowStartup
        : ({ "width": 1120, "height": 720, "x": -1, "y": -1 })

    width: _startupSize.width
    height: _startupSize.height
    // 位置同样注入；为负 = 拿不到屏幕信息，交给窗口管理器摆放。
    x: _startupSize.x >= 0 ? _startupSize.x : x
    y: _startupSize.y >= 0 ? _startupSize.y : y
    minimumWidth: 900
    minimumHeight: 560
    // 不要改成 true：由 QmlApp.run 设好图标、复核尺寸后再 setVisible(true)。
    visible: false
    title: "Anime Marker"

    // color 只影响窗口自身；background 再铺一层同色底，避免透明滚动条轨道透出浅底。
    color: Theme.windowBg
    background: Rectangle { color: Theme.windowBg }

    // ---- 当前页索引（供外部桥接层读写）----
    property int currentPage: 0

    // 详情页来源页：跨页进详情要恢复 browseStack 与 currentPage；入口统一写本属性。
    property int detailOriginPage: 0

    // ---- 懒加载：页面/弹窗首次用到时才实例化（同步），之后保留不销毁 ----
    property bool _detailPageLoaded: false
    property bool _inProgressPageLoaded: false
    property bool _timelinePageLoaded: false
    property bool _subscriptionPageLoaded: false
    property bool _settingsPageLoaded: false
    property bool _uploadDialogLoaded: false
    property bool _addAnimeDialogLoaded: false
    property bool _deleteDialogLoaded: false
    property bool _matchDialogLoaded: false
    property bool _posterDialogLoaded: false
    property bool _aboutDialogLoaded: false
    property bool _changelogDialogLoaded: false
    property bool _updateDialogLoaded: false

    // 进入详情页的统一入口：按当前页记来源，确保详情页已实例化再载入并跳转。
    function openDetail(subjectId) {
        window.detailOriginPage = window.currentPage
        window._detailPageLoaded = true
        if (detailLoader.item)
            detailLoader.item.load(subjectId)
        browseStack.currentIndex = 1
        window.currentPage = 0
    }

    // ---- 弹窗入口：先置标志让 Loader 同步实例化，再调用 item ----
    function openUploadDialog() {
        window._uploadDialogLoaded = true
        if (uploadDialogLoader.item)
            uploadDialogLoader.item.open()
    }

    function openAddAnimeDialog() {
        window._addAnimeDialogLoaded = true
        if (addAnimeDialogLoader.item)
            addAnimeDialogLoader.item.open()
    }

    function openDeleteDialog(targetId, title) {
        window._deleteDialogLoaded = true
        if (deleteDialogLoader.item)
            deleteDialogLoader.item.ask(targetId, title)
    }

    function openMatchDialog(subjectId, subjectTitle) {
        window._matchDialogLoaded = true
        if (matchDialogLoader.item)
            matchDialogLoader.item.open(subjectId, subjectTitle)
    }

    function openPosterDialog(subjectId, title) {
        window._posterDialogLoaded = true
        if (posterDialogLoader.item)
            posterDialogLoader.item.open(subjectId, title)
    }

    function openAboutDialog() {
        window._aboutDialogLoaded = true
        if (aboutDialogLoader.item)
            aboutDialogLoader.item.open()
    }

    function openChangelogDialog() {
        window._changelogDialogLoaded = true
        if (changelogDialogLoader.item)
            changelogDialogLoader.item.open()
    }

    function openUpdateDialog(tagText) {
        window._updateDialogLoaded = true
        if (updateDialogLoader.item)
            updateDialogLoader.item.open(tagText || "")
    }

    ColumnLayout {
        anchors.fill: parent
        spacing: 0

        // 海报墙与详情页共用 browseStack；跨页进详情须同时改 browseStack.currentIndex 与 window.currentPage。
        // currentPage 不能直接赋给 pageStack.currentIndex，否则会断开绑定。
        // 非当前页由 Loader 按需实例化（active 绑 _xxxLoaded），首帧不建不可见页面。
        StackLayout {
            id: pageStack
            objectName: "pageStack"
            Layout.fillWidth: true
            Layout.fillHeight: true
            currentIndex: window.currentPage

            StackLayout {
                id: browseStack
                objectName: "browseStack"
                currentIndex: 0

                PosterWallPage {
                    id: wallPage
                    objectName: "posterWallPage"   // 诊断/探针用
                    onSubjectClicked: function (subjectId) {
                        window.openDetail(subjectId)
                    }
                    onAddAnimeRequested: window.openAddAnimeDialog()
                }

                Loader {
                    id: detailLoader
                    active: window._detailPageLoaded
                    sourceComponent: DetailPage {
                        id: detailPage
                        objectName: "detailPage"
                        // 删除不可逆，先二次确认。
                        onDeleteRequested: function (subjectId) {
                            window.openDeleteDialog(subjectId,
                                                    detailPage.subject.title || "")
                        }
                    }
                }
            }

            Loader {
                id: inProgressLoader
                active: window._inProgressPageLoaded
                sourceComponent: InProgressPage {
                    id: inProgressPage
                    objectName: "inProgressPage"   // 自动化脚本通过 objectName 找页
                    onSubjectClicked: function (subjectId) {
                        window.openDetail(subjectId)
                    }
                    onStatusMessage: function (text) {
                        statusBar.setMessage(text, 5000)
                    }
                    onPlayEpisode: function (episodeId) {
                        if (typeof player !== "undefined" && player)
                            player.playEpisode(episodeId)
                    }
                    // QML 的 console.log 进不了日志文件，经 Python 记录。
                    onNextEpisodeClicked: function (subjectTitle, subjectId,
                                                    episodeId, hint) {
                        if (typeof player !== "undefined" && player)
                            player.logNextEpisodeClick(subjectTitle, subjectId,
                                                       episodeId, hint)
                    }
                }
            }

            Loader {
                id: timelineLoader
                active: window._timelinePageLoaded
                sourceComponent: TimelinePage {
                    id: timelinePage
                    objectName: "timelinePage"
                    onUploadRequested: window.openUploadDialog()
                    onSubjectClicked: function (subjectId) {
                        if (subjectId <= 0)
                            return
                        window.openDetail(subjectId)
                    }
                    onStatusMessage: function (text) {
                        statusBar.setMessage(text, 5000)
                    }
                }
            }

            Loader {
                id: subscriptionLoader
                active: window._subscriptionPageLoaded
                sourceComponent: SubscriptionPage {
                    id: subscriptionPage
                    objectName: "subscriptionPage"   // 自动化脚本通过 objectName 找页
                    onStatusMessage: function (text) {
                        statusBar.setMessage(text, 5000)
                    }
                    // 跨页进详情同样要记来源页、切 browseStack、再切回外层页。
                    onSubjectClicked: function (subjectId) {
                        if (subjectId <= 0)
                            return
                        window.openDetail(subjectId)
                    }
                }
            }

            Loader {
                id: settingsLoader
                active: window._settingsPageLoaded
                sourceComponent: SettingsPage {
                    id: settingsPage
                    objectName: "settingsPage"
                }
            }
        }

        // ============ 底部状态栏 ============
        StatusBar {
            id: statusBar
            objectName: "statusBar"
            Layout.fillWidth: true
            version: appVersion
            message: "就绪"
            // 有新版本时在「更多」按钮上显示小红点。
            moreHasUpdate: typeof appMenu !== "undefined" && appMenu
                           ? appMenu.hasUpdate : false
            onMoreClicked: moreMenu.open()
        }
    }

    // 切页时按需刷新并激活该页 Loader；页面索引：0=海报墙/详情 1=收藏 2=动态 3=订阅 4=设置。
    onCurrentPageChanged: {
        if (currentPage === 4) {
            const wasLoaded = window._settingsPageLoaded
            window._settingsPageLoaded = true
            // 首次创建时 Component.onCompleted 已加载过，不重复 refresh。
            if (wasLoaded && settingsLoader.item)
                settingsLoader.item.refresh()
            return
        }
        // timeline 不是 Property，直接赋 entries 会断开绑定；须调 reload()。
        if (currentPage === 2) {
            window._timelinePageLoaded = true
            if (timelineLoader.item)
                timelineLoader.item.reload()
            return
        }
        if (currentPage === 3) {
            window._subscriptionPageLoaded = true
            if (typeof rss !== "undefined" && rss)
                rss.reload()
            return
        }
        // 收藏页只失效缓存，不自动联网（拉取仍需用户点「刷新」）。
        if (currentPage === 1) {
            window._inProgressPageLoaded = true
            if (typeof library !== "undefined" && library)
                library.reloadInProgress()
        }
    }

    // 返回海报墙不调 library.reload()：它会重建全部 Repeater 卡片并重新解码封面。
    Connections {
        target: detailLoader.item
        function onBackRequested() {
            browseStack.currentIndex = 0
            window.currentPage = window.detailOriginPage
        }
    }

    // ============ 详情页 → 播放 / 重新匹配 ============
    Connections {
        target: detailLoader.item

        function onPlayEpisode(episodeId) {
            if (typeof player !== "undefined" && player)
                player.playEpisode(episodeId)
        }

        function onRematchRequested(subjectId) {
            var subj = typeof library !== "undefined" && library
                       ? library.subject(subjectId) : null
            window.openMatchDialog(subjectId, subj ? subj.title : "")
        }

        function onPosterRequested(subjectId) {
            var subj = typeof library !== "undefined" && library
                       ? library.subject(subjectId) : null
            window.openPosterDialog(subjectId, subj ? subj.title : "")
        }

        // 标签编辑提示走顶部浮条而非状态栏。
        // action 非空（如 "settings"）时可点击跳转。
        function onStatusMessage(text, warn, action) {
            banner.show(text, warn, action)
        }
    }

    // 标签变更用 reloadTagRows() 刷新，避免 resetTagState() 把用户踢出编辑态。
    Connections {
        target: typeof library !== "undefined" && library ? library : null
        function onTagsChanged(subjectId) {
            const d = detailLoader.item
            if (d && d.subjectId === subjectId)
                d.reloadTagRows()
        }
        // 集数列表变化后重取详情；refreshEpisodes() 保留滚动位置与编辑态。
        function onEpisodesChanged() {
            const d = detailLoader.item
            if (d && d.subjectId > 0)
                d.refreshEpisodes()
        }
        // 自动完结等路径只发 subjectsChanged，这里同步详情页收藏状态。
        function onSubjectsChanged() {
            const d = detailLoader.item
            if (d && d.subjectId > 0)
                d.refreshCollectType()
        }
        // 不能无条件 load()：会滚回顶部并重发 requestCollectType；先比对快照再刷新。
        function onCollectTypeChanged(subjectId) {
            const d = detailLoader.item
            // subjectId=0 为批量变化，刷新当前打开的详情页。
            if (!d || d.subjectId <= 0)
                return
            if (subjectId !== 0 && d.subjectId !== subjectId)
                return
            d.refreshCollectType()
        }
        function onStatusMessage(text) {
            banner.show(text)
        }
        // 手动排名刷新：刷新中常驻顶部提示框，结束后由结论替换。
        function onRankNotice(text) {
            banner.removeKey("rank")
            if (text === "排名刷新中…")
                banner.show(text, false, "", 0, "rank", true)
            else
                banner.show(text)
        }
    }

    // ============ 上传对话框 ============
    Loader {
        id: uploadDialogLoader
        active: window._uploadDialogLoaded
        sourceComponent: UploadDialog {
            id: uploadDialog
            objectName: "uploadDialog"

            // 上传成功后动态页重取，让已传记录带上 bgm 标记。
            onVisibleChanged: {
                if (!visible && window._timelinePageLoaded
                        && timelineLoader.item)
                    timelineLoader.item.reload()
            }
        }
    }

    // ============ 添加动漫对话框 ============
    // 流程：选目录 → scanner.addFolder → subjectAdded 进详情 / failed 窗内报错。
    Loader {
        id: addAnimeDialogLoader
        active: window._addAnimeDialogLoaded
        sourceComponent: AddAnimeDialog {
            id: addAnimeDialog
            objectName: "addAnimeDialog"

            // addFolder 返回结构化结果：ok=开始扫描，exists=已存在，message=失败原因。
            onSubmitted: function (folder, match) {
                if (typeof scanner === "undefined" || !scanner) {
                    addAnimeDialog.onResult(false, "扫描服务不可用")
                    return
                }
                var r = scanner.addFolder(folder, match)
                if (r && r.ok === true)
                    return
                if (r && r.exists === true) {
                    // 「已存在」走主题色提示条，可点击直达该动漫。
                    addAnimeDialog.close()
                    banner.show("「" + (r.name || "该动漫") + "」已在库中 · 点击查看",
                                false, "subject", r.subjectId || 0)
                    return
                }
                addAnimeDialog.onResult(false,
                    (r && r.message) ? r.message : "添加失败")
            }
        }
    }

    // 添加完成走与海报墙点卡片相同的跳转路径。
    Connections {
        target: typeof scanner !== "undefined" && scanner ? scanner : null
        function onSubjectAdded(subjectId) {
            const dlg = addAnimeDialogLoader.item
            if (!dlg || !dlg.visible)
                return                    // 不是本小窗发起的（如全量扫描）
            dlg.close()
            if (subjectId > 0) {
                library.reload()          // 先刷新列表，详情页取到的数据才一致
                window.currentPage = 0
                window.openDetail(subjectId)
                statusBar.setMessage("已添加并打开详情", 5000)
            } else {
                statusBar.setMessage("未能添加该目录（详见日志）", 5000)
            }
        }
        function onFailed(msg) {
            const dlg = addAnimeDialogLoader.item
            if (dlg && dlg.visible)
                dlg.onResult(false, msg || "添加失败")
        }
        // 网络匹配失败时琥珀色提示；条目已入库为待确认，非致命错误。
        function onMatchFailed(name, reason) {
            if (scanner.manual)
                banner.show("匹配失败：" + reason + "（已加入待确认）", true)
        }
    }

    // ============ 删除确认对话框 ============
    // 不可逆操作须二次确认；确认后只删库记录（磁盘文件不动）。
    Loader {
        id: deleteDialogLoader
        active: window._deleteDialogLoaded
        sourceComponent: ConfirmDialog {
            id: deleteDialog
            objectName: "deleteDialog"
            danger: true
            acceptText: "删除"

            onConfirmed: function (subjectId) {
                if (typeof library === "undefined" || !library) {
                    statusBar.setMessage("媒体库不可用，删除失败", 5000)
                    return
                }
                var r = library.deleteSubject(subjectId)
                if (!r || r.ok !== true) {
                    statusBar.setMessage((r && r.message) ? r.message : "删除失败",
                                         6000)
                    return
                }
                // 退出详情页：先切回海报墙，再回到进来时的外层页。
                const d = detailLoader.item
                if (d)
                    d.load(0)
                browseStack.currentIndex = 0
                window.currentPage = window.detailOriginPage
                // 成功用主题色提示，红色只留给失败。
                banner.show(r.message || "已删除", false)
            }

            onCancelled: {
            }
        }
    }

    // ============ 手动匹配对话框 ============
    Loader {
        id: matchDialogLoader
        active: window._matchDialogLoaded
        sourceComponent: MatchDialog {
            id: matchDialog
            objectName: "matchDialog"

            onApplied: function (subjectId) {
                const d = detailLoader.item
                if (d)
                    d.load(subjectId)
                library.reload()
                statusBar.setMessage("已手动指定 Bangumi 条目", 5000)
            }
        }
    }

    // ============ 更换海报对话框 ============
    Loader {
        id: posterDialogLoader
        active: window._posterDialogLoaded
        sourceComponent: PosterDialog {
            id: posterDialog
            objectName: "posterDialog"

            // 更换/恢复成功后详情页重取；海报墙靠 subjectsChanged 自动刷新。
            onApplied: function (subjectId, message) {
                const d = detailLoader.item
                if (d && d.subjectId === subjectId)
                    d.load(subjectId)
                statusBar.setMessage(message, 5000)
            }

            // 小窗打开期间详情页封面可能被改；关窗时按 subjectId 决定是否重取。
            onVisibleChanged: {
                const d = detailLoader.item
                if (!visible && d && d.subjectId === subjectId && subjectId > 0)
                    d.load(subjectId)
            }
        }
    }

    // ============ 状态栏「更多」菜单 ============
    // 面板贴右下角弹出并捕获外部点击，因此面板与遮罩 MouseArea 须在同一组件。
    MoreMenu {
        id: moreMenu
        objectName: "moreMenu"
        anchors.fill: parent
        z: 90
        // 面板下沿位于状态栏上方。
        bottomOffset: statusBar.height + Theme.spacingMd
        // 三个状态均来自 AppMenuBridge。
        hasUpdate: typeof appMenu !== "undefined" && appMenu
                   ? appMenu.hasUpdate : false
        latestTag: typeof appMenu !== "undefined" && appMenu
                   ? appMenu.latestTag : ""
        checking: typeof appMenu !== "undefined" && appMenu
                  ? appMenu.checking : false

        onTriggered: function (action) {
            // 上下文属性在独立预览时不存在，先判空。
            if (typeof appMenu === "undefined" || !appMenu) return
            if (action === "update") {
                // 先开小窗再查询，结果统一在小窗回显。
                window.openUpdateDialog("")
                appMenu.checkUpdate()
            }
            else if (action === "logs")   appMenu.openLogsDir()
            else if (action === "help")   appMenu.openHelp()
            else if (action === "about")  window.openAboutDialog()
            else if (action === "issues") appMenu.openIssues()
        }
    }

    Loader {
        id: aboutDialogLoader
        active: window._aboutDialogLoaded
        sourceComponent: AboutDialog {
            id: aboutDialog
            objectName: "aboutDialog"
            version: appVersion
            changelog: typeof appChangelog !== "undefined" && appChangelog
                       ? appChangelog : []
            onHistoryRequested: window.openChangelogDialog()
        }
    }

    // 更新日志小窗（与「关于」小窗同源）
    Loader {
        id: changelogDialogLoader
        active: window._changelogDialogLoaded
        sourceComponent: ChangelogDialog {
            id: changelogDialog
            objectName: "changelogDialog"
            history: typeof appChangelogHistory !== "undefined" && appChangelogHistory
                     ? appChangelogHistory : []
        }
    }

    // 应用内更新小窗
    Loader {
        id: updateDialogLoader
        active: window._updateDialogLoaded
        sourceComponent: UpdateDialog {
            id: updateDialog
            objectName: "updateDialog"
        }
    }

    // 检查更新的结果 → 状态栏 / 更新小窗。只有手动那次会来消息（自动静默）。
    Connections {
        target: typeof appMenu !== "undefined" && appMenu ? appMenu : null

        function onStatusMessage(text) {
            statusBar.setMessage(text, 6000)
        }

        function onAlertMessage(text) {
            banner.show(text, true)
        }

        function onUpdatePrompt(tag) {
            window.openUpdateDialog(tag)
        }
    }

    // ============ 播放 / 监控 → 状态栏 ============
    Connections {
        target: typeof player !== "undefined" && player ? player : null

        function onMessage(text) {
            statusBar.setMessage(text, 6000)
        }

        function onFailed(msg) {
            statusBar.setMessage("播放失败：" + msg, 8000)
        }

        function onWatched(episodeId) {
            // 自动标记成功后刷新详情页集数列表（打勾状态）。
            const d = detailLoader.item
            if (d && d.subjectId > 0)
                d.load(d.subjectId)
            // 动态页数据源不是 Property，必须调 reload()；未加载过则建页时会现取。
            if (window._timelinePageLoaded && timelineLoader.item)
                timelineLoader.item.reload()
        }

        function onProgressChanged(episodeId, progress) {
            // 播放中状态栏用 playEpisode 时缓存的字段（每 3 秒调用一次，不能现查库）。
            if (progress <= 0)
                return
            var parts = []
            if (typeof player !== "undefined" && player) {
                if (player.playingSubjectName !== "")
                    parts.push(player.playingSubjectName)
                if (player.playingEpisodeLabel !== "")
                    parts.push(player.playingEpisodeLabel)
                if (player.playingTitle !== ""
                        && player.playingTitle !== player.playingSubjectName)
                    parts.push(player.playingTitle)
            }
            var head = parts.join(" · ")
            statusBar.setMessage(
                head === ""
                    ? ("播放中 " + Math.round(progress * 100) + "%")
                    : (head + " — " + Math.round(progress * 100) + "%"))
        }
    }

    // 后侧键返回上层：详情回来源页 / 海报墙退出搜索或先收面板。
    // z:-1 必须保留：铺满全窗的 MouseArea 否则会让下层 cursorShape 失效。
    MouseArea {
        anchors.fill: parent
        z: -1
        acceptedButtons: Qt.BackButton

        readonly property bool onDetail: window.currentPage === 0
                                        && browseStack.currentIndex === 1
        readonly property bool onWallSearch: window.currentPage === 0
                                             && browseStack.currentIndex === 0
                                             && wallPage.searchActive

        // 只在确实可返回时拦截；必须带 currentPage === 0，否则隐藏的 browseStack 残留索引会误触发。
        enabled: onDetail || onWallSearch

        onClicked: {
            if (onDetail) {
                // 不调 library.reload()，避免重建全部卡片
                browseStack.currentIndex = 0
                window.currentPage = window.detailOriginPage
            } else if (wallPage.filterOpen || wallPage.sortOpen) {
                // 面板开着先收面板，不能顺手清搜索词。
                wallPage.closeFilterPanel()
            } else {
                wallPage.clearSearch()
            }
        }
    }

    // ============ 悬浮胶囊导航（overlay）============
    NavBar {
        id: nav
        objectName: "navBar"

        // 手动定位不占布局；补偿 _shadowPad 使胶囊距状态栏顶恰好 navBottomMargin。
        // 基准用 pageStack.height（底部状态栏占 28px）。
        readonly property int _pad: 12
        x: Math.round((window.width - width) / 2)
        y: Math.round(pageStack.height - height - Theme.navBottomMargin + _pad)

        currentIndex: window.currentPage
        onItemClicked: function (index) {
            window.currentPage = index
        }

        // 主动播放淡入；不能用 opacity:0 + onCompleted 赋值，否则窗口未显示时绑定被破坏会停在 0。
        NumberAnimation on opacity {
            from: 0
            to: 1
            duration: Theme.durSlow
            easing.type: Easing.OutCubic
            running: true
        }
    }

    // 导航栏保持在最上层。
    onWidthChanged: nav.z = 100
    Component.onCompleted: nav.z = 100

    // ============ 扫描 → 状态栏 ============
    // 状态栏承载过程进度/日志；顶部提示条只放带颜色分级的结论。
    Connections {
        target: typeof scanner !== "undefined" && scanner ? scanner : null

        function onProgressChanged(current, total) {
            statusBar.setProgress(current, total)
        }

        // 过程日志进状态栏，结论性日志由 banner 拦截。
        function onLogMessage(msg) {
            statusBar.setMessage(msg)
        }

        function onFinished(matched, pending) {
            // 结论由 banner 播报，这里只收进度条；详情页正打开时重取。
            statusBar.stopProgress()
            const d = detailLoader.item
            if (d && d.subjectId > 0
                    && window.currentPage === 0
                    && browseStack.currentIndex === 1)
                d.load(d.subjectId)
        }

        function onFailed(msg) {
            // 失败结论归 banner，这里只收进度条。
            statusBar.stopProgress()
        }
    }

    // ============ 设置页消息 → 状态栏 ============
    Connections {
        target: settingsLoader.item
        function onStatusMessage(text) {
            statusBar.setMessage(text, 5000)
        }
    }

    // ============ 在看列表拉取 → 状态栏（失败时另弹顶部提示框）============
    Connections {
        target: typeof inprogress !== "undefined" && inprogress ? inprogress : null

        function onMessage(text) {
            statusBar.setMessage(text, 5000)
        }

        // 手动刷新结论走顶部提示框；过程进度只进状态栏。
        function onNotice(text) {
            banner.show(text)
        }

        // 只有手动刷新才会发 failed（自动刷新静默）。
        function onFailed(msg) {
            statusBar.setMessage("在看列表：" + msg, 8000)
            banner.show("在看列表：" + msg, true)
        }

        // 自动补传失败时在状态栏给出原因，常驻直到下一条状态消息覆盖，避免用户没及时看到。
        function onUploadFailed(text) {
            statusBar.setMessage(text)
        }
    }

    // ---- 对外接口（供 Python 桥接层调用）----
    // 切换到底部导航第 index 页（0~4）。
    function gotoPage(index) {
        window.currentPage = index
    }

    // 应用主题（Python 经此转发到 Theme 单例）；posterWidth 为 0 或未传时不改宽度。
    function applyTheme(isDark, accentColor, posterWidth) {
        Theme.dark = isDark
        if (accentColor && accentColor.length > 0)
            Theme.applyAccent(accentColor)
        if (posterWidth && posterWidth > 0)
            Theme.posterWidth = posterWidth
    }

    // 读取当前主题状态（供桥接层回写配置）。
    function currentTheme() {
        return { "dark": Theme.dark, "accent": String(Theme.accentSource) }
    }

    // 诊断用：直接设置状态栏进度与日志。
    function debugSetProgress(current, total, message) {
        statusBar.setProgress(current, total)
        if (message !== undefined)
            statusBar.setMessage(message)
    }

    // 诊断用：滚动设置页到指定位置（设置页未加载时先激活）。
    function debugScrollSettings(y) {
        window._settingsPageLoaded = true
        if (settingsLoader.item)
            settingsLoader.item.scrollTo(y)
    }

    // 诊断用：按控件 id 设置设置页的值。
    function debugSetField(fieldId, value) {
        window._settingsPageLoaded = true
        return settingsLoader.item ? settingsLoader.item.debugSet(fieldId, value)
                                   : false
    }

    // 诊断用：触发表单保存，返回是否成功。
    function debugSaveSettings() {
        window._settingsPageLoaded = true
        return settingsLoader.item ? settingsLoader.item.save() : false
    }

    // 诊断用：滚动海报墙到指定位置。
    function debugScrollWall(y) {
        wallPage.scrollTo(y)
    }

    // 诊断用：给海报墙搜索框填关键词，返回命中条数。
    function debugSearchWall(text) {
        wallPage.searchText = text
        return wallPage.matchCount
    }

    // 诊断用：打开指定条目的详情页（未加载时先激活）。
    function debugOpenDetail(subjectId) {
        window.openDetail(subjectId)
        return detailLoader.item ? detailLoader.item.subjectId : 0
    }

    // 诊断用：打开更换海报小窗。
    function debugOpenPosterDialog(subjectId, title) {
        window.openPosterDialog(subjectId, title || "")
        return posterDialogLoader.item ? posterDialogLoader.item.visible : false
    }

    // 诊断用：导出设置页的行布局几何。
    function debugSettings() {
        window._settingsPageLoaded = true
        const page = settingsLoader.item
        if (!page)
            return { "settingsPageHeight": 0, "widths": [],
                     "rowCount": 0, "rows": [] }
        var rows = []
        function findRows(item, depth) {
            if (depth > 8 || !item || !item.children)
                return
            for (let i = 0; i < item.children.length; i++) {
                const c = item.children[i]
                const tn = c.toString()
                if (tn.indexOf("FormRow") >= 0) {
                    rows.push({
                        "label": c.label,
                        "y": Math.round(c.y),
                        "w": Math.round(c.width),
                        "h": Math.round(c.height)
                    })
                }
                findRows(c, depth + 1)
            }
        }
        findRows(page, 0)
        // 导出 ColumnLayout 宽度链，便于定位宽度在哪一层断掉。
        var widths = []
        function findColumns(item, depth) {
            if (depth > 6 || !item || !item.children)
                return
            for (let i = 0; i < item.children.length; i++) {
                const c = item.children[i]
                const tn = c.toString()
                if (tn.indexOf("ColumnLayout") === 0 || tn.indexOf("QQuickFlickable") === 0) {
                    widths.push({
                        "type": tn.indexOf("Flickable") === 0 ? "Flickable" : "ColumnLayout",
                        "w": isNaN(c.width) ? -1 : Math.round(c.width),
                        "implicitW": isNaN(c.implicitWidth) ? -1 : Math.round(c.implicitWidth)
                    })
                }
                findColumns(c, depth + 1)
            }
        }
        findColumns(page, 0)
        return {
            "settingsPageHeight": Math.round(page.height),
            "widths": widths,
            "rowCount": rows.length,
            "rows": rows
        }
    }

    // 诊断用：导出海报墙 Flow 的几何数据。
    function debugWall() {
        var out = []
        var kids = wallPage.children
        function findFlow(item) {
            if (!item || !item.children)
                return null
            for (let i = 0; i < item.children.length; i++) {
                const c = item.children[i]
                if (c.toString().indexOf("QQuickFlow") === 0)
                    return c
                const r = findFlow(c)
                if (r)
                    return r
            }
            return null
        }
        var flow = findFlow(wallPage)
        if (!flow)
            return { "error": "Flow not found" }
        var cards = []
        for (let j = 0; j < flow.children.length; j++) {
            const cd = flow.children[j]
            if (cd.width === undefined)
                continue
            cards.push({ "x": Math.round(cd.x), "y": Math.round(cd.y),
                         "w": Math.round(cd.width), "h": Math.round(cd.height) })
        }
        return {
            "flowWidth": Math.round(flow.width),
            "flowHeight": Math.round(flow.height),
            "flowImplicitHeight": Math.round(flow.implicitHeight),
            "spacing": Theme.posterSpacing,
            "cards": cards
        }
    }

    // 诊断用：导出 Theme 的关键派生色。
    function debugTheme() {
        return {
            "dark": Theme.dark,
            "accent": String(Theme.accent),
            "accentSoft": String(Theme.accentSoft),
            "accentText": String(Theme.accentText),
            "accentHover": String(Theme.accentHover),
            "hoverFill": String(Theme.hoverFill),
            "surfaceBg": String(Theme.surfaceBg),
            "windowBg": String(Theme.windowBg),
            "textPrimary": String(Theme.textPrimary),
            "accentIsLight": Theme.isLight(Theme.accentSource)
        }
    }

    // ---- 主题改动持久化 ----
    // 写入必须由用户操作触发；用 Theme.onDarkChanged 会在启动 applyTheme() 赋值时覆盖配置。
    Connections {
        target: settingsLoader.item

        function onAccentPicked(value) {
            window.persistTheme()
        }

        function onThemeModePicked(isDark) {
            window.persistTheme()
        }
    }

    function persistTheme() {
        if (typeof themeBridge === "undefined" || !themeBridge)
            return
        themeBridge.saveThemeMode(Theme.dark ? "dark" : "light")
        themeBridge.saveAccent(String(Theme.accentSource))
    }

    // ---- 设置页状态提示（顶部浮条）----
    Connections {
        target: settingsLoader.item
        function onStatusMessage(text) {
            banner.show(text)
        }
    }

    // ============ 顶部提示条（可叠加多层）============
    // 用列表堆叠（单浮层会被连续提示覆盖）；只放结论，过程日志归状态栏。
    Item {
        id: banner
        objectName: "banner"             // 诊断/探针用（读 messages 验文案）

        // 每条消息：{ text, warn, action, subjectId, key, sticky }
        property var messages: []

        // 是否存在会过期的消息；全为常驻条时停止结算计时器。
        readonly property bool hasExpiring: {
            for (let i = 0; i < messages.length; i++)
                if (messages[i].sticky !== true)
                    return true
            return false
        }

        readonly property int _itemH: 38
        readonly property int _gap: 8
        readonly property int _topMargin: 14
        // 最多同时显示条数，超出时挤掉最旧的。
        readonly property int _maxItems: 3
        // 所有提示统一停留 5 秒，避免遮挡后续提示。
        readonly property int _infoLife: 5000
        readonly property int _warnLife: 5000

        // 用最长消息粗估宽度，避免依赖 Text 是否已实例化。
        readonly property int _width: {
            var maxLen = 1
            for (let i = 0; i < messages.length; i++)
                maxLen = Math.max(maxLen, messages[i].text.length)
            return Math.min(window.width - 48,
                            maxLen * Theme.fontMd + Theme.spacingXl * 2)
        }

        width: _width
        height: Math.max(0, messages.length * _itemH
                         + Math.max(0, messages.length - 1) * _gap)
        x: Math.round((window.width - width) / 2)
        y: _topMargin
        z: 200

        // 追加一条提示到列表尾部：key 非空先移除同 key 旧条，sticky 为常驻。
        // warn 为琥珀色；action 支持 "settings" 跳设置页 / "subject" 跳详情。
        function show(text, warn, action, subjectId, key, sticky) {
            // 去掉代理诊断后缀，避免撑宽浮条。
            text = String(text).replace(/\s*——\s*已走(?:系统)?代理\s+\S+/g, "")
            var msgKey = key ? String(key) : ""
            var list = banner.messages.slice()   // var 属性要整体赋值才会通知
            if (msgKey !== "") {
                const filtered = []
                for (let i = 0; i < list.length; i++)
                    if (list[i].key !== msgKey)
                        filtered.push(list[i])
                list = filtered
            }
            var isSticky = sticky === true
            list.push({
                "text": text,
                "warn": warn === true,
                "action": (action === "settings" || action === "subject")
                          ? action : "",
                "subjectId": (action === "subject") ? (subjectId || 0) : 0,
                "key": msgKey,
                "sticky": isSticky,
                // 剩余存活时间（毫秒）；常驻条不参与倒计时。
                "life": isSticky ? 0
                                 : ((warn === true) ? banner._warnLife : banner._infoLife)
            })
            // 超过上限时丢掉最旧的（常驻条最后再考虑丢）。
            while (list.length > banner._maxItems) {
                let drop = -1
                for (let j = 0; j < list.length; j++)
                    if (list[j].sticky !== true) {
                        drop = j
                        break
                    }
                if (drop < 0)
                    break
                list.splice(drop, 1)
            }
            banner.messages = list
        }

        // 移除指定 key 的提示。
        function removeKey(key) {
            if (!key)
                return
            var list = banner.messages.slice()
            var kept = []
            for (let i = 0; i < list.length; i++)
                if (list[i].key !== key)
                    kept.push(list[i])
            if (kept.length !== list.length)
                banner.messages = kept
        }

        // 清空全部提示。
        function clear() {
            banner.messages = []
        }

        // 移除指定下标的一条（越界忽略）。
        function removeAt(index) {
            var list = banner.messages.slice()
            if (index < 0 || index >= list.length)
                return
            list.splice(index, 1)
            banner.messages = list
        }

        // 执行某条的 action（"settings" / "subject"）。
        function runAction(msg) {
            if (!msg || msg.action === "")
                return
            if (msg.action === "settings") {
                window.gotoPage(4)
                // 不止切页，还要滚动到对应开关并高亮。
                if (settingsLoader.item)
                    settingsLoader.item.revealField("epAlignOrderBox")
            } else if (msg.action === "subject" && msg.subjectId > 0) {
                // 与海报墙进详情相同的跳转路径；来源页固定回海报墙。
                window.currentPage = 0
                window.openDetail(msg.subjectId)
            }
        }

        Column {
            anchors.fill: parent
            spacing: banner._gap

            Repeater {
                id: messageRepeater
                model: banner.messages

                delegate: Rectangle {
                    id: row
                    required property var modelData
                    required property int index

                    width: rowText.implicitWidth + Theme.spacingXl * 2
                    height: banner._itemH
                    radius: Theme.radiusSm
                    // 警告底色单独定义：Theme.warningColor 作底偏暗。
                    color: row.modelData.warn
                           ? (Theme.dark ? "#3A2E12" : "#FFF4D6")
                           : Theme.accentSoft
                    border.width: Theme.lineThin
                    border.color: row.modelData.warn
                                  ? (Theme.dark ? "#8A6D1F" : "#E0B84C")
                                  : Theme.accent

                    x: Math.round((banner.width - width) / 2)

                    opacity: 1
                    transform: Translate {
                        y: 0
                        Behavior on y {
                            NumberAnimation { duration: Theme.durNormal
                                              easing.type: Easing.OutCubic }
                        }
                    }

                    Text {
                        id: rowText
                        anchors.centerIn: parent
                        text: row.modelData.text
                        color: row.modelData.warn
                               ? (Theme.dark ? "#F0D48A" : "#7A5B08")
                               : Theme.accent
                        font.pixelSize: Theme.fontMd
                    }

                    MouseArea {
                        anchors.fill: parent
                        // 只在带 action 时接管点击，否则不挡下层。
                        enabled: row.modelData.action !== ""
                        cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                        onClicked: {
                            banner.runAction(row.modelData)
                            banner.removeAt(row.index)
                        }
                    }
                }
            }
        }

        // 按各自 life 倒计时退场；常驻条不参与。
        Timer {
            id: bannerTimer
            interval: 500                     // 每 0.5 秒结算一次
            repeat: true
            running: banner.messages.length > 0 && banner.hasExpiring
            onTriggered: {
                var list = banner.messages.slice()
                var kept = []
                for (let i = 0; i < list.length; i++) {
                    const m = list[i]
                    if (m.sticky === true) {
                        kept.push(m)
                        continue
                    }
                    // 拷贝一份再改（var 数组里的对象就地改不发通知）。
                    kept.push({
                        "text": m.text, "warn": m.warn,
                        "action": m.action, "subjectId": m.subjectId,
                        "key": m.key || "", "sticky": false,
                        "life": m.life - bannerTimer.interval
                    })
                }
                // 全部过期就清空（避免留下 life 为负的死项）。
                var alive = []
                for (let j = 0; j < kept.length; j++)
                    if (kept[j].sticky === true || kept[j].life > 0)
                        alive.push(kept[j])
                banner.messages = alive
            }
        }
    }



    // ---- 扫描开始 / 结果播报 ----
    Connections {
        target: typeof scanner !== "undefined" && scanner ? scanner : null

        function onRunningChanged() {
            if (scanner.running && scanner.manual)
                banner.show("开始扫描…")
        }

        // 有意留空：过程日志归状态栏，顶部提示条只播结论。
        function onLogMessage(msg) {
        }

        // 文案由 ScannerBridge.resultSummary 拼好，这里不重拼；
        // 自动扫描只写日志与状态栏，不弹提示条。
        function onFinished(matched, pending) {
            if (scanner.manual && scanner.resultSummary !== "")
                banner.show(scanner.resultSummary)
            library.reload()
        }

        function onFailed(msg) {
            if (scanner.manual)
                banner.show("扫描失败：" + msg)
        }
    }
}
