pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

// library / scanner / player / appMenu / appVersion 等是 Python 注入的上下文属性，
// 静态检查看不到它们，整文件关闭 unqualified 告警。
// qmllint disable unqualified

// 应用主窗口。
// StatusBar 是真正底栏（进布局，顶掉 28px）；NavBar 是 overlay（浮在内容上，不挤压内容）。
// 导航栏不用 anchors.bottom 而手动算 x/y，才不进入布局流。
ApplicationWindow {
    id: window

    // 初始尺寸与位置由 Python 在 QML 加载前注入（windowStartup），首帧即最终尺寸；
    // 注入缺失时回退到安全值，_fit_window_to_columns() 加载后仍会纠正。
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

    // color 只影响 window 自身，contentItem 仍可能带浅底（透明滚动条轨道会透出），
    // 故 background 再铺一层同色底。
    color: Theme.windowBg
    background: Rectangle { color: Theme.windowBg }

    // ---- 当前页索引（供外部桥接层读写）----
    property int currentPage: 0

    // 详情页的「来源页」：退出时退回这里。详情在内层 browseStack 第 1 格，
    // 而收藏/动态/订阅是外层 pageStack 的平级页，返回要恢复两处位置；
    // 入口统一写 detailOriginPage = window.currentPage，新增入口不用改返回逻辑。
    property int detailOriginPage: 0

    ColumnLayout {
        anchors.fill: parent
        spacing: 0

        // ============ 内容区 ============
        // 海报墙与详情页共用一层子栈：详情不是独立一级导航页。
        // 从动态/收藏/订阅进详情要同时改两处：browseStack.currentIndex = 1 与
        // window.currentPage = 0（只改内层看不见）；赋值给 currentPage 而非
        // pageStack.currentIndex，后者是绑定，直接赋值会永久断开。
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
                        window.detailOriginPage = window.currentPage    // 记住来源页
                        detailPage.load(subjectId)
                        browseStack.currentIndex = 1
                    }
                    // 右下角「添加动漫」悬浮按钮 → 打开小窗
                    onAddAnimeRequested: addAnimeDialog.open()
                }

                DetailPage {
                    id: detailPage
                    objectName: "detailPage"
                    // 「删除」→ 先弹确认框（不可逆操作，必须二次确认）
                    onDeleteRequested: function (subjectId) {
                        deleteDialog.ask(subjectId,
                                         detailPage.subject.title || "")
                    }
                }
            }

            InProgressPage {
                id: inProgressPage
                // 与相邻页一致给 objectName，自动化脚本才找得到这一页
                objectName: "inProgressPage"
                // 在看页「详情」按钮 / 整行点击 → 复用海报墙的详情页
                onSubjectClicked: function (subjectId) {
                    window.detailOriginPage = window.currentPage    // 必须在切页**之前**记
                    detailPage.load(subjectId)
                    browseStack.currentIndex = 1
                    // **必须同时把外层栈切到 browseStack**
                    window.currentPage = 0
                }
                // 未入库的行点不出详情 —— 由页面发提示
                onStatusMessage: function (text) {
                    statusBar.setMessage(text, 5000)
                }
                // 「下一集」→ 交给播放器（与详情页同一条路径）
                onPlayEpisode: function (episodeId) {
                    if (typeof player !== "undefined" && player)
                        player.playEpisode(episodeId)
                }
                // 必须经 Python 记日志：QML 的 console.log 进不了日志文件。
                onNextEpisodeClicked: function (subjectTitle, subjectId,
                                                episodeId, hint) {
                    if (typeof player !== "undefined" && player)
                        player.logNextEpisodeClick(subjectTitle, subjectId,
                                                   episodeId, hint)
                }
            }

            TimelinePage {
                id: timelinePage
                objectName: "timelinePage"
                // 「上传」→ 打开补传小窗（见 UploadDialog.qml）
                onUploadRequested: uploadDialog.open()
                onSubjectClicked: function (subjectId) {
                    if (subjectId <= 0)
                        return
                    window.detailOriginPage = window.currentPage    // 必须在切页**之前**记
                    detailPage.load(subjectId)
                    browseStack.currentIndex = 1
                    // **必须同时把外层栈切到 browseStack**
                    window.currentPage = 0
                }
                // 未入库的行点不出详情 —— 由页面发提示（"未入库，无法打开详情"）
                onStatusMessage: function (text) {
                    statusBar.setMessage(text, 5000)
                }
            }

            SubscriptionPage {
                id: subscriptionPage
                // 与相邻各页一致：给个 objectName，自动化脚本才找得到这一页
                objectName: "subscriptionPage"
                onStatusMessage: function (text) {
                    statusBar.setMessage(text, 5000)
                }
                // 订阅卡片点「→ 动漫名」进详情页：复用 inProgressPage / timelinePage 那套跳转
                // （记来源页 → load → 切 browseStack → 切外层栈，只改一个会停在订阅页）。
                onSubjectClicked: function (subjectId) {
                    if (subjectId <= 0)
                        return
                    window.detailOriginPage = window.currentPage    // 必须在切页**之前**记
                    detailPage.load(subjectId)
                    browseStack.currentIndex = 1
                    window.currentPage = 0
                }
            }

            SettingsPage     { id: settingsPage; objectName: "settingsPage" }
        }

        // ============ 底部状态栏（真正占布局）============
        StatusBar {
            id: statusBar
            objectName: "statusBar"
            Layout.fillWidth: true
            version: appVersion
            message: "就绪"
            // 有新版本时「更多」按钮上点个小圆点（见 AppMenuBridge 的说明）
            moreHasUpdate: typeof appMenu !== "undefined" && appMenu
                           ? appMenu.hasUpdate : false
            onMoreClicked: moreMenu.open()
        }
    }

    // 切页时按需刷新。
    // 页面索引：0=海报墙/详情 1=收藏 2=动态 3=订阅 4=设置。
    // 跨上下文调用都做存在性判断：上下文属性在单独加载本文件时不存在，
    // 直接调用会抛 TypeError 并中断后续逻辑。
    onCurrentPageChanged: {
        // 设置页：重新读取配置（避免外部改动后显示旧值）
        if (currentPage === 4) {
            settingsPage.refresh()
            return
        }
        // 动态页：timeline 不是 Property 不会自动通知，每次进入重取；
        // 必须调 timelinePage.reload()，直接赋值 entries 会断开绑定。
        if (currentPage === 2) {
            timelinePage.reload()
            return
        }
        // 订阅页：刷新订阅源列表（可能在别处改动过）
        if (currentPage === 3) {
            if (typeof rss !== "undefined" && rss)
                rss.reload()
            return
        }
        // 收藏页：只刷新缓存状态，不自动联网（拉取仍需用户点「刷新」）。
        if (currentPage === 1) {
            if (typeof library !== "undefined" && library)
                library.reloadInProgress()
        }
    }

    // 详情页返回海报墙：不能调 library.reload()——它会把缓存标脏并触发
    // Repeater 重建全部卡片（上百条时封面重新解码，卡顿 1~2 秒）；
    // 详情页操作不改海报墙所需字段，直接切回即可。
    Connections {
        target: detailPage
        function onBackRequested() {
            browseStack.currentIndex = 0
            window.currentPage = window.detailOriginPage   // 回到当初进来的那一页
        }
    }

    // ============ 详情页 → 播放 / 重新匹配 ============
    Connections {
        target: detailPage

        function onPlayEpisode(episodeId) {
            if (typeof player !== "undefined" && player)
                player.playEpisode(episodeId)
        }

        function onRematchRequested(subjectId) {
            var subj = typeof library !== "undefined" && library
                       ? library.subject(subjectId) : null
            matchDialog.open(subjectId, subj ? subj.title : "")
        }

        function onPosterRequested(subjectId) {
            var subj = typeof library !== "undefined" && library
                       ? library.subject(subjectId) : null
            posterDialog.open(subjectId, subj ? subj.title : "")
        }

        // 标签编辑提示走顶部浮条而非状态栏（状态栏字小色淡看不到）；
        // action 非空（如 "settings"）时可点击跳转（见 banner.show）。
        function onStatusMessage(text, warn, action) {
            banner.show(text, warn, action)
        }
    }

    // 标签在别处变更 → 刷新详情页数据。必须用 reloadTagRows() 而非
    // resetTagState()，否则每次写库触发 tagsChanged 都会把用户踢出编辑态。
    Connections {
        target: typeof library !== "undefined" && library ? library : null
        function onTagsChanged(subjectId) {
            if (detailPage.subjectId === subjectId)
                detailPage.reloadTagRows()
        }
        // 集数列表变了（扫描写入新集）→ 详情页重取。library.episodes(sid) 是
        // 普通 Slot 无依赖追踪，不接这个信号已打开的详情页会一直显示旧集数；
        // refreshEpisodes() 只重取集数与统计，不回滚滚动位置、不清编辑态。
        function onEpisodesChanged() {
            if (detailPage.subjectId > 0)
                detailPage.refreshEpisodes()
        }
        // 收藏状态被别处改了 → 详情页选择器跟上。自动完结走 ProgressMonitor 写库 →
        // library.reload() 只发 subjectsChanged、不发 collectTypeChanged，故挂这里。
        // 值没变时 refreshCollectType() 直接返回，开销仅一次查缓存。
        function onSubjectsChanged() {
            if (detailPage.subjectId > 0)
                detailPage.refreshCollectType()
        }
        // 收藏状态可能变了 → 解锁 collectBusy、清乐观值，值确实变了才 reload。
        // 不能无条件 reload：load() 会把集数列表滚回顶部，而后端在「点的就是当前状态 /
        // 写失败 / 回查一致」时也会发这个信号，会把用户滚动位置冲掉。
        // 比较 detailPage.subject 快照与库中现值；先清 collectPending 再比，
        // 才能让写入成功这一步得出「已一致、无需 reload」。
        function onCollectTypeChanged(subjectId) {
            // subjectId=0 是批量变化（整批收藏同步），刷新当前打开的详情页；
            // 单条变化只处理匹配的那条。
            if (detailPage.subjectId <= 0)
                return
            if (subjectId !== 0 && detailPage.subjectId !== subjectId)
                return
            // 走轻量路径（只换 collectType 字段，不滚回顶部）；
            // 早期调 load() 会冲掉滚动位置并重发 requestCollectType。
            detailPage.refreshCollectType()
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

    // ============ 上传对话框（本地观看记录 → Bangumi）============
    UploadDialog {
        id: uploadDialog

        // 上传成功后动态页要重取（传过的集会从「仅本地」变成带 bgm 标记）
        onVisibleChanged: {
            if (!visible)
                timelinePage.reload()
        }
    }

    // ============ 添加动漫对话框 ============
    // 流程：选目录 → scanner.addFolder(path, match) → 后端单目录扫描 →
    // subjectAdded 关窗进详情 / failed 窗内红字。
    AddAnimeDialog {
        id: addAnimeDialog

        // 后端返回结构化结果（见 ScannerBridge.addFolder）：
        //   ok=true → 已在扫描，等 subjectAdded；exists=true → 已存在；
        //   message → 其它失败，窗内红字。
        onSubmitted: function (folder, match) {
            if (typeof scanner === "undefined" || !scanner) {
                addAnimeDialog.onResult(false, "扫描服务不可用")
                return
            }
            var r = scanner.addFolder(folder, match)
            if (r && r.ok === true)
                return
            if (r && r.exists === true) {
                // 「已存在」不是错误：主题色提示条 + action="subject" 可直达该动漫。
                addAnimeDialog.close()
                banner.show("「" + (r.name || "该动漫") + "」已在库中 · 点击查看",
                            false, "subject", r.subjectId || 0)
                return
            }
            addAnimeDialog.onResult(false,
                (r && r.message) ? r.message : "添加失败")
        }
    }

    // 「添加动漫」完成 → 关窗并进详情页。与海报墙点卡片同一条路径
    // （内层 browseStack = 1 + 外层 currentPage = 0，见文件头两层栈说明）。
    Connections {
        target: typeof scanner !== "undefined" && scanner ? scanner : null
        function onSubjectAdded(subjectId) {
            if (!addAnimeDialog.visible)
                return                    // 不是本小窗发起的（如全量扫描）
            addAnimeDialog.close()
            if (subjectId > 0) {
                library.reload()          // 先刷新列表，详情页取到的数据才一致
                window.detailOriginPage = 0      // 从海报墙进来的语义
                detailPage.load(subjectId)
                browseStack.currentIndex = 1
                window.currentPage = 0
                statusBar.setMessage("已添加并打开详情", 5000)
            } else {
                statusBar.setMessage("未能添加该目录（详见日志）", 5000)
            }
        }
        function onFailed(msg) {
            if (addAnimeDialog.visible)
                addAnimeDialog.onResult(false, msg || "添加失败")
        }
        // 某条目因网络原因没匹配上 → 琥珀色提示（条目已入库为待确认，非致命错误）。
        // name 参数保留在信号里（日志与将来可能的展开视图要用）。
        function onMatchFailed(name, reason) {
            if (scanner.manual)
                banner.show("匹配失败：" + reason + "（已加入待确认）", true)
        }
    }

    // ============ 删除确认对话框 ============
    // 不可逆操作须二次确认。确认后只删库记录（磁盘文件不动），
    // 退出详情页回海报墙，并用提示条说明「磁盘文件未删除」。
    ConfirmDialog {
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
            // 退出详情页：先切回海报墙那一格，再回到当初进来的外层页
            detailPage.load(0)
            browseStack.currentIndex = 0
            window.currentPage = window.detailOriginPage
            // 删除成功用**主题色**提示（不是红色 —— 红色留给"失败"）
            banner.show(r.message || "已删除", false)
        }

        onCancelled: {
            // 取消不做任何事（详情页保持原样）
        }
    }

    // ============ 手动匹配对话框 ============
    MatchDialog {
        id: matchDialog

        // 应用成功后刷新详情页与海报墙
        onApplied: function (subjectId) {
            detailPage.load(subjectId)
            library.reload()
            statusBar.setMessage("已手动指定 Bangumi 条目", 5000)
        }
    }

    // ============ 更换海报对话框 ============
    PosterDialog {
        id: posterDialog

        // 更换/恢复成功后详情页重取；海报墙靠 subjectsChanged 自动刷新，不用 reload。
        onApplied: function (subjectId, message) {
            if (detailPage.subjectId === subjectId)
                detailPage.load(subjectId)
            statusBar.setMessage(message, 5000)
        }

        // 关窗补一次刷新：小窗是独立顶层窗口，编辑期间用户可能拖到一边继续看，
        // detailPage 封面已过期；用 subjectId 判定，避免切到别的条目后误刷。
        onVisibleChanged: {
            if (!visible && detailPage.subjectId === subjectId && subjectId > 0)
                detailPage.load(subjectId)
        }
    }

    // ============ 状态栏「更多」菜单 ============
    // 必须铺满整窗：面板贴右下角往上弹，「点面板以外关闭」需要覆盖全窗的
    // MouseArea，两者须在同一组件里（见 MoreMenu.qml）。
    MoreMenu {
        id: moreMenu
        objectName: "moreMenu"
        anchors.fill: parent
        z: 90
        // 面板下沿落在状态栏**之上**：状态栏高度 + 一点间隙
        bottomOffset: statusBar.height + Theme.spacingMd
        // 三个状态都来自后端（红点 / 版本号 / 检查中）
        hasUpdate: typeof appMenu !== "undefined" && appMenu
                   ? appMenu.hasUpdate : false
        latestTag: typeof appMenu !== "undefined" && appMenu
                   ? appMenu.latestTag : ""
        checking: typeof appMenu !== "undefined" && appMenu
                  ? appMenu.checking : false

        onTriggered: function (action) {
            // 上下文属性在组件预览 / 静态检查时不存在，统一兜一层
            if (typeof appMenu === "undefined" || !appMenu) return
            if (action === "update") {
                // 先开小窗再查询：结果（新版 / 已是最新 / 失败）都在小窗里回显
                updateDialog.open()
                appMenu.checkUpdate()
            }
            else if (action === "logs")   appMenu.openLogsDir()
            else if (action === "help")   appMenu.openHelp()
            else if (action === "about")  aboutDialog.open()
            else if (action === "issues") appMenu.openIssues()
        }
    }

    AboutDialog {
        id: aboutDialog
        objectName: "aboutDialog"
        version: appVersion
        changelog: typeof appChangelog !== "undefined" && appChangelog
                   ? appChangelog : []
        onHistoryRequested: changelogDialog.open()
    }

    // 更新日志小窗（全部版本，数据与「关于」小窗同源）
    ChangelogDialog {
        id: changelogDialog
        objectName: "changelogDialog"
        history: typeof appChangelogHistory !== "undefined" && appChangelogHistory
                 ? appChangelogHistory : []
    }

    // 应用内更新小窗（下载 / 校验 / 静默安装，状态由 appMenu 驱动）
    UpdateDialog {
        id: updateDialog
        objectName: "updateDialog"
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
            updateDialog.open(tag)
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
            // 自动标记成功后刷新详情页集数列表（打勾状态）
            if (detailPage.subjectId > 0)
                detailPage.load(detailPage.subjectId)
            // 动态页数据源不是 Property，显式 reload()（不要赋值 entries）。
            timelinePage.reload()
        }

        function onProgressChanged(episodeId, progress) {
            // 播放中：状态栏显示 动漫名 · 集号 · 集名 + 进度。三个字段由 PlayerBridge
            // 在 playEpisode 时缓存（每 3 秒调一次，不能现查库）；用「·」分隔以区分
            // 集名里的空格，缺失段自动跳过。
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

    // 鼠标后侧键（XButton1）= 返回上一层：详情页回来源页；海报墙搜索中退出搜索。
    // z: -1 必须保留：铺满全窗的 MouseArea 会成为「最上层设了光标的控件」，
    // 让下层所有控件的 cursorShape 失效（enabled: false 也挡不住）；
    // 垫到最下层后页面控件先收事件，没人要的按键才落到这里。
    // Item + TapHandler 不设光标，但会挡住左右键，不能用。
    MouseArea {
        anchors.fill: parent
        z: -1
        acceptedButtons: Qt.BackButton

        readonly property bool onDetail: window.currentPage === 0
                                        && browseStack.currentIndex === 1
        readonly property bool onWallSearch: window.currentPage === 0
                                             && browseStack.currentIndex === 0
                                             && wallPage.searchActive

        // 只在确实能返回时拦截，否则会吃掉正常点击。两个条件都要带
        // currentPage === 0：browseStack 只在外层第 0 页可见，切到别的页后
        // currentIndex 仍停在 1，只判 currentIndex 会在设置页误触发。
        enabled: onDetail || onWallSearch

        onClicked: {
            if (onDetail) {
                // 不调 library.reload()，避免重建全部卡片
                browseStack.currentIndex = 0
                window.currentPage = window.detailOriginPage   // 同 onBackRequested
            } else if (wallPage.filterOpen || wallPage.sortOpen) {
                // 筛选 / 排序面板开着 → 先收面板（两个都要判，否则排序面板开着时
                // 后侧键会走 clearSearch，面板没关但搜索词被清）；不能顺手清搜索词。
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

        // 不用 anchors，手动定位才不占布局空间。NavBar 自身含 _shadowPad 阴影留白，
        // 定位要补偿回来，使胶囊距内容区底边（= 状态栏顶边）正好 navBottomMargin；
        // 基准用 pageStack.height 而非 window.height（底部有 28px 状态栏）。
        readonly property int _pad: 12
        x: Math.round((window.width - width) / 2)
        y: Math.round(pageStack.height - height - Theme.navBottomMargin + _pad)

        currentIndex: window.currentPage
        onItemClicked: function (index) {
            window.currentPage = index
        }

        // 入场淡入用 NumberAnimation 主动播放；不要 opacity: 0 + onCompleted 赋值，
        // 窗口未显示时即完成且赋值破坏绑定，会停在 0 导致导航不可见。
        NumberAnimation on opacity {
            from: 0
            to: 1
            duration: Theme.durSlow
            easing.type: Easing.OutCubic
            running: true
        }
    }

    // 确保导航栏层级在最上（x/y 绑定已保证居中）
    onWidthChanged: nav.z = 100
    Component.onCompleted: nav.z = 100

    // ============ 扫描 → 状态栏（只管进度与过程日志）============
    // 分工：状态栏承载持续变化的过程量（进度 + 日志）；顶部提示条只放结论性消息
    // （扫描完成 / 联网失败等）并带颜色分级。同一事件只报一次，避免措辞矛盾。
    Connections {
        target: typeof scanner !== "undefined" && scanner ? scanner : null

        function onProgressChanged(current, total) {
            statusBar.setProgress(current, total)
        }

        // 过程日志进状态栏；结论性日志由下方 banner 通道拦截，同一条不会两边都弹。
        function onLogMessage(msg) {
            statusBar.setMessage(msg)
        }

        function onFinished(matched, pending) {
            // 结论统一由 banner 的 onFinished 播报，这里只收进度条。
            // 详情页正开着时重取（单条目重扫会改写集数序号/标题/匹配状态）。
            statusBar.stopProgress()
            if (detailPage.subjectId > 0
                    && window.currentPage === 0
                    && browseStack.currentIndex === 1)
                detailPage.load(detailPage.subjectId)
        }

        function onFailed(msg) {
            // 同上：失败结论归顶部提示条，这里只收进度条
            statusBar.stopProgress()
        }
    }

    // ============ 设置页消息 → 状态栏 ============
    Connections {
        target: settingsPage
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

        // 手动刷新的结论（收藏已更新 / 集记录已同步等）走顶部提示框；过程进度只进状态栏。
        function onNotice(text) {
            banner.show(text)
        }

        // 只有手动刷新才会发 failed（自动刷新静默），用户主动操作失败须有明确提示框。
        function onFailed(msg) {
            statusBar.setMessage("在看列表：" + msg, 8000)
            banner.show("在看列表：" + msg, true)
        }
    }

    // ---- 对外接口（供 Python 桥接层调用）----
    /// 切换到底部导航的第 index 页（0~4）。
    function gotoPage(index) {
        window.currentPage = index
    }

    /// 应用主题（界面加载完成后由 Python 调用做一次复核）。
    /// Theme 是 QML 单例，Python 拿不到实例故从这里转发；首帧主题由 Python
    /// 加载前注入 themeStartup（见 Theme.qml / QmlApp.run）。
    /// isDark: true 深色 / false 白色简约；accentColor: "#RRGGBB"；
    /// posterWidth: 0 或未传 = 不动。
    function applyTheme(isDark, accentColor, posterWidth) {
        Theme.dark = isDark
        if (accentColor && accentColor.length > 0)
            Theme.applyAccent(accentColor)
        // 海报宽度（0/未传 = 不动）；赋值后海报墙 Flow 自动重排，不需重建模型。
        if (posterWidth && posterWidth > 0)
            Theme.posterWidth = posterWidth
    }

    /// 读取当前主题状态（供桥接层回写配置）。
    function currentTheme() {
        return { "dark": Theme.dark, "accent": String(Theme.accentSource) }
    }

    /** 诊断用：直接设置状态栏进度与日志（截图核对用）。 */
    function debugSetProgress(current, total, message) {
        statusBar.setProgress(current, total)
        if (message !== undefined)
            statusBar.setMessage(message)
    }

    /** 诊断用：滚动设置页到指定位置（截图核对用）。 */
    function debugScrollSettings(y) {
        settingsPage.scrollTo(y)
    }

    /** 诊断用：按控件 id 设置设置页的值（自动化测试用）。 */
    function debugSetField(fieldId, value) {
        return settingsPage.debugSet(fieldId, value)
    }

    /** 诊断用：触发表单保存，返回是否成功。 */
    function debugSaveSettings() {
        return settingsPage.save()
    }

    /** 诊断用：滚动海报墙到指定位置。 */
    function debugScrollWall(y) {
        wallPage.scrollTo(y)
    }

    /** 诊断用：给海报墙搜索框填关键词（截图核对过滤结果用）。返回命中条数。 */
    function debugSearchWall(text) {
        wallPage.searchText = text
        return wallPage.matchCount
    }

    /** 诊断用：打开指定条目的详情页（截图核对用）。 */
    function debugOpenDetail(subjectId) {
        window.detailOriginPage = window.currentPage
        detailPage.load(subjectId)
        browseStack.currentIndex = 1
        window.currentPage = 0
        return detailPage.subjectId
    }

    /** 诊断用：打开更换海报小窗（截图核对用）。 */
    function debugOpenPosterDialog(subjectId, title) {
        posterDialog.open(subjectId, title || "")
        return posterDialog.visible
    }

    /** 诊断用：导出设置页的行布局几何，便于核对 FormRow 是否正常撑开。 */
    function debugSettings() {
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
        findRows(settingsPage, 0)
        // 顺带导出设置页里的 ColumnLayout 宽度链，定位宽度在哪一层断掉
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
        findColumns(settingsPage, 0)
        return {
            "settingsPageHeight": Math.round(settingsPage.height),
            "widths": widths,
            "rowCount": rows.length,
            "rows": rows
        }
    }

    /** 诊断用：导出海报墙 Flow 的几何数据，便于脚本核对布局。 */
    function debugWall() {
        var out = []
        var kids = wallPage.children
        // 逐层找到 Flow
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

    /** 诊断用：导出 Theme 的关键派生色，便于脚本/日志核对。 */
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
    // 必须由用户操作触发写入，不能用 Theme.onDarkChanged，
    // 否则启动时 applyTheme() 赋值会立刻把配置覆盖一遍。
    Connections {
        target: settingsPage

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

    // ---- 设置页状态提示（底部浮条，3 秒后自动消失）----
    Connections {
        target: settingsPage
        function onStatusMessage(text) {
            banner.show(text)
        }
    }

    // ============ 顶部提示条（可叠加多层）============
    // 用列表而非单浮层：「添加动漫」网络失败会连发两条（琥珀原因 + 主题色结果），
    // 单浮层会覆盖前一条；现在从上往下堆叠。
    // 只放结论；过程日志归状态栏，避免同一次事件出现两条措辞不同的提示。
    Item {
        id: banner
        objectName: "banner"             // 诊断/探针用（读 messages 验文案）

        // 每条消息：{ text, warn, action, subjectId, key, sticky }
        property var messages: []

        // 是否还有会倒计时退场的消息（只有常驻条时停掉结算计时器）
        readonly property bool hasExpiring: {
            for (let i = 0; i < messages.length; i++)
                if (messages[i].sticky !== true)
                    return true
            return false
        }

        // 单条的高度与间距
        readonly property int _itemH: 38
        readonly property int _gap: 8
        readonly property int _topMargin: 14
        // 最多同时显示几条（超出时挤掉最旧的，避免刷屏盖满上半屏）
        readonly property int _maxItems: 3
        // 各条停留时长统一 5 秒：琥珀警告原先 8 秒，会挡住后续提示。
        readonly property int _infoLife: 5000
        readonly property int _warnLife: 5000

        // 整体宽度取最长那条的估算宽（Text 未创建时用字数粗估，不依赖 delegate
        // 是否已实例化）；按 fontMd 中文全角估，略宽无妨。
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

        /// 追加一条提示到底部（不覆盖已有的）。
        /// warn: true 用琥珀色；action: "settings" 跳设置页 / "subject" 跳 subjectId 详情页。
        /// key 非空时先移除同 key 旧条；sticky: true 时常驻，直到 removeKey / clear。
        function show(text, warn, action, subjectId, key, sticky) {
            // 「—— 已走代理 xxx」这类诊断后缀不进浮条（会把框撑得过宽），需要时看状态栏或日志。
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
                // 剩余存活时间（毫秒）；常驻条不参与倒计时
                "life": isSticky ? 0
                                 : ((warn === true) ? banner._warnLife : banner._infoLife)
            })
            // 超过上限时丢掉最旧的（常驻条最后再考虑丢）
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

        /// 移除指定 key 的提示（不存在则忽略）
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

        /// 立即清空全部提示
        function clear() {
            banner.messages = []
        }

        /// 移除指定下标的一条（越界忽略）
        function removeAt(index) {
            var list = banner.messages.slice()
            if (index < 0 || index >= list.length)
                return
            list.splice(index, 1)
            banner.messages = list
        }

        /// 执行某条的 action（"settings" 跳设置页 / "subject" 跳详情页）
        function runAction(msg) {
            if (!msg || msg.action === "")
                return
            if (msg.action === "settings") {
                window.gotoPage(4)      // 4 = 设置页（见页面索引表）
                // 不止切页，还要滚动到那个开关并高亮
                settingsPage.revealField("epAlignOrderBox")
            } else if (msg.action === "subject" && msg.subjectId > 0) {
                // 与海报墙点卡片同一条路径：内层切详情 + 外层切回 browseStack
                window.detailOriginPage = 0
                detailPage.load(msg.subjectId)
                browseStack.currentIndex = 1
                window.currentPage = 0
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
                    // 琥珀色不放进 Theme：只在这类提示用，且 warningColor 做底色偏暗
                    color: row.modelData.warn
                           ? (Theme.dark ? "#3A2E12" : "#FFF4D6")
                           : Theme.accentSoft
                    border.width: Theme.lineThin
                    border.color: row.modelData.warn
                                  ? (Theme.dark ? "#8A6D1F" : "#E0B84C")
                                  : Theme.accent

                    // 整体水平居中（Column 是左对齐的，这里各自居中）
                    x: Math.round((banner.width - width) / 2)

                    // 出现时轻微滑入 + 淡入（新加的那条会动画，旧的保持）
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

                    // 点击 → 执行该条的 action 并**移除这一条**
                    MouseArea {
                        anchors.fill: parent
                        // 只在带 action 时接管点击（否则不挡下层）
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

        // 每条各自倒计时：带自己的 life，到点各自退场（统一 5 秒，见 _infoLife/_warnLife）。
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
                    // 拷贝一份再改（var 数组里的对象就地改不发通知）
                    kept.push({
                        "text": m.text, "warn": m.warn,
                        "action": m.action, "subjectId": m.subjectId,
                        "key": m.key || "", "sticky": false,
                        "life": m.life - bannerTimer.interval
                    })
                }
                // 全部过期就清空（避免留下 life 为负的死项）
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

        // 过程日志不再进顶部提示条（它只承载结论：见 onFinished / onMatchFailed / onFailed）。
        function onLogMessage(msg) {
            // 有意留空：过程日志归状态栏；保留空实现是为了让「故意不播报」在代码里可见。
        }

        // 扫描结果统一在这里播一次。文案由后端 scanner.resultSummary 给，不在这里拼：
        // 详情页重扫已关联条目会跳过重新匹配，matched 恒为 0，据此拼会误报「未匹配」
        // （措辞见 ScannerBridge._make_summary）。
        // 结论只说一句，失败原因由 onMatchFailed 的黄条负责。
        // 下载完成后的自动扫描只写日志与状态栏，不弹提示条。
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
