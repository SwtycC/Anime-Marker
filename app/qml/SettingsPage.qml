import QtQuick
import QtQuick.Controls

// 设置页：Bangumi / 路径 / 启动器 / 监控 / 扫描与匹配 / qBittorrent / RSS / 界面。
//
// 数据流：
//   进入页面 → settingsBridge.getAll() → 填充各控件
//   点「保存」→ 组装 values 字典 → settingsBridge.saveAll(values)
//
// 「界面」区块是唯一即时生效的部分（主题），其余需保存后由
// QmlApp 重建依赖服务。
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
    ///
    /// **不能在控件上直接绑 getValue**：那样用户改完路径点保存，
    /// `save()` 之后 `loadConfig()` 会把字段刷回配置里的旧值。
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

        // 保存过的字体文件被删了：下拉会退回「系统默认」（见 FontComboBox
        // 的 indexOfFamily），但 cfg 里还留着旧族名 —— 不纠正的话界面显示
        // 「系统默认」、点保存却把那个不存在的族名又写回去。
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

    /// 滚动到指定控件（按 objectName）并短暂高亮 —— 详情页黄色警示
    /// 「点击前往设置关闭」的落地动作：不止切到设置页，还要直接落到
    /// 那个开关上，省得用户在一长串表单里自己找。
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

        // **必须等到布局真正算完**。
        //
        // 本页平时被 StackLayout 藏着，点击浮条那一刻才把 visible 打开，
        // 此时 `FormRow` 的 `width: parent.width` 之类绑定**还没重新求值**
        // —— 立刻读 w.width 拿到的是「按内容撑开的隐式宽度」，比表单宽
        // 得多，框于是横跨整行、左边还溢出到页面外。
        //
        // `Qt.callLater` / `Timer(0)` 都**不保证布局已 polish**（它们只
        // 表示"本帧事件循环稍后"），所以两层 callLater 也修不了。
        //
        // 可靠时机是**窗口真正渲染完一帧**：把测量工作挂到 window 的
        // `afterRendering` 上（渲染后几何必定已定），触发一次就断开关联。
        // 这是"等布局稳定"最硬的保证，不依赖任何时序猜测。
        root._pendingReveal = w
        var win = root.Window.window
        if (win) {
            win.afterRendering.connect(root._onAfterRendering)
            // 主动请求一帧：窗口若空闲（无动画）不会自己重绘，
            // 不请求的话 afterRendering 可能永远不来
            win.requestUpdate()
        } else {
            // 极端情况（页面被单独加载、没有所属窗口）：退回定时器兜底
            revealTimer.target = w
            revealTimer.restart()
        }
        return true
    }

    /// revealField 待定位的目标控件（等下一帧渲染完成后消费，见上）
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

    /// 无窗口时的兜底定时器（正常路径不走这里）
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

    /// revealField 的后半段：在布局稳定后滚动到目标。
    ///
    /// 调用控件自带的 `flash()`（见 CheckBoxLine.qml）—— 高亮矩形
    /// 锚在轨道与文字上，天然贴合本体，外部不需要知道任何尺寸。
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
            // 字体下拉：family 为空串 = 系统默认。
            // **只改 cfg**，让它经绑定传给 currentFamily —— 直接给
            // currentFamily 赋值会断开 `currentFamily: root.getValue(...)`
            // 的绑定，之后上传 / 重新读配置都再也同步不上。
            root.setValue("ui.font_family", String(value))
        } else if (tn.indexOf("ShortcutRecorder") >= 0) {
            // 录制组件没有 text 属性，写 value（诊断脚本用它模拟"手打"）
            w.value = String(value)
        } else {
            w.text = String(value)
        }
        return true
    }

    // 当前主题色 / 模式（用于界面区块的即时切换）
    function setValue(key, value) {
        // **必须换一个新对象**：把同一个对象引用赋回 var 属性时，
        // QML 认为值没变、不发 cfgChanged —— 绑定了 `root.cfg` 的
        // fontCombo.currentFamily 就不会跟着更新（上传完字体选不中新项）。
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

    /// 只保存**一个键**（点选即生效的开关用）。
    ///
    /// 这里只提交当前这一项，其余保持原样。
    function saveOne(key, value) {
        if (typeof settingsBridge === "undefined" || !settingsBridge) {
            root.statusMessage("设置桥接不可用")
            return false
        }
        var v = {}
        v[key] = value
        var ok = settingsBridge.saveAll(v)
        // **不调 loadConfig()**：那会把所有输入框重置成库里的值，
        // 用户正在别处编辑的内容会被清掉。cfg 缓存由调用方的
        // `setValue()` 负责更新（它才是 QML 里改 var 属性的正确姿势）。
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

    /// 删除用户上传的字体（由删除确认小窗回调）。
    ///
    /// 两种"正在用"要分开处理：
    ///   ① 只是**界面上选中了**（还没保存）→ 把内存里的选择退回系统默认；
    ///   ② **已经保存并在用** → 立刻把 `ui.font_family` 写空并应用系统默认。
    /// 不做 ② 的话，文件已经删了、界面还在显示那个字体，直到下次保存 /
    /// 重启才会变，用户会以为没删干净。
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
                root.statusMessage("字体已删除，但恢复系统默认失败（详见日志）")
            } else if (selection === family) {
                root.statusMessage("已删除字体「" + name
                                   + "」，当前字体恢复为系统默认")
            } else {
                // 用户还选了别的字体但没保存：已保存/正在用的那份恢复
                // 系统默认，界面上的待保存选择保持不动。
                root.statusMessage("已删除字体「" + name
                                   + "」，已保存的字体恢复为系统默认")
            }
        } else {
            root.statusMessage("已删除字体：" + name)
        }
    }

    // ---- 保存 ----
    function collect() {
        var v = {}
        // Bangumi
        var tokenNow = tokenField.text.trim()
        v["bangumi.token"] = tokenNow
        // username 栏是只读的（由 Token 解析后回填，见 detectUsername）。
        // 它**不直接从输入框提交**，但要处理"Token 变了"这一情况：
        //
        //   Token 可能换成了另一个账号 —— 此时旧的 username 必须一起清掉。
        //
        // 清空后在看页会自动走 `get_me()` 用新 Token 重新解析（见
        // inprogress.resolve_username 的 fallback 分支）。
        var savedToken = root.getValue("bangumi.token", "")
        if (tokenNow !== savedToken) {
            v["bangumi.username"] = ""
        }
        // 注意这里**不写 apiBaseField.text**：那一栏是只读的固定值，
        // 但旧 config.ini 里可能存着用户早先填过的其它地址 —— 必须由
        // 这里主动覆盖成官方地址，否则"界面上显示官方、实际还在用旧值"。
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
        // 录制组件暴露的属性名是 `value`（不是 `text`）——
        // 录制结果已是规范格式（小写、+ 连接），只需去掉首尾空白
        v["launcher.ls_shortcut"] = lsShortcutField.value.trim()
        v["launcher.fullscreen_settle"] = fullscreenSettleField.value
        // 监控
        v["monitor.poll_interval"] = pollIntervalField.value
        v["monitor.trigger_threshold"] = thresholdField.value
        v["monitor.exit_player_on_trigger"] = exitPlayerOnTriggerBox.checked
        // 扫描
        // 季数识别 / 多季展示**不再由界面提供**（改为固定方案，写在代码里），
        // 因此不参与 collect —— 否则这里引用已删除的控件会直接报错。
        v["scanner.accept_score"] = acceptScoreField.value
        v["scanner.accept_gap"] = acceptGapField.value
        // 排名自动刷新间隔（0 = 关闭；海报墙排序面板里仍可手动刷新）
        v["library.rank_refresh_days"] = rankRefreshField.value
        v["scanner.ep_align_order"] = epAlignOrderBox.checked
        v["scanner.extra_show"] = extraShowBox.checked
        v["scanner.extra_numbering"] = extraNumberingBox.checked
        // qBittorrent
        v["qbittorrent.host"] = qbHostField.text.trim() || "127.0.0.1"
        // 端口现在是**手打输入框**（不再是 NumberStepper），没有 min/max 兜底，
        // 非法值得在这里拦住：非数字/空 → 回默认 8080（同上面 host 的写法），
        // 越界 → 夹到 1..65535。注意提交的仍是**整数**（不是字符串）——
        // _to_ini_text 会把整数值的浮点写成 "8080"，而字符串会原样写进去。
        var port = parseInt(qbPortField.text.trim(), 10)
        v["qbittorrent.port"] = isNaN(port)
                                ? 8080
                                : Math.min(65535, Math.max(1, port))
        v["qbittorrent.username"] = qbUserField.text.trim()
        v["qbittorrent.password"] = qbPassField.text
        // 按需启动（v14）：路径 + 开关
        v["qbittorrent.exe_path"] = qbExeField.text.trim()
        v["qbittorrent.auto_start"] = qbAutoStartBox.checked
        // RSS
        v["rss.poll_on_start"] = rssPollOnStartBox.checked
        v["rss.poll_interval"] = rssPollField.value
        v["rss.auto_download"] = rssAutoBox.checked
        // 界面 · 海报宽度
        //
        // **必须在这里补上**：这个键以前**只读不写** —— 字段的值
        // 绑的是 `ui.poster_width`，白名单里也有它，但 collect() 从来不收集，
        // 于是「改宽度 → 保存」什么也没写盘。后果有两个，都很像"没反应"：
        //   ① 保存后 `save()` 会 `loadConfig()`，字段立刻被配置里的旧值
        //      （200）刷回去；
        //   ② 重开软件还是 200 —— 因为盘上从头到尾就是 200。
        // 而 Python 侧 `_apply_saved_theme()` 是**从配置里读**这个值再灌给
        // Theme 的，所以"点「保存」后立即重排"那句提示同样站不住。
        //
        // 不走「主题」那套即时保存（themeBridge）：主题是点一下就该变、没有
        // "保存"语义；海报宽度要重排整个海报墙，按标签上写的**跟保存一起生效**。
        v["ui.poster_width"] = posterWidthField.value
        // 字体：空串 = 系统默认。保存后由 QmlApp._rebuild_services →
        // FontBridge.apply_saved() 遍历窗口改 font.family（立即生效，
        // 不是重启生效）。用户上传的字体族名同样存这里。
        v["ui.font_family"] = root.getValue("ui.font_family", "")
        // 重复打开行为（单实例）：第二个进程读盘决定，保存后立即生效。
        v["ui.relaunch_behavior"] =
            String(root.getValue("ui.relaunch_behavior", "focus")) === "second"
            ? "second" : "focus"
        return v
    }

    function save() {
        if (typeof settingsBridge === "undefined" || !settingsBridge) {
            root.statusMessage("设置桥接不可用")
            return false
        }
        var ok = settingsBridge.saveAll(root.collect())
        root.statusMessage(ok ? "配置已保存" : "配置保存失败（详见日志）")
        if (ok)
            root.loadConfig()
        return ok
    }

    function saveAndScan() {
        if (!root.save())
            return
        settingsBridge.requestScan()
    }

    /// 用「当前输入框里的 Token」解析 username 并回填到「用户 ID」栏。
    ///
    /// 必要性：`/v0/users/{username}` 要的是 username 而不是昵称，
    /// 用户在设置页很难分辨该填哪个；一键解析能直接给出正确值。
    ///
    /// 注意传的是**输入框里的 Token** 而不是已保存的 Token ——
    /// 否则用户改了 Token 但还没保存时会解析出旧账号。
    function detectUsername() {
        if (typeof inprogress === "undefined" || !inprogress) {
            root.statusMessage("桥接不可用，无法检测")
            return
        }
        if (root.detecting) {
            return                      // 防连点（请求本身要几秒）
        }
        root.detecting = true
        // **异步**：早期这里同步等返回值，网络超时（没开代理时必然超时）
        // 会把界面卡死十几秒。
        // 结果由 inprogress.usernameResolved 信号回传，
        // 见下方 Connections。
        root._pendingToken = tokenField.text.trim()
        inprogress.resolveUsername(root._pendingToken)
    }

    /// 「检测」结果回传（异步）
    function _onUsernameResolved(ok, username, nickname, message) {
        root.detecting = false
        if (ok) {
            usernameField.text = username
            // 解析成功即落盘 —— username 栏已改为只读，不参与 collect()，
            // 这里是它**唯一**的写入路径（见 collect 里的说明）。
            //
            // 顺带把 Token 也存了：用户往往是"填好 Token → 点检测"，
            // 若只存 username 不存 Token，配置里就会出现"username 有值、
            // Token 为空"的半成品状态。
            //
            // 用**一次批量提交**而不是两次 saveOne：后者会各弹一条
            // 「已保存」提示、闪两下（saveOne 的注释里也说明了它只为
            // "单个开关"设计）。这里只提交这两项，不会误保存别处
            // 正在编辑的字段。
            if (typeof settingsBridge !== "undefined" && settingsBridge) {
                settingsBridge.saveAll({
                    "bangumi.token": root._pendingToken,
                    "bangumi.username": username
                })
                // 同步本地缓存：collect() 里靠 `savedToken` 判断"Token 是否
                // 变化"，缓存不同步会让下次「保存」误判为"换了 Token"
                // 而把刚解析出来的 username 又清掉。
                root.setValue("bangumi.token", root._pendingToken)
                root.setValue("bangumi.username", username)
            }
            root.statusMessage("已解析并保存：" + username
                               + (nickname ? "（" + nickname + "）" : ""))
        } else {
            // 失败：红框警告 + 不清空原有值（用户可能只是网络抖动）
            root.showTokenError(message || "Token 校验失败")
        }
    }

    /// 「检测」是否进行中（按钮禁用 + 文案变化，避免连点与"像卡住"）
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

    // 红色错误提示：位置与「已解析并保存」那条粉色浮条**一致**
    // （窗口顶部居中、距顶 14px，见 Main.qml 的 banner）。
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

        // 点击设置页空白处：让当前聚焦的输入框（AppTextField / NumberStepper）
        // 交出焦点、边框恢复原状 —— QML 里点击空白不会自动移走焦点。
        //
        // 实现要点（三条缺一不可）：
        //   1. 必须是 Flickable 的**直接子项**：空白处的 press 被 Flickable
        //      独占接收，挂在页面根上的 MouseArea / TapHandler 都收不到；
        //   2. height 取 contentHeight（内容坐标系，铺满整个可滚动区域），
        //      z:-1 压到表单之下 —— 点输入框 / 按钮时事件被它们拿走，
        //      这个 MouseArea 收不到，焦点不会被误清；
        //   3. onPressed 里**先清焦点再 accepted=false**：把事件交还给
        //      Flickable，空白处拖拽滚动不受影响。
        MouseArea {
            width: flick.width
            height: flick.contentHeight
            z: -1
            onPressed: function (mouse) {
                root.forceActiveFocus()
                mouse.accepted = false
            }
        }

        // 「前往设置」入口的定位高亮框（revealField 放置，见函数说明）。
        // Rectangle 本身不接收鼠标事件，盖在表单上不影响操作；
        // z:10 压过内容层，边框用主题色 —— 与浮条/选中态同一套视觉语言。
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

            /// 通用兜底：给**没有内置 flash()** 的控件（文本框、步进器…）
            /// 在内容坐标系里框出它的位置。
            /// 这些控件本来就不占满整行，用自身 width/height 是准确的。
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

        // 用 Column + 显式宽度，而不是 ColumnLayout。
        //
        // 原因：ColumnLayout 作为 Flickable 的直接子项时，其尺寸不由父级
        // Layout 驱动，子项的 `Layout.fillWidth` 得不到有效约束 。
        // 改用 Column + 每行显式 width 后布局稳定。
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

                // 重复打开（单实例）：由第二个进程读盘决定，见
                // utils/single_instance.py 与 [ui] relaunch_behavior。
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
                            // 只改内存里的待保存值；点「保存」才写盘
                            // （与字体、海报宽度同一语义）。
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
                    // **只读**（与 API 地址同样的处理，见下方 apiBaseField）：
                    // 该值由 Token 自动解析，不手填 —— 手填的 username 若
                    // 与 Token 不属于同一账号，会出现"读别人的收藏、往自己
                    // 账号写"的静默错位（见 inprogress.resolve_username 的
                    // 说明），这是最难排查的一类问题。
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
                            // 进行中：禁用 + 改文案（请求最长 10s，
                            // 没有反馈的话用户会以为点空了/卡死了）
                            text: root.detecting ? "检测中…" : "检测"
                            enabled: !root.detecting
                            onClicked: root.detectUsername()
                        }
                    }
                }

                FormRow {
                    width: parent.width
                    label: "API 地址"
                    // **只读**：程序只兼容 Bangumi 官方 API，不做镜像/自建
                    // 服务端的适配 —— 允许改的话，用户填一个非官方地址后
                    // 会得到各种难以归因的失败（字段缺失、鉴权方式不同、
                    // 返回结构不一致），排查成本远高于"直接不让改"。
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
                    // 留空时应用会用**系统代理**（requests 会读 Windows 的
                    // Internet 设置），所以"没填"不等于"没走代理"。
                    // 直连失败最常见的原因是：代理客户端的**分流规则**把
                    // bgm.tv 判给了直连（它是国内域名，常被国内规则集收录），
                    // 此时换节点无用 —— 要让 bgm.tv 走隧道的规则才管用。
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
                    // 这个数**只管显示**：动态页（本地 + Bangumi）首屏显示
                    // 最近 N 条，向下滚动或点「加载更多」每次再追加一页
                    // （一页至少 50 条）。
                    //
                    // **与同步范围彻底无关**：逐集记录的同步是"全量一次 +
                    // 之后增量"（按收藏状态与水位判断该重拉哪几部），
                    // 所以这里调大调小都不会多打或少打请求，也不会删数据。
                    // 说明全部收进 `?` 弹窗（见 FormRow 的说明）。
                    // 其中「0 = 关闭」原本是输入框右边的一行小字，也一并挪进来：
                    // 它属于"这个值怎么理解"，与其余说明是同一类信息。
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
                    // 语义有两半：**看完那一刻立即同步** + **失败后自动补传**
                    // （见 InProgressBridge.kickAutoUpload）。关掉之后：本地
                    // 记录照写（来源 tag 只有「本地」），什么时候上传由
                    // 「动态 → 上传」小窗决定 —— 差集与幂等由那边保证，
                    // 所以关掉**不会丢记录**，只是延迟同步。
                    hint: "看完一集后立即标记到 Bangumi；上传失败时（例如当时没开代理）"
                          + "会在启动、播放结束或改完设置后自动重试，直到传上去为止。\n\n"
                          + "关闭后只记本地，改用「动态 → 上传」手动补传 —— 记录不会丢。"
                    CheckBoxLine {
                        id: autoUploadBox
                        objectName: "autoUploadBox"
                        checked: root.getBool("bangumi.auto_upload", true)
                        text: "启用（失败后会在恢复联网时自动补传）"
                    }
                }

                // 「自动完结」（v15）：在看页追的番，每集都看过后
                // 自动把条目本身也标成「看过」，有 Token 时同步到 Bangumi。
                // 触发点在"某一集被标看过"之后（播放看完 / 详情页手动勾都算），
                // 判定是"看到第 N 集 ≥ 官方正片数"，不是"本地文件全看过"
                // （本地常常缺集，按文件判会把追到一半的误判成看完）。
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
                        text: "每集都看过后，自动把该动漫标记为「看过」"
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
                    // 只读展示：**不用下拉**（只有一个选项，下拉没有意义，
                    // 还会让人以为能切）。样式与只读的 AppTextField 一致：
                    // 浅底色 + 次级文字，提示"不可改"。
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
                            // 由 refreshPlayerFields() 回填
                            // （不能直接绑 getValue：那样用户改了路径一保存
                            //   就会被配置里的旧值刷掉，与其它行同一个道理）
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
                        text: "播放前启用小黄鸭插帧"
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

                // 「全屏快捷键」已移到上面「路径」区的播放器档案里 ——
                // 它跟播放器绑定，和路径必须成对改（见那里的说明）。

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
                    label: "触发阈值"
                    hint: "「触发阈值」是做什么的？\n\n"
                          + "播放进度达到这个比例时，自动把当前这一集标记为"
                          + "「看过」（并同步到 Bangumi，见上方「自动上传」）。"
                          + "默认值 0.93 表示看到 93% 就算看完，可按需调整。\n\n"
                          + "为什么不是 100%：\n"
                          + "片尾曲、下集预告往往还占几分钟，等真正播完会"
                          + "错过「看到最后一刻」这种情况；而设成 0.93 左右时，"
                          + "通常已经越过正片。越接近 1.0 判定越严格。\n\n"
                          + "暂停在结尾不算：\n"
                          + "只有播放位置仍在向前推进才算达成；暂停不动、"
                          + "或者把进度条拖到结尾只跳一次，都不会触发。"
                    NumberStepper {
                        id: thresholdField
                        objectName: "thresholdField"
                        value: root.getFloat("monitor.trigger_threshold", 0.93)
                        minimum: 0
                        maximum: 1.0
                        step: 0.01
                        decimals: 3
                        // 不写死宽度：与「全屏后等待」「轮询间隔」保持同宽
                    }
                }

                FormRow {
                    width: parent.width
                    label: "达到阈值后"
                    hint: "开启后，进度达到「触发阈值」时会：\n\n"
                          + "① 自动标记本集看过（已标过的集不重复标记）；\n"
                          + "② 关闭 PotPlayer（等同于点它的 ×，会正常收尾）；\n"
                          + "③ 把本软件提到最前，接着挑下一集。\n\n"
                          + "默认关闭：到达阈值但还想把片尾看完很常见，"
                          + "关掉播放器应由你决定。"
                    CheckBoxLine {
                        id: exitPlayerOnTriggerBox
                        objectName: "exitPlayerOnTriggerBox"
                        checked: root.getBool(
                            "monitor.exit_player_on_trigger", false)
                        text: "退出播放器并把本软件显示到最前"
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

                // 排名 / 评分自动刷新。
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
                    // **最外层的附加内容开关**：关掉后 SP / OVA / NCOP /
                    // 特典 / 予告… 这些文件在集数列表里**完全消失**
                    // （不是"换个编号显示"，是整条记录都不写）。
                    // 见 config.DEFAULTS 的 extra_show 与 ScanWorker 的说明。
                    // 它同时是下面「附加内容独立编号」的**前提** ——
                    // 关闭时那一行会置灰（见 extraNumberingBox 的 enabled）。
                    hint: "关闭后 SP / OVA / NCOP / 特典等附加内容不显示在集数列表里"
                    CheckBoxLine {
                        id: extraShowBox
                        objectName: "extraShowBox"
                        checked: root.getBool("scanner.extra_show", true)
                        text: "启用（关闭后附加内容完全不显示，仅保留正片）"
                        // 关闭时联动置灰下面的编号开关（见该行说明）
                        onToggled: function (checked) {
                            root.setValue("scanner.extra_show", checked)
                        }
                    }
                }

                FormRow {
                    width: parent.width
                    label: "附加内容独立编号"
                    // Bangumi 的集数接口只返回正片，所以 SP/OVA/NCOP 这类附加内容拿不到官方标题、
                    // 只能用文件名。但至少给它们**正确的显示标签**：
                    // 文件名写 `SP01` 就显示 `SP01`、写 `OVA01` 就显示
                    // `OVA01`（前导零也保留），并排在正片之后。
                    hint: "SP/OVA/NCOP/特典等按文件名显示（SP01、OVA01…），排在正片之后"
                    CheckBoxLine {
                        id: extraNumberingBox
                        objectName: "extraNumberingBox"
                        checked: root.getBool("scanner.extra_numbering", true)
                        // **联动置灰**：上面的「附加内容显示」一关，附加内容
                        // 根本不会入库，这里选"怎么编号"就没意义了，因此
                        // 禁用（CheckBoxLine 内部会整体降透明度 + 关掉鼠标
                        // 事件，见其 `enabled` 处理）。值本身保留，等外层
                        // 重新打开时原样恢复。
                        //
                        // 绑定读的是 `extraShowBox.checked`（控件当前状态）
                        // 而不是 root.cfg 里的值：用户改了还没点保存时，
                        // 置灰也应当立刻跟着变。
                        enabled: extraShowBox.checked
                        text: "启用（关闭后附加内容在正片之后顺延编号）"
                    }
                }

                FormRow {
                    width: parent.width
                    label: "集数按顺序对应"
                    // 兜底配对（scanner._align_by_order）：官方序号与本地
                    // 编号**完全对不上**、但集数数量一致时，按排序位置配对
                    // 并改用官方序号。本质是"数量一致下的猜测"，没有按号
                    // 匹配可靠 —— 命中的条目打开详情页会弹黄色提示。
                    hint: "本地编号与官方对不上但集数数量一致时按顺序配对；命中条目打开详情页会有黄色提示"
                    CheckBoxLine {
                        id: epAlignOrderBox
                        objectName: "epAlignOrderBox"
                        checked: root.getBool("scanner.ep_align_order", true)
                        text: "启用（关闭后对不上号的集保持本地编号，标题用文件名）"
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

                // 端口**不用 NumberStepper**：端口是个纯数字，
                // 加减按钮在这里没用（1 步进从 8080 挪到 9090 要点 1000 下），
                // 手打才是常态。样式与上面的「Web UI 地址」完全一致（同一个
                // AppTextField），只是宽度只给够 5 位数的窄框。
                //
                // `selectAllOnFocus`：点进来整段选中，一敲即替换（同 NumberStepper，
                // ）。取值与夹取在 collect() 里做。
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

                // ---- 按需启动（v14）----
                //
                // 背景：qBittorrent 的 GUI 与 Web UI 是**同一个进程** —— 从托盘
                // 「退出」后 Web UI 一起消失，本程序连不上，新集只能落成
                // 「待确认」（不丢，但要手动点）。填了路径并开启后，下发前会
                // 自动把它拉起来（见 QbClient.ensure_running）。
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
                            // 不写 placeholder 示例路径——
                            // 点「浏览…」选即可，示例反而像已填的值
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
                        text: "连不上时自动启动 qBittorrent"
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

                // 「启动时检查 / 自动轮询」开关。
                //
                // 它同时管两件事（原 `rss.poll_on_start` 只管第一件）：
                //   ① 程序启动后**立刻**检查一次；
                //   ② 之后按「轮询间隔」**周期性自动检查**。
                // 关掉 = 完全不动手，只在你点「立即检查」时才抓一次 ——
                // 这才符合"关了自动轮询"的直觉。若只关 ① 而保留 ②，
                // 用户会看到"启动时没查，过 30 分钟却自己下了一堆"，
                // 与"我把它关了"的预期相反。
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
                        text: "启动时检查并定时轮询"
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
                        // **联动置灰**：自动轮询关掉时，间隔
                        // 这个值就没有意义了 —— 留在可编辑状态会让用户
                        // 改了却发现没反应。
                        // 值仍然会随 collect() 一起保存，重新打开开关后
                        // 原来设的分钟数还在，不用重设。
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
                        text: "启用自动下载（关闭时命中新集仅入库为待确认）"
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
                // 与原先的上传一致：添加成功后立刻在下拉里选中（内存值），
                // 真正落盘 / 应用仍等用户点「保存」。
                root.setValue("ui.font_family", String(family || ""))
                root.statusMessage("已添加字体：" + name + "（点「保存」后生效）")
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
                    // 允许鼠标选中复制（TextEdit 才有 selectByMouse）
                    // 这里用 Text + 一键打开按钮，更省事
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


    // ==================== 底部操作栏（固定，不随滚动）====================
    //
    // 关键：**不要用整条全宽的实色 Rectangle**。
    // 现在改为只让按钮自身成为浮层，不铺背景。
    Row {
        id: actionBar
        anchors.right: parent.right
        anchors.rightMargin: Theme.pagePadding
        // 底边与悬浮导航下沿对齐，按钮组整体在导航上方
        anchors.bottom: parent.bottom
        anchors.bottomMargin: Theme.navBottomMargin + Theme.navPillHeight + 8
        spacing: Theme.spacingMd

        AppButton {
            text: "保存并扫描"
            variant: "primary"
            onClicked: root.saveAndScan()
        }
        AppButton {
            text: "保存"
            onClicked: root.save()
        }
    }
}
