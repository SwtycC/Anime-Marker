import QtQuick
import QtQuick.Controls

// 设置页：Bangumi / 路径 / 启动器 / 监控 / 扫描与匹配 / qBittorrent / RSS / 界面。
// 数据流：
//   进入页面 → settingsBridge.getAll() → 填充各控件
//   点「保存」→ 组装 values 字典 → settingsBridge.saveAll(values)
//
// 「界面」区是唯一即时生效的部分（主题），其余保存后由 QmlApp 重建依赖服务。
Item {
    id: root

    // 用户主动切换主题（由 Main.qml 监听后写入 config.ini）
    signal accentPicked(color value)
    signal themeModePicked(bool isDark)

    // 保存结果提示（Main.qml 转成状态栏消息）
    signal statusMessage(string text)

    // 表单值（一次读回，用属性承载便于绑定）
    property var cfg: ({})

    // 字体下拉的选项：[{ name, family, builtin }]
    // 由 FontBridge 在运行时给出（内置 / 用户上传都可能变化，不能写死）。
    property var fontOptions: []

    function loadConfig() {
        root.cfg = typeof settingsBridge !== "undefined" && settingsBridge
                   ? settingsBridge.getAll() : {}
    }

    /// 把播放器的 path / fullscreen 回填到输入框。
    /// 不能直接绑 getValue：否则用户改完点保存，loadConfig() 会把字段刷回旧值。
    function refreshPlayerFields() {
        playerField.text = String(root.getValue("player.path", ""))
        fullscreenShortcutField.value = String(
            root.getValue("player.fullscreen", ""))
    }

    /// 重新取字体列表（进入页面 / 上传成功后）
    function loadFontOptions() {
        if (typeof fontBridge !== "undefined" && fontBridge)
            root.fontOptions = fontBridge.availableFonts()
        else
            root.fontOptions = [{ "name": "系统默认", "family": "",
                                  "builtin": false }]

        // 保存过的字体文件被删了：下拉退回「系统默认」，但 cfg 里还留着旧族名；
        // 不纠正会导致界面显示系统默认、点保存又把不存在的族名写回去。
        var saved = String(root.getValue("ui.font_family", ""))
        if (saved !== "" && !root.hasFontFamily(saved))
            root.setValue("ui.font_family", "")
    }

    /// 当前字体列表里是否有这个族名
    function hasFontFamily(family) {
        const want = String(family)
        for (let i = 0; i < root.fontOptions.length; i++) {
            const item = root.fontOptions[i]
            if (item && item.family !== undefined
                    && String(item.family) === want)
                return true
        }
        return false
    }

    Component.onCompleted: {
        loadConfig()
        loadFontOptions()
        refreshPlayerFields()
    }

    // 每次切到本页时重新读取，避免外部改动后显示旧值
    function refresh() {
        loadConfig()
        loadFontOptions()
        refreshPlayerFields()
    }

    /// 滚动到指定位置（截图/诊断用）
    function scrollTo(y) {
        flick.contentY = Math.max(0, Math.min(y, flick.contentHeight - flick.height))
    }

    /// 滚动到指定控件（按 objectName）并短暂高亮，用于详情页「前往设置」的落地定位。
    function revealField(fieldId) {
        function find(item, depth) {
            if (depth > 12 || !item || !item.children)
                return null
            for (let i = 0; i < item.children.length; i++) {
                const c = item.children[i]
                if (c.objectName === fieldId)
                    return c
                const r = find(c, depth + 1)
                if (r)
                    return r
            }
            return null
        }
        const w = find(root, 0)
        if (!w)
            return false

        // 必须等窗口渲染完一帧再测量：本页刚从 StackLayout 显示时 FormRow 宽度绑定尚未重算，
        // callLater/Timer(0) 不保证布局已 polish，故挂 window.afterRendering（无窗口时退回定时器）。
        root._pendingReveal = w
        var win = root.Window.window
        if (win) {
            win.afterRendering.connect(root._onAfterRendering)
            // 窗口空闲时不会自己重绘，主动请求一帧，否则 afterRendering 可能不来
            win.requestUpdate()
        } else {
            // 无窗口（单独加载本文件）时退回定时器兜底
            revealTimer.target = w
            revealTimer.restart()
        }
        return true
    }

    /// revealField 待定位的目标控件（等下一帧渲染完成后消费）
    property var _pendingReveal: null

    function _onAfterRendering() {
        var win = root.Window.window
        if (win)
            win.afterRendering.disconnect(root._onAfterRendering)
        var w = root._pendingReveal
        root._pendingReveal = null
        if (w)
            root._revealTo(w)
    }

    /// 无窗口时的兜底定时器
    Timer {
        id: revealTimer
        interval: 0
        repeat: false
        property var target: null
        onTriggered: {
            if (target)
                root._revealTo(target)
        }
    }

    /// 布局稳定后滚动到目标并高亮：优先调控件自带的 flash()，否则用 revealBox.flashAt()。
    function _revealTo(w) {
        var pos = w.mapToItem(flick.contentItem, 0, 0)
        scrollTo(pos.y - 16)          // 上方留一点呼吸位
        if (typeof w.flash === "function")
            w.flash()
        else
            revealBox.flashAt(pos, w)   // 无内置高亮的控件走通用兜底
    }

    /// 诊断用：按 id 设置控件值（自动化测试脚本调用）
    function debugSet(fieldId, value) {
        // 通过 children 递归查找 objectName 匹配的控件
        function find(item, depth) {
            if (depth > 12 || !item || !item.children)
                return null
            for (let i = 0; i < item.children.length; i++) {
                const c = item.children[i]
                if (c.objectName === fieldId)
                    return c
                const r = find(c, depth + 1)
                if (r)
                    return r
            }
            return null
        }
        const w = find(root, 0)
        if (!w) {
            console.log("debugSet: 未找到", fieldId)
            return false
        }
        // 按控件类型选择要写的属性
        var tn = w.toString()
        if (tn.indexOf("NumberStepper") >= 0) {
            w.value = parseFloat(value)
        } else if (tn.indexOf("SegmentedControl") >= 0) {
            w.currentValue = String(value)
        } else if (tn.indexOf("CheckBoxLine") >= 0) {
            w.checked = (value === true || value === "true")
        } else if (tn.indexOf("FontComboBox") >= 0) {
            // 字体下拉只改 cfg 经绑定传给 currentFamily；直接赋值会断开绑定，
            // 之后上传字体或重读配置都同步不上。
            root.setValue("ui.font_family", String(value))
        } else if (tn.indexOf("ShortcutRecorder") >= 0) {
            // 录制组件没有 text 属性，写 value（诊断脚本模拟"手打"）
            w.value = String(value)
        } else {
            w.text = String(value)
        }
        return true
    }

    /// 写入一个配置项到内存缓存（替换对象以触发 cfgChanged）。
    function setValue(key, value) {
        // 必须换新对象：同一引用赋回 var 属性时 QML 认为值没变、不发 cfgChanged，
        // 绑定了 root.cfg 的控件（如字体下拉）不会更新。
        const copy = {}
        for (let k in root.cfg)
            copy[k] = root.cfg[k]
        copy[key] = value
        root.cfg = copy
    }

    function getValue(key, fallback) {
        var v = root.cfg ? root.cfg[key] : undefined
        return (v === undefined || v === null) ? (fallback || "") : v
    }

    function getBool(key, fallback) {
        var v = String(root.getValue(key, fallback ? "true" : "false")).toLowerCase()
        return v === "true" || v === "1" || v === "yes"
    }

    function getInt(key, fallback) {
        var v = parseInt(root.getValue(key, String(fallback)))
        return isNaN(v) ? fallback : v
    }

    function getFloat(key, fallback) {
        var v = parseFloat(root.getValue(key, String(fallback)))
        return isNaN(v) ? fallback : v
    }

    /// 只保存一个键（点选即生效的开关用），不调 loadConfig() 以免清掉别处未保存的编辑。
    function saveOne(key, value) {
        if (typeof settingsBridge === "undefined" || !settingsBridge) {
            root.statusMessage("设置桥接不可用")
            return false
        }
        var v = {}
        v[key] = value
        var ok = settingsBridge.saveAll(v)
        // 不调 loadConfig()：会把所有输入框重置成库里的值，清掉别处未保存的编辑；
        // cfg 缓存由调用方 setValue() 更新。
        if (ok)
            root.statusMessage("已保存")
        else
            root.statusMessage("保存失败（详见日志）")
        return ok
    }

    /// 按 id（用户字体目录里的文件名）找下拉项
    function fontById(id) {
        const want = String(id || "")
        for (let i = 0; i < root.fontOptions.length; i++) {
            const item = root.fontOptions[i]
            if (item && String(item.id || "") === want)
                return item
        }
        return null
    }

    /// 删除用户上传的字体。
    /// 界面上选中但未保存 → 选择退回系统默认；已保存并在用 → 立刻写空 ui.font_family 并应用默认。
    function deleteFont(fontId) {
        if (typeof fontBridge === "undefined" || !fontBridge) {
            root.statusMessage("字体服务不可用")
            return
        }
        var item = root.fontById(fontId)
        var r = fontBridge.deleteFont(fontId)
        if (!r || r.ok !== true) {
            root.statusMessage("删除字体失败："
                               + String((r && r.message) || "未知错误"))
            return
        }

        var family = String(r.family || (item ? item.family : "") || "")
        var name = String(r.name || (item ? item.name : "") || family)
        var savedFamily = (typeof settingsBridge !== "undefined" && settingsBridge)
                          ? String(settingsBridge.getValue("ui.font_family", ""))
                          : ""
        var selection = String(root.getValue("ui.font_family", ""))

        root.loadFontOptions()

        // ① 界面上的当前选择
        if (family !== "" && selection === family)
            root.setValue("ui.font_family", "")

        // ② 已保存 / 正在使用的字体
        if (family !== "" && savedFamily === family) {
            const ok = settingsBridge
                       && settingsBridge.saveAll({ "ui.font_family": "" })
            if (!ok) {
                root.statusMessage("字体已删除，恢复默认失败")
            } else if (selection === family) {
                root.statusMessage("已删除「" + name + "」，已恢复系统默认")
            } else {
                // 用户还选了别的字体未保存：只恢复已保存那份，界面选择不动。
                root.statusMessage("已删除「" + name + "」，已保存字体恢复默认")
            }
        } else {
            root.statusMessage("已删除字体：" + name)
        }
    }

    // ---- 保存 ----
    function collect() {
        var v = {}
        // Bangumi
        v["bangumi.enabled"] = bangumiEnabledBox.checked
        var tokenNow = tokenField.text.trim()
        v["bangumi.token"] = tokenNow
        // username 栏只读、不直接提交；Token 换账号时必须清掉旧 username，
        // 让在看页用新 Token 重新解析（inprogress.resolve_username）。
        var savedToken = root.getValue("bangumi.token", "")
        if (tokenNow !== savedToken) {
            v["bangumi.username"] = ""
        }
        // 不写 apiBaseField.text：旧 config.ini 可能存着其它地址，须覆盖成官方地址。
        v["bangumi.api_base"] = "https://api.bgm.tv"
        v["bangumi.proxy"] = proxyField.text.trim()
        v["bangumi.ep_timeline_count"] = epTimelineField.value
        v["bangumi.auto_upload"] = autoUploadBox.checked
        v["bangumi.auto_complete_watched"] = autoCompleteBox.checked
        // 路径
        v["general.library_path"] = libraryField.text.trim()
        v["general.ls_path"] = lsField.text.trim()
        // 播放器：路径与全屏快捷键成对提交（录制器暴露的是 `value`）
        v["player.path"] = playerField.text.trim()
        v["player.fullscreen"] = fullscreenShortcutField.value.trim()
        // 启动器
        v["launcher.enable_ls"] = enableLsBox.checked
        // 录制组件暴露的属性名是 value；结果已是规范格式，只需 trim。
        v["launcher.ls_shortcut"] = lsShortcutField.value.trim()
        v["launcher.fullscreen_settle"] = fullscreenSettleField.value
        // 监控
        v["monitor.poll_interval"] = pollIntervalField.value
        v["monitor.mark_progress"] = thresholdField.value
        v["monitor.exit_player_enabled"] = exitPlayerOnTriggerBox.checked
        v["monitor.exit_player_progress"] = exitPlayerProgressField.value
        // 扫描
        // 季数识别/多季展示不再由界面提供，故不参与 collect（否则引用已删控件会报错）。
        v["scanner.accept_score"] = acceptScoreField.value
        v["scanner.accept_gap"] = acceptGapField.value
        // 排名自动刷新间隔（0 = 关闭；海报墙排序面板里仍可手动刷新）
        v["library.rank_refresh_days"] = rankRefreshField.value
        v["scanner.ep_align_order"] = epAlignOrderBox.checked
        v["scanner.extra_show"] = extraShowBox.checked
        v["scanner.extra_numbering"] = extraNumberingBox.checked
        // qBittorrent
        v["qbittorrent.host"] = qbHostField.text.trim() || "127.0.0.1"
        // 端口是手打输入框，无 min/max 兜底：非法/空回默认 8080，越界夹到 1..65535；
        // 提交整数，_to_ini_text 会原样写成 "8080"。
        var port = parseInt(qbPortField.text.trim(), 10)
        v["qbittorrent.port"] = isNaN(port)
                                ? 8080
                                : Math.min(65535, Math.max(1, port))
        v["qbittorrent.username"] = qbUserField.text.trim()
        v["qbittorrent.password"] = qbPassField.text
        // 按需启动：路径 + 开关
        v["qbittorrent.exe_path"] = qbExeField.text.trim()
        v["qbittorrent.auto_start"] = qbAutoStartBox.checked
        // RSS
        v["rss.poll_on_start"] = rssPollOnStartBox.checked
        v["rss.poll_interval"] = rssPollField.value
        v["rss.auto_download"] = rssAutoBox.checked
        // 必须收集此键：以前只读不写，保存后会被 loadConfig() 刷回旧值。
        // 不走主题的即时保存：海报宽度要重排整个海报墙，随保存一起生效。
        v["ui.poster_width"] = posterWidthField.value
        // 字体：空串 = 系统默认；保存后由 FontBridge.apply_saved() 立即生效。
        v["ui.font_family"] = root.getValue("ui.font_family", "")
        // 重复打开行为（单实例）：第二个进程读盘决定，保存后立即生效。
        v["ui.relaunch_behavior"] =
            String(root.getValue("ui.relaunch_behavior", "focus")) === "second"
            ? "second" : "focus"
        return v
    }

    // 百分比文案：最多保留一位小数（0.925 → 92.5%、0.93 → 93%），避免四舍五入后出现「93% 小于 93%」。
    function _pct(v) {
        return String(Math.round(v * 1000) / 10) + "%"
    }

    function save() {
        if (typeof settingsBridge === "undefined" || !settingsBridge) {
            root.statusMessage("设置桥接不可用")
            return false
        }
        // NumberStepper 只在失焦时把输入框文本提交到 value；直接点「保存」不会让它失焦，
        // 须先把焦点收走，否则刚输入的数值会被存成旧值。
        root.forceActiveFocus()
        if (exitPlayerOnTriggerBox.checked
                && exitPlayerProgressField.value < thresholdField.value) {
            exitProgressWarnDialog.open()
            return false
        }
        return root._doSave()
    }

    // 仅在 settingsBridge 可用时调用（save 已判空；弹窗确认路径同样由 save 打开）。
    function _doSave() {
        var ok = settingsBridge.saveAll(root.collect())
        root.statusMessage(ok ? "配置已保存" : "配置保存失败（详见日志）")
        if (ok)
            root.loadConfig()
        return ok
    }

    // 只扫描，不保存当前表单修改；扫描用 config.ini 里已保存的路径与参数。
    function scan() {
        if (typeof settingsBridge === "undefined" || !settingsBridge) {
            root.statusMessage("设置桥接不可用")
            return
        }
        settingsBridge.requestScan()
    }

    /// 用输入框里的 Token 解析 username 并回填「用户 ID」栏。
    /// /v0/users/{username} 要的是 username 而非昵称；传输入框值而非已保存值，
    /// 否则改了 Token 未保存时会解析出旧账号。
    function detectUsername() {
        if (!bangumiEnabledBox.checked) {
            root.statusMessage("Bangumi 已关闭")
            return
        }
        if (typeof inprogress === "undefined" || !inprogress) {
            root.statusMessage("桥接不可用，无法检测")
            return
        }
        if (root.detecting) {
            return                      // 防连点（请求本身要几秒）
        }
        root.detecting = true
        // 异步：同步等待会因网络超时卡死界面十几秒；结果由 usernameResolved 回传。
        root._pendingToken = tokenField.text.trim()
        inprogress.resolveUsername(root._pendingToken)
    }

    /// 「检测」结果回传（异步）
    function _onUsernameResolved(ok, username, nickname, message) {
        root.detecting = false
        if (ok) {
            usernameField.text = username
            // 解析成功即落盘：username 栏只读、不参与 collect()，这是它唯一的写入路径；
            // 顺带存 Token（避免 username 有值、Token 为空），一次 saveAll 不误存别处编辑。
            if (typeof settingsBridge !== "undefined" && settingsBridge) {
                settingsBridge.saveAll({
                    "bangumi.token": root._pendingToken,
                    "bangumi.username": username
                })
                // 同步本地缓存，否则下次 collect() 会误判 Token 变化而清掉 username。
                root.setValue("bangumi.token", root._pendingToken)
                root.setValue("bangumi.username", username)
            }
            root.statusMessage("已保存：" + username)
        } else {
            // 失败时保留原有值（可能只是网络抖动）
            root.showTokenError(message || "Token 校验失败")
        }
    }

    /// 「检测」是否进行中（按钮禁用 + 文案变化）
    property bool detecting: false
    /// 本次检测使用的 Token（回传时写盘用，避免用户中途改了输入框）
    property string _pendingToken: ""

    Connections {
        target: typeof inprogress !== "undefined" && inprogress
                ? inprogress : null
        function onUsernameResolved(ok, username, nickname, message) {
            root._onUsernameResolved(ok, username, nickname, message)
        }
    }

    /// 显示 Token / 配置校验失败的红色警告（失败时由 detectUsername 调用）
    function showTokenError(msg) {
        errorToast.show(msg)
    }

    // 位置与「已解析并保存」浮条一致（窗口顶部居中、距顶 14px，见 Main.qml 的 banner）。
    ErrorToast {
        id: errorToast
        objectName: "errorToast"
        parent: root.Window.window ? root.Window.window.contentItem : null
        anchors.horizontalCenter: parent ? parent.horizontalCenter : undefined
        anchors.top: parent ? parent.top : undefined
        anchors.topMargin: 14
        width: Math.min(560, implicitWidth)
    }

    Flickable {
        id: flick
        objectName: "settingsFlick"   // 诊断/探针用（revealField 的滚动断言）
        anchors.fill: parent
        clip: true
        contentWidth: width
        contentHeight: content.implicitHeight + Theme.pagePadding * 2
                             + Theme.navContentGutter
        boundsBehavior: Flickable.StopAtBounds
        ScrollBar.vertical: AppScrollBar {
            id: settingsBar
            policy: ScrollBar.AsNeeded
        }

        // 点击空白处让输入框交出焦点（QML 点击空白不会自动移走焦点）。
        // 须是 Flickable 直接子项、height 取 contentHeight 且 z:-1、先清焦点再 accepted=false 交还拖拽。
        MouseArea {
            width: flick.width
            height: flick.contentHeight
            z: -1
            onPressed: function (mouse) {
                root.forceActiveFocus()
                mouse.accepted = false
            }
        }

        // 「前往设置」定位高亮框（revealField 放置）；不接收鼠标事件，z:10 压过内容层。
        Rectangle {
            id: revealBox
            objectName: "settingsRevealBox"   // 诊断/探针用
            x: 0
            y: 0
            width: 0
            height: 0
            z: 10
            radius: Theme.radiusMd
            color: "transparent"
            border.color: Theme.accent
            border.width: Theme.lineThick
            opacity: 0

            // 亮起 → 停留 → 淡出：闪烁感来自与 0 的落差，不打扰后续操作
            SequentialAnimation {
                id: revealFlash
                NumberAnimation {
                    target: revealBox
                    property: "opacity"
                    to: 1
                    duration: 120
                }
                PauseAnimation { duration: 1000 }
                NumberAnimation {
                    target: revealBox
                    property: "opacity"
                    to: 0
                    duration: 400
                }
            }

            /// 给没有内置 flash() 的控件（文本框、步进器…）在内容坐标系里框出位置。
            function flashAt(pos, w) {
                var pad = 8
                var boxX = Math.max(content.x, pos.x - pad)
                var boxRight = Math.min(content.x + content.width,
                                        pos.x + w.width + pad)
                revealBox.x = boxX
                revealBox.y = pos.y - pad
                revealBox.width = Math.max(0, boxRight - boxX)
                revealBox.height = w.height + pad * 2
                revealFlash.restart()
            }
        }

        // 用 Column + 显式宽度而非 ColumnLayout：
        // 后者作为 Flickable 直接子项时 Layout.fillWidth 得不到有效约束。
        Column {
            id: content
            objectName: "settingsContent"   // 诊断/探针用（revealBox 的横向边界）
            x: Theme.pagePadding
            y: Theme.pagePadding
            width: flick.width - Theme.pagePadding * 2
                   - (settingsBar.visible ? settingsBar.width : 0)
            spacing: Theme.spacingXl

            // ==================== 标题 ====================
            Column {
                width: parent.width
                spacing: Theme.spacingXs

                Text {
                    text: "设置"
                    color: Theme.textPrimary
                    font.pixelSize: Theme.fontXl
                    font.weight: Font.DemiBold
                }
                Text {
                    text: "Token · 路径 · 阈值 · 界面 · 订阅"
                    color: Theme.textSecondary
                    font.pixelSize: Theme.fontMd
                }
            }

            // ==================== 界面（即时生效）====================
            Column {
                width: parent.width
                spacing: Theme.spacingLg

                SectionHeader {
                    width: parent.width
                    title: "界面"
                    hint: "外观模式与主题色立即生效；字体、海报宽度与重复打开行为改完点「保存」后生效"
                }

                FormRow {
                    width: parent.width
                    label: "外观模式"
                    SegmentedControl {
                        id: modeSeg
                        options: [
                            { "label": "白色简约", "value": "light" },
                            { "label": "深色",     "value": "dark" }
                        ]
                        currentValue: Theme.dark ? "dark" : "light"
                        onSelected: function (value) {
                            var isDark = value === "dark"
                            if (Theme.dark === isDark)
                                return
                            Theme.dark = isDark
                            root.themeModePicked(isDark)
                        }
                    }
                }

                FormRow {
                    width: parent.width
                    label: "主题色"
                    AccentPicker {
                        onPicked: function (value) {
                            Theme.applyAccent(value)
                            root.accentPicked(value)
                        }
                    }
                }

                // 字体：Material 风格下拉框 + 右侧「上传」。
                FormRow {
                    width: parent.width
                    label: "字体"
                    hint: "界面使用的字体。「系统默认」跟随 Windows 设置。\n\n"
                          + "点「上传」可添加 .ttf / .otf / .ttc 字体文件；"
                          + "添加成功后会立即出现在下拉菜单里，"
                          + "选中并点「保存」后生效。\n\n"
                          + "上传的字体保存在用户数据目录，重开软件后仍然可用。"
                    Row {
                        width: parent.width
                        spacing: Theme.spacingSm

                        FontComboBox {
                            id: fontCombo
                            objectName: "fontCombo"
                            width: parent.width - uploadFontBtn.width
                                    - Theme.spacingSm
                            options: root.fontOptions
                            currentFamily: root.getValue("ui.font_family", "")
                            onFontPicked: function (family) {
                                root.setValue("ui.font_family", family)
                            }
                            // 上传字体右侧的「设置 / 删除」
                            onEditRequested: function (fontId) {
                                var item = root.fontById(fontId)
                                if (item)
                                    fontDialog.openEdit(item)
                            }
                            onDeleteRequested: function (fontId) {
                                var item = root.fontById(fontId)
                                if (item)
                                    fontDeleteDialog.openFor(item.id, item.name)
                            }
                        }

                        AppButton {
                            id: uploadFontBtn
                            objectName: "uploadFontBtn"
                            anchors.verticalCenter: parent.verticalCenter
                            text: "上传"
                            onClicked: fontDialog.openAdd()
                        }
                    }
                }

                FormRow {
                    width: parent.width
                    label: "海报宽度"
                    Row {
                        spacing: Theme.spacingMd
                        NumberStepper {
                            id: posterWidthField
                            objectName: "posterWidthField"
                            value: root.getFloat("ui.poster_width", 200)
                            minimum: 120
                            maximum: 400
                            step: 20
                            suffix: "px"
                        }
                        Text {
                            anchors.verticalCenter: parent.verticalCenter
                            text: "（点「保存」后立即重排）"
                            color: Theme.textTertiary
                            font.pixelSize: Theme.fontXs
                        }
                    }
                }

                // 重复打开（单实例）：由第二个进程读盘决定，见 utils/single_instance.py。
                FormRow {
                    width: parent.width
                    label: "重复打开"
                    hint: "软件已经在运行时，再次双击图标或从开始菜单打开：\n\n"
                          + "• 切回窗口：把已有窗口恢复到最上方（推荐）；\n"
                          + "• 允许双开：再启动一份完整实例（不限份数），"
                          + "两个窗口独立运行。\n\n"
                          + "两份实例共用同一个数据库，RSS 轮询、播放监控与"
                          + "自动上传也会各跑一份，非必要不建议同时开。\n\n"
                          + "修改后点「保存」，下一次重复打开时立即生效"
                          + "（不需要重启）。"
                    SegmentedControl {
                        id: relaunchBehaviorSeg
                        objectName: "relaunchBehaviorSeg"
                        options: [
                            { "label": "切回窗口", "value": "focus" },
                            { "label": "允许双开", "value": "second" }
                        ]
                        // 非法/旧值（例如已移除的 notify / silent）一律显示为 focus
                        currentValue: String(
                            root.getValue("ui.relaunch_behavior", "focus"))
                            === "second" ? "second" : "focus"
                        onSelected: function (value) {
                            // 只改内存待保存值，点「保存」才写盘。
                            root.setValue("ui.relaunch_behavior",
                                          String(value))
                        }
                    }
                }
            }

            // ==================== Bangumi ====================
            Column {
                width: parent.width
                spacing: Theme.spacingLg

                SectionHeader {
                    width: parent.width
                    title: "Bangumi"
                    hint: "Token 用于标记看过与拉取在看列表，需勾选「获取用户收藏」"
                          + "和「修改用户收藏」两项权限；它也会过期，过期后日志里"
                          + "出现 401，回到这里重新生成填上即可"
                }

                FormRow {
                    width: parent.width
                    label: "启用 Bangumi"
                    hint: "总开关：关闭后不再发起任何 Bangumi 请求（匹配、封面、"
                          + "在看、上传等），本地记录与已有缓存照常可用"
                    CheckBoxLine {
                        id: bangumiEnabledBox
                        objectName: "bangumiEnabledBox"
                        checked: root.getBool("bangumi.enabled", true)
                        text: checked
                              ? "启用（关闭后所有功能仅本地运行）"
                              : "已关闭（所有功能仅本地运行）"
                    }
                }

                FormRow {
                    width: parent.width
                    label: "Access Token"
                    helpAction: tokenDialog
                    AppTextField {
                        id: tokenField
                        objectName: "tokenField"
                        text: root.getValue("bangumi.token", "")
                        width: parent.width
                        echoPassword: true
                        placeholder: "从 next.bgm.tv/demo/access-token 生成"
                    }
                }

                FormRow {
                    width: parent.width
                    label: "用户 ID"
                    // 只读：username 由 Token 自动解析；手填值若与 Token 不属同一账号，
                    // 会出现「读别人收藏、往自己账号写」的静默错位（见 inprogress.resolve_username）。
                    hint: "由 Token 自动解析，不可手填"
                    Row {
                        width: parent.width
                        spacing: Theme.spacingSm

                        AppTextField {
                            id: usernameField
                            objectName: "usernameField"
                            text: root.getValue("bangumi.username", "")
                            width: parent.width - detectBtn.width - Theme.spacingSm
                            readOnly: true
                            placeholder: "点右侧「检测」从 Token 解析"
                        }

                        AppButton {
                            id: detectBtn
                            anchors.verticalCenter: parent.verticalCenter
                            // 请求最长 10s，进行中禁用并改文案，避免像点空了
                            text: root.detecting ? "检测中…" : "检测"
                            enabled: !root.detecting && bangumiEnabledBox.checked
                            onClicked: root.detectUsername()
                        }
                    }
                }

                FormRow {
                    width: parent.width
                    label: "API 地址"
                    // 只读：只兼容官方 API，允许改动会产生难以归因的失败。
                    AppTextField {
                        id: apiBaseField
                        objectName: "apiBaseField"
                        text: "https://api.bgm.tv"
                        width: parent.width
                        readOnly: true
                    }
                }

                FormRow {
                    width: parent.width
                    label: "代理"
                    // 留空 = 用系统代理（requests 读 Windows Internet 设置），故「没填」不等于直连；
                    // 直连失败常因代理分流把 bgm.tv 判给直连（国内域名），换节点无用。
                    hint: "留空则用系统代理；若拉取失败，请确认代理客户端把 bgm.tv 走了代理而非直连"
                    AppTextField {
                        id: proxyField
                        objectName: "proxyField"
                        text: root.getValue("bangumi.proxy", "")
                        width: parent.width
                        placeholder: "http://127.0.0.1:7890（可选）"
                    }
                }

                FormRow {
                    width: parent.width
                    label: "动态显示条数"
                    // 只管显示：首屏最近 N 条，滚动/「加载更多」每页至少 50 条。
                    // 与同步范围无关（同步按收藏状态与水位增量），调大调小不会多发请求或删数据。
                    hint: "「动态」页首屏显示最近 N 条，向下滚动可加载更多"
                          + "（同步范围不受影响）。\n\n"
                          + "0 = 关闭「动态」页的逐集记录。"
                    NumberStepper {
                        id: epTimelineField
                        objectName: "epTimelineField"
                        value: root.getFloat("bangumi.ep_timeline_count", 30)
                        minimum: 0
                        maximum: 300
                        step: 5          // 按一下 ±5
                        suffix: "条"
                        width: 180
                    }
                }

                FormRow {
                    width: parent.width
                    label: "自动上传"
                    // 看完立即同步 + 失败自动补传（InProgressBridge.kickAutoUpload）；
                    // 关闭只延迟同步：本地记录照写，由「动态 → 上传」手动补传，不会丢。
                    hint: "看完一集后立即标记到 Bangumi；上传失败时（例如当时没开代理）"
                          + "会在启动、播放结束或改完设置后自动重试，直到传上去为止。\n\n"
                          + "关闭后只记本地，改用「动态 → 上传」手动补传 —— 记录不会丢。"
                    CheckBoxLine {
                        id: autoUploadBox
                        objectName: "autoUploadBox"
                        checked: root.getBool("bangumi.auto_upload", true)
                        text: checked
                              ? "启用（失败后会在恢复联网时自动补传）"
                              : "已关闭（只记本地，需手动补传）"
                    }
                }

                // 自动完结：每集都看过后把条目标成「看过」。判定是「看到第 N 集 ≥ 官方正片数」，
                // 不按本地文件判（本地常缺集，会把追到一半的误判成看完）。
                FormRow {
                    width: parent.width
                    label: "自动完结"
                    hint: "当一部动漫的每一集都标为看过后，自动把该动漫也标记为「看过」；填了 Token 会同步到 Bangumi。\n\n"
                          + "判定口径与在看页一致（看到第 N 集 ≥ 官方正片数），本地缺集不影响。\n\n"
                          + "已经是「看过」的条目不会重复处理。"
                    CheckBoxLine {
                        id: autoCompleteBox
                        objectName: "autoCompleteBox"
                        checked: root.getBool("bangumi.auto_complete_watched", true)
                        text: checked
                              ? "每集都看过后，自动把该动漫标记为「看过」"
                              : "已关闭（每集都看完后不会自动标记「看过」）"
                    }
                }
            }

            // ==================== 路径 ====================
            Column {
                width: parent.width
                spacing: Theme.spacingLg

                SectionHeader {
                    width: parent.width
                    title: "路径"
                    hint: "多个媒体库目录用分号 ; 分隔"
                }

                FormRow {
                    width: parent.width
                    label: "媒体库根目录"
                    Row {
                        width: parent.width
                        spacing: Theme.spacingMd

                        AppTextField {
                            id: libraryField
                            objectName: "libraryField"
                        text: root.getValue("general.library_path", "")
                            width: parent.width - browseLibBtn.width - Theme.spacingMd
                        }
                        AppButton {
                            id: browseLibBtn
                            text: "浏览…"
                            onClicked: {
                                var p = settingsBridge.pickDirectory(libraryField.text)
                                if (p)
                                    libraryField.text = p
                            }
                        }
                    }
                }

                // ---- 播放器：哪个播放器 + 路径 + 全屏快捷键 ----
                FormRow {
                    width: parent.width
                    label: "播放器"
                    // 说明走 FormRow 内置的 `?` 弹窗
                    hint: "本程序目前只支持 PotPlayer。\n\n"
                    // 只读展示：只有一个选项，不用下拉；样式与只读 AppTextField 一致。
                    Rectangle {
                        width: parent.width
                        height: 34
                        radius: Theme.radiusSm
                        color: Theme.surfaceAlt
                        border.width: Theme.lineThin
                        border.color: Theme.border

                        Text {
                            anchors.left: parent.left
                            anchors.leftMargin: Theme.spacingMd
                            anchors.verticalCenter: parent.verticalCenter
                            text: "PotPlayer"
                            color: Theme.textSecondary
                            font.pixelSize: Theme.fontMd
                        }
                    }
                }

                FormRow {
                    width: parent.width
                    label: "播放器路径"
                    Row {
                        width: parent.width
                        spacing: Theme.spacingMd

                        AppTextField {
                            id: playerField
                            objectName: "playerField"
                            // 由 refreshPlayerFields() 回填；不能绑 getValue，否则保存后会被旧值刷掉。
                            width: parent.width - browsePlayerBtn.width - Theme.spacingMd
                        }
                        AppButton {
                            id: browsePlayerBtn
                            text: "浏览…"
                            onClicked: {
                                var p = settingsBridge.pickFile(
                                            "选择 PotPlayer", playerField.text)
                                if (p)
                                    playerField.text = p
                            }
                        }
                    }
                }

                FormRow {
                    width: parent.width
                    label: "全屏快捷键"
                    // 说明走 FormRow 内置的 `?` 弹窗
                    hint: "播放前把 PotPlayer 切成真全屏用的快捷键，"
                          + "必须与 PotPlayer 里绑定的一致（默认 alt+enter）。\n\n"
                          + "为什么必须全屏：\n"
                          + "小黄鸭的捕获按「捕获那一刻的窗口尺寸」出画 —— 窗口化"
                          + "会出现黑边、最大化会帧数极不稳定，只有真全屏"
                          + "（覆盖任务栏）才能拿到正常帧数。\n\n"
                          + "怎么填：\n"
                          + "点一下输入框，然后直接在键盘上按出组合键即可，不用手打。"
                          + "按下最后一个键就自动完成；按 Esc 取消。\n\n"
                          + "怎么核对：\n"
                          + "PotPlayer 里按 F5 →「基本」→「快捷键」，搜「全屏」看它"
                          + "绑的是哪组键。不一致的话按了没反应，"
                          + "表现为「插帧一直不开」。\n\n"
                          + "触发顺序：\n"
                          + "① 启动 PotPlayer 并开始播放\n"
                          + "② 按「全屏快捷键」\n"
                          + "③ 等「全屏后等待」秒\n"
                          + "④ 按「插帧快捷键」\n"
                          + "第 ③ 步存在的原因见「全屏后等待」那一行的说明。"
                    ShortcutRecorder {
                        id: fullscreenShortcutField
                        objectName: "fullscreenShortcutField"
                        // 由 refreshPlayerFields() 回填
                        width: parent.width
                        placeholder: "点击后按下组合键"
                    }
                }

                FormRow {
                    width: parent.width
                    label: "小黄鸭路径"
                    Row {
                        width: parent.width
                        spacing: Theme.spacingMd

                        AppTextField {
                            id: lsField
                            objectName: "lsField"
                        text: root.getValue("general.ls_path", "")
                            width: parent.width - browseLsBtn.width - Theme.spacingMd
                        }
                        AppButton {
                            id: browseLsBtn
                            text: "浏览…"
                            onClicked: {
                                var p = settingsBridge.pickFile("选择 Lossless Scaling", lsField.text)
                                if (p)
                                    lsField.text = p
                            }
                        }
                    }
                }
            }

            // ==================== 启动器与监控 ====================
            Column {
                width: parent.width
                spacing: Theme.spacingLg

                SectionHeader {
                    width: parent.width
                    title: "启动器与监控"
                    hint: "播放前自动启动小黄鸭插帧；进度达阈值时自动标记看过"
                }

                FormRow {
                    width: parent.width
                    label: "插帧"
                    CheckBoxLine {
                        id: enableLsBox
                        objectName: "enableLsBox"
                        checked: root.getBool("launcher.enable_ls", true)
                        text: checked
                              ? "播放前启用小黄鸭插帧"
                              : "已关闭（播放前不启用小黄鸭插帧）"
                    }
                }

                FormRow {
                    width: parent.width
                    label: "插帧快捷键"
                    // 说明走 FormRow 内置的 `?` 弹窗（与相邻各行同一交互）
                    hint: "起播后要发给小黄鸭（Lossless Scaling）的「缩放开关」快捷键。\n\n"
                          + "怎么填：\n"
                          + "点一下输入框，然后直接在键盘上按出组合键即可，不用手打。"
                          + "按下最后一个键就自动完成；按 Esc 取消。\n\n"
                          + "要按成什么：\n"
                          + "必须与小黄鸭里的绑定一致 —— 打开小黄鸭 →「设置」"
                          + "→ 快捷键 →「缩放」，看它绑的是哪组键，这里就按哪组。"
                          + "各版本默认值不同，以你机器上的为准。\n\n"
                          + "推荐组合：\n"
                          + "尽量用组合键（两个以上键同时按），并避开常用软件的"
                          + "全局热键。例如 ctrl+alt+p 。\n\n"
                          + "不要用的键：\n"
                          + "ctrl+alt+l —— 那是 QQ 的「锁定 QQ」全局热键，"
                          + "会被 QQ 抢先注册，小黄鸭也注册不上"
                          + "。\n\n"
                          + "小提示：\n"
                          + "应用会先按「全屏快捷键」、再等「全屏后等待」，"
                          + "最后才发这个键 —— 顺序反了捕获会失效，"
                          + "详见「全屏后等待」那一行的说明。"
                    ShortcutRecorder {
                        id: lsShortcutField
                        objectName: "lsShortcutField"
                        value: root.getValue("launcher.ls_shortcut", "")
                        width: parent.width
                        placeholder: "点击后按下组合键"
                    }
                }

                // 「全屏快捷键」在「路径」区的播放器档案里：与路径必须成对改。

                FormRow {
                    width: parent.width
                    label: "全屏后等待"
                    hint: "「全屏后等待」是做什么的？\n\n"
                          + "播放器达到全屏尺寸后，可能仍在切换渲染模式。"
                          + "此时过早就发送插帧快捷键，小黄鸭虽然当场抓到了窗口，"
                          + "但随后的渲染模式切换会让捕获失效 —— "
                          + "表现为「全屏后右上角有帧数，一开始播放就没了」。\n\n"
                          + "这个等待就是为了让渲染模式切换完成后再发插帧键。"
                          + "机器较慢或播放器启动慢时可调大。\n\n"
                          + "「为什么必须先全屏」「怎么核对播放器的全屏键」"
                          + "见上面「路径 → 全屏快捷键」那一行的说明。"
                    NumberStepper {
                        id: fullscreenSettleField
                        objectName: "fullscreenSettleField"
                        value: root.getFloat("launcher.fullscreen_settle", 3.0)
                        minimum: 0
                        maximum: 10
                        step: 0.5
                        decimals: 1
                        suffix: "秒"
                    }
                }

                FormRow {
                    width: parent.width
                    label: "轮询间隔"
                    NumberStepper {
                        id: pollIntervalField
                        objectName: "pollIntervalField"
                        value: root.getFloat("monitor.poll_interval", 3)
                        minimum: 1
                        maximum: 60
                        step: 1
                        suffix: "秒"
                    }
                }

                FormRow {
                    width: parent.width
                    label: "自动标记进度"
                    hint: "「自动标记进度」是做什么的？\n\n"
                          + "播放进度达到这个比例时，自动把当前这一集标记为"
                          + "「看过」（并同步到 Bangumi，见上方「自动上传」）。"
                          + "默认值 0.9 表示看到 90% 就算看完，可按需调整。\n\n"
                          + "为什么不是 100%：\n"
                          + "片尾曲、下集预告往往还占几分钟，等真正播完会"
                          + "错过「看到最后一刻」这种情况；而设成 0.9 左右时，"
                          + "通常已经越过正片。越接近 1.0 判定越严格。\n\n"
                          + "暂停在结尾不算：\n"
                          + "只有播放位置仍在向前推进才算达成；暂停不动、"
                          + "或者把进度条拖到结尾只跳一次，都不会触发。"
                    NumberStepper {
                        id: thresholdField
                        objectName: "thresholdField"
                        value: root.getFloat("monitor.mark_progress", 0.9)
                        minimum: 0
                        maximum: 1.0
                        step: 0.01
                        decimals: 3
                        // 不写死宽度：与相邻行保持同宽
                    }
                }

                FormRow {
                    width: parent.width
                    label: "退出播放器"
                    hint: "开启后，进度达到「退出播放器进度」时会：\n\n"
                          + "① 关闭 PotPlayer（等同于点它的 ×，会正常收尾）；\n"
                          + "② 把本软件提到最前，接着挑下一集。\n\n"
                          + "与「自动标记进度」相互独立：达到「自动标记进度」只标记看过，"
                          + "关闭播放器要等进度达到「退出播放器进度」（默认 0.94，即 94%）。\n\n"
                          + "重看已经看过的集也会生效（已标过的集不会重复标记）。\n\n"
                          + "默认关闭：到达进度但还想把片尾看完很常见，"
                          + "关掉播放器应由你决定。"
                    CheckBoxLine {
                        id: exitPlayerOnTriggerBox
                        objectName: "exitPlayerOnTriggerBox"
                        checked: root.getBool(
                            "monitor.exit_player_enabled", false)
                        text: checked
                              ? "退出播放器并把本软件显示到最前"
                              : "已关闭（只标记看过，不退出播放器）"
                    }
                }

                FormRow {
                    width: parent.width
                    label: "退出播放器进度"
                    // 开关关闭时整行置灰但保留显示；值仍随 collect() 保存，重开开关后原值还在。
                    enabled: exitPlayerOnTriggerBox.checked
                    hint: "播放进度达到这个比例时，关闭 PotPlayer 并把本软件提到最前。\n\n"
                          + "默认值 0.94 表示看到 94% 就关闭播放器，可按需调整。\n\n"
                          + "注意：若小于「自动标记进度」，播放器会在本集被标记为看过之前"
                          + "就关闭，这一集可能不会被标记看过 —— 保存设置时会弹窗提醒。"
                    NumberStepper {
                        id: exitPlayerProgressField
                        objectName: "exitPlayerProgressField"
                        value: root.getFloat("monitor.exit_player_progress", 0.94)
                        minimum: 0
                        maximum: 1.0
                        step: 0.01
                        decimals: 3
                    }
                }
            }

            // ==================== 扫描与匹配 ====================
            Column {
                width: parent.width
                spacing: Theme.spacingLg

                SectionHeader {
                    width: parent.width
                    title: "扫描与匹配"
                    hint: "季数识别与匹配阈值改动后需重新扫描"
                }

                FormRow {
                    width: parent.width
                    label: "匹配阈值"
                    hint: "分数低于此值转手动确认"
                    Row {
                        spacing: Theme.spacingMd
                        NumberStepper {
                            id: acceptScoreField
                            objectName: "acceptScoreField"
                            value: root.getFloat("scanner.accept_score", 60)
                            minimum: 0
                            maximum: 200
                            step: 5
                            width: 140
                        }
                        Text {
                            anchors.verticalCenter: parent.verticalCenter
                            text: "与第二名的差距"
                            color: Theme.textTertiary
                            font.pixelSize: Theme.fontSm
                        }
                        NumberStepper {
                            id: acceptGapField
                            objectName: "acceptGapField"
                            value: root.getFloat("scanner.accept_gap", 30)
                            minimum: 0
                            maximum: 200
                            step: 5
                            width: 140
                        }
                    }
                }

                // 排名自动刷新间隔。
                FormRow {
                    width: parent.width
                    label: "排名刷新间隔"
                    hint: "海报墙「按排名」排序用的数据多久刷新一次。\n\n"
                          + "排名是 Bangumi 站内的名次（1、2、3…），"
                          + "会随收藏人数变化小幅浮动 —— 每个条目一次请求，"
                          + "上百部时一轮要一两分钟（后台跑，不卡界面）。\n\n"
                          + "7 天足够；填 0 = 不自动刷新，"
                          + "只在海报墙「排序」面板里手动点。"
                    Row {
                        spacing: Theme.spacingMd

                        NumberStepper {
                            id: rankRefreshField
                            objectName: "rankRefreshField"
                            value: root.getFloat("library.rank_refresh_days", 7)
                            minimum: 0
                            maximum: 365
                            step: 1
                            width: 140
                        }
                        Text {
                            anchors.verticalCenter: parent.verticalCenter
                            text: "天（0 = 只手动刷新）"
                            color: Theme.textTertiary
                            font.pixelSize: Theme.fontSm
                        }
                    }
                }

                FormRow {
                    width: parent.width
                    label: "附加内容显示"
                    // 最外层开关：关闭后附加内容整条不入库，extraNumbering 随之置灰。
                    hint: "关闭后 SP / OVA / NCOP / 特典等附加内容不显示在集数列表里"
                    CheckBoxLine {
                        id: extraShowBox
                        objectName: "extraShowBox"
                        checked: root.getBool("scanner.extra_show", true)
                        text: checked
                              ? "启用（关闭后附加内容完全不显示，仅保留正片）"
                              : "已关闭（附加内容完全不显示，仅保留正片）"
                        // 关闭时联动置灰下面的编号开关
                        onToggled: function (checked) {
                            root.setValue("scanner.extra_show", checked)
                        }
                    }
                }

                FormRow {
                    width: parent.width
                    label: "附加内容独立编号"
                    // Bangumi 集数接口只返回正片，附加内容只能用文件名做标签（SP01 / OVA01，保留前导零）。
                    hint: "SP/OVA/NCOP/特典等按文件名显示（SP01、OVA01…），排在正片之后"
                    CheckBoxLine {
                        id: extraNumberingBox
                        objectName: "extraNumberingBox"
                        checked: root.getBool("scanner.extra_numbering", true)
                        // 外层关闭时置灰；值保留，重新打开即恢复。
                        // 绑定控件当前状态而非已保存值，未保存时也能立即联动。
                        enabled: extraShowBox.checked
                        text: checked
                              ? "启用（关闭后附加内容在正片之后顺延编号）"
                              : "已关闭（附加内容在正片之后顺延编号）"
                    }
                }

                FormRow {
                    width: parent.width
                    label: "集数按顺序对应"
                    // 兜底配对（scanner._align_by_order）：数量一致下的猜测，命中条目详情页会提示。
                    hint: "本地编号与官方对不上但集数数量一致时按顺序配对；命中条目打开详情页会有黄色提示"
                    CheckBoxLine {
                        id: epAlignOrderBox
                        objectName: "epAlignOrderBox"
                        checked: root.getBool("scanner.ep_align_order", true)
                        text: checked
                              ? "启用（关闭后对不上号的集保持本地编号，标题用文件名）"
                              : "已关闭（对不上号的集保持本地编号，标题用文件名）"
                    }
                }
            }

            // ==================== qBittorrent ====================
            Column {
                width: parent.width
                spacing: Theme.spacingLg

                SectionHeader {
                    width: parent.width
                    title: "qBittorrent（订阅下载）"
                    hint: "用于把 RSS 命中的新集推送到 qBittorrent 下载"
                }

                FormRow {
                    width: parent.width
                    label: "Web UI 地址"
                    AppTextField {
                        id: qbHostField
                        objectName: "qbHostField"
                        text: root.getValue("qbittorrent.host", "")
                        width: parent.width
                        placeholder: "127.0.0.1"
                    }
                }

                // 端口用手打输入框而非 NumberStepper（步进跨端口不实用），宽度只留 5 位数；
                // selectAllOnFocus 点进来整段选中；取值与夹取在 collect() 里做。
                FormRow {
                    width: parent.width
                    label: "Web UI 端口"
                    AppTextField {
                        id: qbPortField
                        objectName: "qbPortField"     // 探针/诊断脚本按这个名字找，别改
                        text: String(Math.round(root.getFloat("qbittorrent.port", 8080)))
                        width: 120
                        placeholder: "8080"
                        selectAllOnFocus: true
                    }
                }

                FormRow {
                    width: parent.width
                    label: "用户名"
                    AppTextField {
                        id: qbUserField
                        objectName: "qbUserField"
                        text: root.getValue("qbittorrent.username", "")
                        width: parent.width
                        placeholder: "admin"
                    }
                }

                FormRow {
                    width: parent.width
                    label: "密码"
                    AppTextField {
                        id: qbPassField
                        objectName: "qbPassField"
                        text: root.getValue("qbittorrent.password", "")
                        width: parent.width
                        echoPassword: true
                    }
                }

                // ---- 按需启动 ----
                // qBittorrent 的 GUI 与 Web UI 同进程，退出后连不上、新集只能待确认；
                // 填路径并开启后，下发前自动拉起（QbClient.ensure_running）。
                FormRow {
                    width: parent.width
                    label: "程序路径"
                    hint: "qBittorrent 主程序的完整路径。"
                          + "<br><br><b>为什么要填：</b><br>"
                          + "qBittorrent 的桌面窗口和 Web UI 是<b>同一个进程</b>，"
                          + "从托盘「退出」后 Web UI 也会一起关闭，本程序就"
                          + "连不上了。填好路径并开启下面那项后，"
                          + "<b>需要在下载时会自动帮你启动它</b>。"
                          + "<br><br>留空 = 不自动启动（只在下发失败时给出提示）。"
                    Row {
                        width: parent.width
                        spacing: Theme.spacingMd

                        AppTextField {
                            id: qbExeField
                            objectName: "qbExeField"
                            text: root.getValue("qbittorrent.exe_path", "")
                            width: parent.width - browseQbExeBtn.width
                                    - Theme.spacingMd
                            // 不写示例路径，避免看起来像已填值
                            placeholder: "点击「浏览…」选择"
                        }
                        AppButton {
                            id: browseQbExeBtn
                            text: "浏览…"
                            onClicked: {
                                var p = settingsBridge.pickFile("选择 qBittorrent",
                                                                qbExeField.text)
                                if (p)
                                    qbExeField.text = p
                            }
                        }
                    }
                }

                FormRow {
                    width: parent.width
                    label: "按需启动"
                    hint: "开启后，下发新集时若连不上 qBittorrent，"
                          + "会自动用上面的路径把它启动起来，等它就绪再下发。"
                          + "<br><br>已经开着的话<b>不会重复启动</b>；"
                          + "一次轮询里只尝试一次。"
                          + "<br>关闭 = 不自动启动（保持原样，只在失败时提示原因）。"
                    CheckBoxLine {
                        id: qbAutoStartBox
                        objectName: "qbAutoStartBox"
                        checked: root.getBool("qbittorrent.auto_start", false)
                        text: checked
                              ? "连不上时自动启动 qBittorrent"
                              : "已关闭（连不上时不自动启动 qBittorrent）"
                    }
                }
            }

            // ==================== RSS ====================
            Column {
                width: parent.width
                spacing: Theme.spacingLg

                SectionHeader {
                    width: parent.width
                    title: "RSS 订阅"
                    hint: "定时抓取订阅源，按规则判定是否下发下载"
                }

                // 自动轮询开关同时管「启动时检查」与「定时轮询」：
                // 只关其一会让用户看到「关了还在自动下」，故一并关掉。
                FormRow {
                    width: parent.width
                    label: "自动轮询"
                    hint: "开启后：程序启动时立即检查一次，之后每隔「轮询间隔」自动检查。\n\n"
                          + "关闭后：完全不自动检查，只在你点「立即检查」时抓取一次（订阅页右上角）。\n\n"
                          + "注意：关掉它并不会停止 qBittorrent 里已经在下载的任务。"
                    CheckBoxLine {
                        id: rssPollOnStartBox
                        objectName: "rssPollOnStartBox"
                        checked: root.getBool("rss.poll_on_start", true)
                        text: checked
                              ? "启动时检查并定时轮询"
                              : "已关闭（仅手动点「立即检查」时抓取）"
                    }
                }

                FormRow {
                    width: parent.width
                    label: "轮询间隔"
                    NumberStepper {
                        id: rssPollField
                        objectName: "rssPollField"
                        value: root.getFloat("rss.poll_interval", 30)
                        minimum: 5
                        maximum: 720
                        step: 5
                        suffix: "分钟"
                        width: 180
                        // 自动轮询关闭时置灰；值仍随 collect() 保存，重开开关后原值还在。
                        enabled: rssPollOnStartBox.checked
                    }
                }

                FormRow {
                    width: parent.width
                    label: "自动下载"
                    CheckBoxLine {
                        id: rssAutoBox
                        objectName: "rssAutoBox"
                        checked: root.getBool("rss.auto_download", false)
                        text: checked
                              ? "启用自动下载（关闭时命中新集仅入库为待确认）"
                              : "已关闭（命中新集仅入库为待确认）"
                    }
                }
            }
        }
    }

    // ==================== 字体：添加 / 重命名 ====================
    FontDialog {
        id: fontDialog
        objectName: "fontDialog"
        onCompleted: function (mode, family, name, fontId) {
            root.loadFontOptions()
            if (mode === "add") {
                // 添加成功后立刻在下拉里选中（内存值），落盘仍等「保存」。
                root.setValue("ui.font_family", String(family || ""))
                root.statusMessage("已添加字体：" + name)
            } else {
                root.statusMessage("已重命名字体：" + name)
            }
        }
    }

    // ==================== 字体：删除确认 ====================
    FontDeleteDialog {
        id: fontDeleteDialog
        objectName: "fontDeleteDialog"
        onConfirmed: function (fontId) {
            root.deleteFont(fontId)
        }
    }

    // ==================== Token 获取说明弹窗 ====================
    Dialog {
        id: tokenDialog
        modal: true
        anchors.centerIn: parent
        width: 520
        padding: Theme.spacingXl
        title: "如何获取 Access Token"

        background: Rectangle {
            color: Theme.surfaceBg
            border.width: Theme.lineThin
            border.color: Theme.border
            radius: Theme.radiusMd
        }

        contentItem: Column {
            width: parent.width
            spacing: Theme.spacingMd

            Text {
                width: parent.width
                text: "在浏览器中打开以下地址，登录 Bangumi 后即可生成个人 Access Token："
                color: Theme.textPrimary
                font.pixelSize: Theme.fontMd
                wrapMode: Text.WordWrap
            }

            // 可点击的地址（选中复制 + 一键打开）
            Rectangle {
                width: parent.width
                height: 38
                radius: Theme.radiusSm
                color: Theme.surfaceAlt
                border.width: Theme.lineThin
                border.color: Theme.border

                Text {
                    id: tokenUrl
                    anchors.left: parent.left
                    anchors.leftMargin: Theme.spacingMd
                    anchors.verticalCenter: parent.verticalCenter
                    width: parent.width - openTokenBtn.width - Theme.spacingLg
                    text: "https://next.bgm.tv/demo/access-token"
                    color: Theme.accent
                    font.pixelSize: Theme.fontSm
                    elide: Text.ElideRight
                    // 用 Text + 一键打开按钮，不引入 TextEdit 只为可选中复制
                }

                AppButton {
                    id: openTokenBtn
                    anchors.right: parent.right
                    anchors.rightMargin: 4
                    anchors.verticalCenter: parent.verticalCenter
                    height: 30
                    text: "打开"
                    onClicked: Qt.openUrlExternally(
                                   "https://next.bgm.tv/demo/access-token")
                }
            }

            Text {
                width: parent.width
                text: "注意事项：\n"
                      + "1. 生成时只勾下面这两项权限，其余都不用勾：\n"
                      + "     · 「获取用户收藏」read:collection —— 拉取在看 / 收藏列表与逐集记录\n"
                      + "     · 「修改用户收藏」write:collection —— 标记看过、改收藏状态、自动完结\n"
                      + "   少勾任何一项都会失败：没有读权限拉不到列表，没有写权限标记会报 403。\n"
                      + "2. Token 会过期：日志里出现 401、或状态栏提示「Token 已过期"
                      + "或无效」时，回到这里重新生成一个填上即可（本地观看记录"
                      + "不会丢，换好后在「动态」页点「上传」补传）。\n"
                      + "3. 生成的 Token 只显示一次，请及时复制保存。\n"
                      + "4. 下方「用户 ID」栏留空即可 —— 程序会用 Token 自动解析。"
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSm
                lineHeight: 1.5
                wrapMode: Text.WordWrap
            }

            Row {
                anchors.right: parent.right

                AppButton {
                    text: "知道了"
                    variant: "primary"
                    onClicked: tokenDialog.close()
                }
            }
        }
    }


    // ==================== 退出播放器进度过小的提醒弹窗 ====================
    Dialog {
        id: exitProgressWarnDialog
        objectName: "exitProgressWarnDialog"
        modal: true
        anchors.centerIn: parent
        width: 480
        padding: Theme.spacingXl
        title: "退出播放器进度过小"

        background: Rectangle {
            color: Theme.surfaceBg
            border.width: Theme.lineThin
            border.color: Theme.border
            radius: Theme.radiusMd
        }

        contentItem: Column {
            width: parent.width
            spacing: Theme.spacingMd

            Text {
                width: parent.width
                text: "「退出播放器进度」（"
                      + root._pct(exitPlayerProgressField.value) + "）"
                      + "小于「自动标记进度」（"
                      + root._pct(thresholdField.value) + "）。\n\n"
                      + "这样播放器会在本集被标记为看过之前就关闭，"
                      + "这一集可能不会被标记看过。\n\n"
                      + "建议把「退出播放器进度」调得不低于「自动标记进度」，"
                      + "或点「返回修改」。"
                color: Theme.textPrimary
                font.pixelSize: Theme.fontMd
                lineHeight: 1.4
                wrapMode: Text.WordWrap
            }

            Row {
                anchors.right: parent.right
                spacing: Theme.spacingMd

                AppButton {
                    objectName: "exitProgressWarnCancelBtn"
                    text: "返回修改"
                    variant: "primary"
                    onClicked: exitProgressWarnDialog.close()
                }

                AppButton {
                    objectName: "exitProgressWarnAcceptBtn"
                    text: "仍然保存"
                    onClicked: {
                        exitProgressWarnDialog.close()
                        root._doSave()
                    }
                }
            }
        }
    }

    // ==================== 底部操作栏（固定，不随滚动）====================
    // 只让按钮自身成为浮层，不铺整条全宽实色背景。
    Row {
        id: actionBar
        anchors.right: parent.right
        anchors.rightMargin: Theme.pagePadding
        // 底边与悬浮导航下沿对齐，按钮组整体在导航上方
        anchors.bottom: parent.bottom
        anchors.bottomMargin: Theme.navBottomMargin + Theme.navPillHeight + 8
        spacing: Theme.spacingMd

        AppButton {
            text: "扫描"
            variant: "primary"
            onClicked: root.scan()
        }
        AppButton {
            text: "保存"
            variant: "primary"
            onClicked: root.save()
        }
    }
}
