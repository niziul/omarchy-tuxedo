// Tuxedo Tasks — todo.txt due-task widget for the omarchy bar.
//
// A scanner script (`scripts/todo_due.py`, pure python) reads the todo.txt that
// tuxedo resolves ($TODO_FILE, then $TODO_DIR/todo.txt, then
// ~/Documents/todo/todo.txt)
// and emits due/overdue tasks with projects, contexts, priority and created
// dates. This file is the orchestrator: it owns state, runs the scanner,
// fires notifications, hosts the bar pop-up (KeyboardPanel) with a task list
// and a settings view, and a standalone middle-click PanelWindow sharing the
// same TaskCard component.
//
// Left click opens the task list · right click settings · middle click a
// free-floating quickshell window. Keyboard works everywhere: ↑↓/jk select
// across open tasks AND the completed list, enter completes or restores,
// r refreshes, s toggles/saves settings, esc closes.

import QtQuick
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import Quickshell.Wayland
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Model.js" as Model
import "components"

Panel {
  id: root

  moduleName: "niziul.tuxedo"
  ipcTarget: "niziul.tuxedo"
  readonly property string pluginVersion: "1.4.0"
  readonly property string fgHex: {
    var c = root.fg
    function h(v) { var s = Math.max(0, Math.min(255, Math.round(v * 255))).toString(16); return s.length < 2 ? "0" + s : s }
    return "#" + h(c.r) + h(c.g) + h(c.b)
  }
  readonly property string logoSvgData: "data:image/svg+xml;utf8," + encodeURIComponent(
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 14 5' width='128' height='46' shape-rendering='crispEdges'><g fill='" + fgHex + "'>"
    + "<rect x='0' y='0' width='2' height='1'/><rect x='12' y='0' width='2' height='1'/>"
    + "<rect x='0' y='1' width='4' height='1'/><rect x='6' y='1' width='2' height='1'/><rect x='10' y='1' width='4' height='1'/>"
    + "<rect x='0' y='2' width='14' height='1'/>"
    + "<rect x='0' y='3' width='4' height='1'/><rect x='6' y='3' width='2' height='1'/><rect x='10' y='3' width='4' height='1'/>"
    + "<rect x='0' y='4' width='2' height='1'/><rect x='12' y='4' width='2' height='1'/>"
    + "</g></svg>")

  // --- state ------------------------------------------------------------
  property var tasks: []
  property var doneTasks: []
  property int overdueCount: 0
  property int todayCount: 0
  property bool settingsMode: false
  property bool winOpen: false
  property int panelCursor: 0
  property int winCursor: 0
  property var draftSettings: ({})
  property string settingsStatusText: ""
  property string lastScanRaw: ""
  property string digestFiredDate: ""
  // Selection ring only tracks the keyboard cursor while keyboard navigation
  // is actually in use — any mouse activity over the lists suspends it until
  // an arrow/j/k press brings it back.
  property bool keyboardMode: true

  // --- derived & theming --------------------------------------------------
  readonly property int dueCount: root.todayCount + root.overdueCount
  readonly property string stateFile: Quickshell.env("HOME") + "/.cache/tuxedo-plugin/notified.json"
  readonly property string settingsFile: Quickshell.env("HOME") + "/.cache/tuxedo-plugin/settings.json"
  readonly property string notifyBin: (Quickshell.env("OMARCHY_PATH") || "/usr/share/omarchy") + "/bin/omarchy-notification-send"

  // Follow the bar's foreground instead of theme tokens so cards read well
  // on translucent/translucent-tinted bars too.
  readonly property color fg: root.bar ? root.bar.foreground : Commons.Color.foreground
  readonly property color dim: Qt.rgba(fg.r, fg.g, fg.b, 0.62)
  readonly property string fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
  readonly property color overdueColor: "#f87171"
  readonly property color todayColor: "#4ade80"

  readonly property var sortedTasks: {
    var list = root.tasks.slice()
    list.sort(function(a, b) { return a.due < b.due ? -1 : (a.due > b.due ? 1 : 0) })
    return list
  }

  // Flat keyboard range: open tasks first, then the done rows — but only
  // while the done section is actually visible (setting + non-empty), since
  // hidden rows must never be reachable by j/k or enter.
  property int doneNavCount: 0
  readonly property int navTotal: root.sortedTasks.length + root.doneNavCount

  // --- scanning & notifications -------------------------------------------
  function refresh() {
    scanProc.command = [
      "python3", pathFromUrl(Qt.resolvedUrl("scripts/todo_due.py")), "scan",
      "--state-file", root.stateFile,
      "--projects", Model.filterList(setting("filterProjects", "")),
      "--notify-window-hours", String(24),
      "--done-limit", String(Math.round(Number(setting("doneTaskLimit", 10))))
    ]
    if (!scanProc.running) scanProc.running = true
  }

  function pathFromUrl(url) {
    var value = String(url || "")
    if (value.indexOf("file://") === 0)
      return decodeURIComponent(value.substring(7))
    return value
  }

  function onScan(raw) {
    lastScanRaw = raw
    var parsed = Model.parseScan(raw)
    root.tasks = parsed.tasks
    root.doneTasks = parsed.doneTasks
    root.overdueCount = parsed.overdueCount
    root.todayCount = parsed.todayCount
    updateDoneNavCount()

    if (setting("notifyOnDue", true) === true) {
      for (var i = 0; i < parsed.notify.length; i++) {
        var t = parsed.notify[i]
        sendNotification(
          t.overdue ? "Tuxedo: task overdue" : "Tuxedo: task due now",
          Model.shortLabel(t)
        )
      }
    }
    maybeDigest(parsed)
  }

  function sendNotification(title, body) {
    Quickshell.execDetached([root.notifyBin, title, body])
  }

  // Defense-in-depth: cap collected process output at 512 KB to guard against
  // a compromised or bloated scanner script filling the shell's memory.
  readonly property int maxStdioBytes: 524288
  function truncateStdio(raw) {
    var s = String(raw || "")
    return s.length > root.maxStdioBytes ? s.substring(0, root.maxStdioBytes) : s
  }

  function maybeDigest(parsed) {
    if (setting("digestEnabled", false) !== true) return
    var today = Qt.formatDate(new Date(), "yyyy-MM-dd")
    // The scanner's persisted marker survives shell restarts; the in-memory
    // date covers the window before the next scan confirms it.
    if (parsed.digestFired === true) { root.digestFiredDate = today; return }
    if (root.digestFiredDate === today) return
    var now = new Date()
    var digestHour = Math.round(Number(setting("digestTimeHour", 9)))
    if (now.getHours() < digestHour) return

    root.digestFiredDate = today
    markDigestProc.command = [
      "python3", pathFromUrl(Qt.resolvedUrl("scripts/todo_due.py")),
      "mark-digest", "--state-file", root.stateFile,
      "--date", today
    ]
    if (!markDigestProc.running) markDigestProc.running = true

    var header = root.dueCount > 0
      ? root.dueCount + " task(s) due, " + root.overdueCount + " overdue"
      : "Nothing due today"
    sendNotification("Tuxedo daily digest", header + (parsed.tasks.length ? "\n" + Model.summaryLine(root.sortedTasks) : ""))
  }

  // --- actions --------------------------------------------------------------
  function shTodoDir() {
    // Honor $TODO_DIR like the scanner does, but reject values that cannot be
    // used safely (e.g. unexpanded "%h" placeholders from the session env);
    // those fall back to tuxedo's default location. Returns a RAW path: callers
    // must shell-quote it exactly once, otherwise `$HOME`/spaces break.
    var envDir = Quickshell.env("TODO_DIR")
    if (envDir && envDir.charAt(0) === "/" && envDir.indexOf("%") === -1)
      return envDir
    var home = Quickshell.env("HOME")
    return home ? home + "/Documents/todo" : ""
  }

  readonly property bool mutationsEnabled: setting("allowTaskMutations", false) === true

  function mutationsDisabledNotice() {
    sendNotification("Tuxedo", "Read-only mode: enable task mutations in settings to complete/restore.")
  }

  function completeTask(key) {
    // Opt-in only: mutating todo/done files is unsafe with concurrent external
    // editors/CLIs (no shared write protocol). The script fails closed on
    // conflicts/lock loss; rescan after either way.
    var h = String(key || "")
    if (!h) return
    if (!mutationsEnabled) { mutationsDisabledNotice(); return }
    doProc.command = [
      "python3", pathFromUrl(Qt.resolvedUrl("scripts/todo_due.py")),
      "complete", "--hash", h
    ]
    if (!doProc.running) doProc.running = true
  }

  function onDoneResult(raw) {
    delayedRefresh.restart()
    var res = null
    try { res = JSON.parse(String(raw || "{}")) } catch (e) { res = null }
    if (!res || res.ok !== true)
      sendNotification("Tuxedo", (res && res.error) ? String(res.error) : "Task could not be completed — list refreshed")
  }

  function restoreTask(key) {
    // Opt-in only: mirror of completeTask. The script re-reads done.txt and
    // only rewrites when the target/lock can be proven safe.
    var h = String(key || "")
    if (!h) return
    if (!mutationsEnabled) { mutationsDisabledNotice(); return }
    restoreProc.command = [
      "python3", pathFromUrl(Qt.resolvedUrl("scripts/todo_due.py")),
      "restore", "--hash", h
    ]
    if (!restoreProc.running) restoreProc.running = true
  }

  function onRestoreResult(raw) {
    delayedRefresh.restart()
    var res = null
    try { res = JSON.parse(String(raw || "{}")) } catch (e) { res = null }
    if (!res || res.ok !== true)
      sendNotification("Tuxedo", (res && res.error) ? String(res.error) : "Task could not be restored — list refreshed")
  }

  function launchTuxedo(asFloat) {
    // asFloat=true sets the tuxedo-float app id (pop-up rule); false opens a
    // regular tiled window. Runs in the omarchy default terminal.
    var dir = shTodoDir()
    if (!dir) return
    // xdg-terminal-exec only understands --app-id; unknown options such as
    // --class are silently discarded, so the float rule would never match.
    var cls = asFloat ? " --app-id=tuxedo-float" : ""
    root.bar.run('TODO_DIR=' + Util.shellQuote(dir)
      + ' xdg-terminal-exec' + cls + " -e bash -lc 'exec tuxedo'")
  }

  // --- keyboard cursor ------------------------------------------------------
  // One flat cursor per surface walks open tasks and then the done rows;
  // indexes >= sortedTasks.length address the completed list.
  onNavTotalChanged: {
    if (root.panelCursor >= root.navTotal) root.panelCursor = Math.max(0, root.navTotal - 1)
    if (root.winCursor >= root.navTotal) root.winCursor = Math.max(0, root.navTotal - 1)
  }

  function moveCursor(which, delta) {
    root.keyboardMode = true
    var n = root.navTotal
    if (n === 0) return
    var next = clamp((which === "win" ? root.winCursor : root.panelCursor) + delta, 0, n - 1)
    if (which === "win") root.winCursor = next
    else root.panelCursor = next
  }

  function activateCursor(which) {
    root.keyboardMode = true
    var i = which === "win" ? root.winCursor : root.panelCursor
    if (i < 0 || i >= root.navTotal) return
    if (i < root.sortedTasks.length) {
      if (!mutationsEnabled) { launchTuxedo(true); return }
      root.completeTask(root.sortedTasks[i].key)
      return
    }
    var done = root.doneTasks[i - root.sortedTasks.length]
    if (done) {
      if (!mutationsEnabled) { launchTuxedo(true); return }
      root.restoreTask(done.key)
    }
  }

  function ensureVisible(which) {
    var cur = which === "win" ? root.winCursor : root.panelCursor
    var inOpen = cur < root.sortedTasks.length
    var rep, base
    if (which === "win") {
      if (inOpen) { rep = winRepeater; base = 0 }
      else { rep = winDoneRepeater; base = winDoneSection.y }
    } else {
      if (inOpen) { rep = panelRepeater; base = taskSection.y }
      else { rep = panelDoneRepeater; base = doneSection.y }
    }
    var sc = which === "win" ? winScroller : scroller
    var it = rep.itemAt(inOpen ? cur : cur - root.sortedTasks.length)
    if (!it || !sc) return
    var y = base + it.y
    if (y < sc.contentY) sc.contentY = y
    else if (y + it.height > sc.contentY + sc.height) sc.contentY = y + it.height - sc.height
  }

  // --- settings -------------------------------------------------------------
  function setting(name, fallback) {
    var value = settings ? settings[name] : undefined
    return value === undefined || value === null ? fallback : value
  }

  function cloneObject(value, fallback) {
    try { return JSON.parse(JSON.stringify(value)) } catch (e) { return fallback }
  }

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)) }

  function updateDoneNavCount() {
    var showDone = root.setting("showDoneTasks", false) === true && root.doneTasks.length > 0
    root.doneNavCount = showDone ? root.doneTasks.length : 0
  }

  function normalizedSettings(source) {
    var next = cloneObject(source, {}) || {}
    var interval = Number(next.refreshIntervalSec === undefined || next.refreshIntervalSec === null ? 60 : next.refreshIntervalSec)
    next.refreshIntervalSec = Math.round(clamp(isFinite(interval) ? interval : 60, 30, 3600))
    next.alwaysShow = next.alwaysShow !== false
    next.notifyOnDue = next.notifyOnDue !== false
    next.digestEnabled = next.digestEnabled === true
    var hour = Number(next.digestTimeHour === undefined || next.digestTimeHour === null ? 9 : next.digestTimeHour)
    next.digestTimeHour = Math.round(clamp(isFinite(hour) ? hour : 9, 0, 23))
    next.showDoneTasks = next.showDoneTasks === true
    var doneLimit = Number(next.doneTaskLimit === undefined || next.doneTaskLimit === null ? 10 : next.doneTaskLimit)
    next.doneTaskLimit = Math.round(clamp(isFinite(doneLimit) ? doneLimit : 10, 1, 50))
    next.filterProjects = String(next.filterProjects || "")
    next.showHelp = next.showHelp === true
    return next
  }

  function canPersistSettings() {
    return !!(bar && bar.shell && typeof bar.shell.updateEntryInline === "function")
  }

  function draftValue(name, fallback) {
    var value = draftSettings ? draftSettings[name] : undefined
    return value === undefined || value === null ? fallback : value
  }

  function setDraftValue(name, value) {
    var next = normalizedSettings(draftSettings)
    next[name] = value
    draftSettings = next
  }

  function openSettings() {
    draftSettings = normalizedSettings(settings)
    settingsStatusText = ""
    settingsMode = true
    open()
    Qt.callLater(function() { if (keyCatcher) keyCatcher.forceActiveFocus() })
  }

  function showMain() {
    settingsMode = false
    settingsStatusText = ""
    Qt.callLater(function() { if (keyCatcher) keyCatcher.forceActiveFocus() })
  }

  // Ordered settings controls for j/k navigation.
  readonly property var settingsItems: [notifyToggle, digestToggle, digestHourField, refreshField, alwaysShowToggle, showDoneToggle, doneLimitField, projectInput]

  function currentSettingsIndex() {
    // the pop-up is its own layer window; the bar widget's window has no
    // active focus item while settings are open
    var win = contentColumn && contentColumn.Window.window ? contentColumn.Window.window : null
    if (!win || !win.activeFocusItem) return -1
    var it = win.activeFocusItem
    while (it) {
      var idx = settingsItems.indexOf(it)
      if (idx !== -1) return idx
      it = it.parent
    }
    return -1
  }

  function currentSettingsItem() {
    var i = currentSettingsIndex()
    return i >= 0 ? settingsItems[i] : null
  }

  function moveSettingsFocus(delta) {
    var cur = currentSettingsIndex()
    var next = ((cur < 0 ? (delta > 0 ? -1 : 0) : cur) + delta + settingsItems.length) % settingsItems.length
    if (settingsItems[next]) settingsItems[next].forceActiveFocus()
  }

  function adjustSettingsField(dir) {
    // Nudge the draft, never the SpinBox directly: NumberField binds
    // spin.value to its value property, and an imperative write would break
    // that binding for the rest of the session.
    var it = currentSettingsItem()
    if (!it || !it.settingKey || !it.field) return
    var f = it.field
    var v = clamp(Math.round(Number(draftValue(it.settingKey, f.value))) + dir * f.stepSize, f.from, f.to)
    setDraftValue(it.settingKey, v)
  }

  function toggleHelp() {
    var next = normalizedSettings(root.settingsMode ? draftSettings : settings)
    next.showHelp = !setting("showHelp", false)
    draftSettings = next
    root.settings = next
    if (canPersistSettings()) bar.shell.updateEntryInline(root.moduleName, next)
  }

  function saveSettings() {
    var next = normalizedSettings(draftSettings)
    draftSettings = next
    root.settings = next
    updateDoneNavCount()
    saveSettingsProc.command = [
      "python3", pathFromUrl(Qt.resolvedUrl("scripts/todo_due.py")),
      "write-file", "--path", root.settingsFile, "--json", JSON.stringify(next)
    ]
    if (!saveSettingsProc.running) saveSettingsProc.running = true
    if (canPersistSettings()) {
      bar.shell.updateEntryInline(root.moduleName, next)
      settingsStatusText = "Saved"
    } else {
      settingsStatusText = "Saved"
    }
  }

  // --- bar widget -----------------------------------------------------------
  function triggerPress(button) {
    if (button === Qt.RightButton) { openSettings(); return }
    if (button === Qt.MiddleButton) { root.winOpen = !root.winOpen; if (root.winOpen) refresh(); return }
    if (opened && !settingsMode) { close(); return }
    showMain()
    // onOpenedChanged kicks off the rescan; no second spawn here.
    open()
  }

  onOpenedChanged: { if (opened) refresh() }

  visible: root.dueCount > 0 || setting("alwaysShow", true) === true
  implicitWidth: visible ? button.implicitWidth : 0
  implicitHeight: visible ? button.implicitHeight : 0

  Timer {
    id: checkTimer
    interval: Math.max(30, Number(root.setting("refreshIntervalSec", 60))) * 1000
    running: true
    repeat: true
    triggeredOnStart: true
    onTriggered: root.refresh()
  }

  Timer {
    id: delayedRefresh
    interval: 1200
    onTriggered: root.refresh()
  }

  Process {
    id: loadSettingsProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        try {
          var data = JSON.parse(root.truncateStdio(text))
          if (data && Object.keys(data).length > 0) root.settings = data
        } catch (e) {}
      }
    }
  }

  Process {
    id: saveSettingsProc
  }

  Component.onCompleted: {
    loadSettingsProc.command = [
      "python3", pathFromUrl(Qt.resolvedUrl("scripts/todo_due.py")),
      "read-file", "--path", root.settingsFile
    ]
    if (!loadSettingsProc.running) loadSettingsProc.running = true
  }

  Process {
    id: scanProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.onScan(root.truncateStdio(text))
    }
  }

  Process {
    id: markDigestProc
    stdout: StdioCollector { waitForEnd: true }
  }

  Process {
    id: doProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.onDoneResult(root.truncateStdio(text))
    }
  }

  Process {
    id: restoreProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.onRestoreResult(root.truncateStdio(text))
    }
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: ""
    keepSpace: true
    hasVisualContent: true
    fixedWidth: root.bar && root.bar.vertical ? -1 : Style.space(root.dueCount > 0 ? 44 : 30)
    fixedHeight: root.bar && root.bar.vertical ? Style.space(26) : -1
    tooltipText: root.dueCount > 0 ? "Tuxedo todo (" + root.dueCount + " due)" : "Tuxedo todo"
    onPressed: function(b) { root.triggerPress(b) }

    Row {
      x: Math.round((button.width - width) / 2)
      y: Math.round((button.height - height) / 2)
      spacing: root.dueCount > 0 ? Style.space(5) : 0
      scale: button.pressScale

      Image {
        id: barLogo
        anchors.verticalCenter: parent.verticalCenter
        source: root.logoSvgData
        width: 28
        height: 10
        sourceSize: Qt.size(28, 10)
        fillMode: Image.PreserveAspectFit
        smooth: false
        mipmap: false
      }

      Text {
        visible: root.dueCount > 0
        text: root.dueCount > 0 ? root.dueCount.toString() : ""
        color: root.fg
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption
        anchors.verticalCenter: parent.verticalCenter
      }
    }
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Style.space(420))
    contentHeight: panel.fittedContentHeight(Style.space(480))

    PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      // Stay live in settings mode so globals (j/k, enter, s, esc) keep
      // working; only yield while the project filter is being typed in.
      blocked: projectInput.activeFocus
      onCloseRequested: root.close()
      onMoveRequested: function(dx, dy) {
        if (root.settingsMode) {
          if (dy !== 0) root.moveSettingsFocus(dy)
          else root.adjustSettingsField(dx)
          return
        }
        if (dy === 0) return
        root.moveCursor("panel", dy)
        root.ensureVisible("panel")
      }
      onTabRequested: function(direction) {
        if (root.settingsMode) root.moveSettingsFocus(direction)
      }
      onActivateRequested: function() {
        if (!root.settingsMode) { root.activateCursor("panel"); return }
        var cur = root.currentSettingsItem()
        if (cur && typeof cur.clicked === "function") cur.clicked()
      }
      onTextKey: function(t) {
        if ((t === "r" || t === "R") && !root.settingsMode) root.refresh()
        else if (t === "s" || t === "S") { root.settingsMode ? root.saveSettings() : root.openSettings() }
        else if (t === "?") root.toggleHelp()
      }
      }

      ColumnLayout {
      id: contentColumn
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.top: parent.top
      anchors.bottom: parent.bottom
      spacing: Style.space(12)

      RowLayout {
        Layout.fillWidth: true
        spacing: 8

        // Hero-style title following the native panels (icon + name + meta).
        Item {
          Layout.fillWidth: true
          implicitHeight: headerHero.implicitHeight

          PanelHero {
            id: headerHero
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            title: (root.settingsMode ? "Tuxedo Settings" : "Tuxedo Tasks") + " v" + root.pluginVersion
            meta: root.settingsMode ? "" : (root.dueCount > 0 ? root.dueCount + " due · " + root.overdueCount + " overdue" : "nothing due")
            foreground: root.fg
            fontFamily: root.fontFamily
            iconComponent: heroIconComponent
          }
        }

        Button {
          visible: !root.settingsMode
          text: "\uf120"
          tooltipText: "Open tuxedo (launch in terminal)"
          foreground: root.fg
          fontFamily: root.fontFamily
          fontSize: Style.font.caption
          horizontalPadding: Style.spacing.controlPaddingX
          verticalPadding: Style.spacing.controlPaddingY
          onClicked: { root.launchTuxedo(true); root.close() }
        }

        Button {
          visible: !root.settingsMode
          text: "\uf021"
          tooltipText: "Rescan todo.txt"
          foreground: root.fg
          fontFamily: root.fontFamily
          fontSize: Style.font.caption
          horizontalPadding: Style.spacing.controlPaddingX
          verticalPadding: Style.spacing.controlPaddingY
          onClicked: root.refresh()
        }

        Button {
          visible: !root.settingsMode
          text: "\uf013"
          tooltipText: "Open settings"
          foreground: root.fg
          fontFamily: root.fontFamily
          fontSize: Style.font.caption
          horizontalPadding: Style.spacing.controlPaddingX
          verticalPadding: Style.spacing.controlPaddingY
          onClicked: root.openSettings()
        }

        Button {
          text: "?"
          tooltipText: "Toggle keyboard shortcuts"
          foreground: root.fg
          fontFamily: root.fontFamily
          fontSize: Style.font.caption
          horizontalPadding: Style.spacing.controlPaddingX
          verticalPadding: Style.spacing.controlPaddingY
          onClicked: root.toggleHelp()
        }

        Button {
          visible: root.settingsMode
          text: "Back"
          tooltipText: "Back to tasks"
          foreground: root.fg
          fontFamily: root.fontFamily
          fontSize: Style.font.caption
          horizontalPadding: Style.spacing.controlPaddingX
          verticalPadding: Style.spacing.controlPaddingY
          onClicked: root.showMain()
        }

        Button {
          visible: root.settingsMode
          text: "Save"
          tooltipText: "Save settings"
          foreground: root.fg
          fontFamily: root.fontFamily
          fontSize: Style.font.caption
          horizontalPadding: Style.spacing.controlPaddingX
          verticalPadding: Style.spacing.controlPaddingY
          active: true
          onClicked: root.saveSettings()
        }
      }

      PanelSeparator { Layout.fillWidth: true; foreground: root.fg }

      Flickable {
        id: scroller
        Layout.fillWidth: true
        Layout.fillHeight: true
        clip: true
        contentWidth: width
        contentHeight: bodyColumn.implicitHeight
        boundsBehavior: Flickable.StopAtBounds

        // mouse presence suspends the keyboard selection ring
        HoverHandler {
          onHoveredChanged: if (hovered) root.keyboardMode = false
        }

        ColumnLayout {
          id: bodyColumn
          width: scroller.width
          spacing: Style.space(12)

          // ---------- task list ----------
          ColumnLayout {
            id: taskSection
            visible: !root.settingsMode
            Layout.fillWidth: true
            spacing: Style.space(8)

            Text {
              visible: root.sortedTasks.length === 0
              Layout.fillWidth: true
              text: "Nothing due. Enjoy."
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.body
              horizontalAlignment: Text.AlignHCenter
            }

            Text {
              visible: !root.mutationsEnabled && (root.sortedTasks.length > 0 || root.doneTasks.length > 0)
              Layout.fillWidth: true
              text: "Read-only: task file edits are disabled. Open in tuxedo, or enable task mutations in settings (edits todo.txt/done.txt; not safe during concurrent external edits)."
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }

            Repeater {
              id: panelRepeater
              model: root.sortedTasks

              delegate: TaskCard {
                required property int index
                selected: root.keyboardMode && index === root.panelCursor
                fg: root.fg
                dim: root.dim
                fontFamily: root.fontFamily
                overdueColor: root.overdueColor
                todayColor: root.todayColor
                mutationsEnabled: root.mutationsEnabled
                onDoneRequested: root.completeTask(modelData.key)
                Layout.leftMargin: Style.space(4)
                Layout.rightMargin: Style.space(4)
                Layout.bottomMargin: Style.space(2)
              }
            }
          }

          // ---------- recently done ----------
          ColumnLayout {
            id: doneSection
            visible: !root.settingsMode && root.setting("showDoneTasks", false) === true && root.doneTasks.length > 0
            Layout.fillWidth: true
            spacing: Style.space(6)

            Text {
              Layout.fillWidth: true
              text: "Completed"
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              font.bold: true
            }

            Repeater {
              id: panelDoneRepeater
              model: root.doneTasks

              delegate: DoneRow {
                required property int index
                selected: root.keyboardMode && (root.sortedTasks.length + index) === root.panelCursor
                fg: root.fg
                dim: root.dim
                fontFamily: root.fontFamily
                mutationsEnabled: root.mutationsEnabled
                onRestoreRequested: root.restoreTask(modelData.key)
                Layout.leftMargin: Style.space(4)
                Layout.rightMargin: Style.space(4)
              }
            }
          }

          // ---------- settings ----------
          ColumnLayout {
            id: settingsSection
            visible: root.settingsMode
            Layout.fillWidth: true
            spacing: Style.space(10)

            // vim-style navigation + escapes for the whole settings view:
            // unhandled keys bubble here from any focused control (typing in
            // fields and SpinBox arrows are consumed before this point)
            Keys.onPressed: function(event) {
              if (event.text === "j") { root.moveSettingsFocus(1); event.accepted = true }
              else if (event.text === "k") { root.moveSettingsFocus(-1); event.accepted = true }
              else if (event.text === "s" || event.text === "S") { root.saveSettings(); event.accepted = true }
              else if (event.key === Qt.Key_Escape) { root.close(); event.accepted = true }
            }

            SectionCard {
              title: "Behavior"

              ColumnLayout {
                width: parent.width
                spacing: Style.space(8)

                Toggle {
                  Layout.fillWidth: true
                  id: notifyToggle
                  label: "Notify at due time"
                  description: checked ? "Popup fires when a task's due time passes" : "No instant notifications"
                  checked: root.draftValue("notifyOnDue", true) === true
                  foreground: root.fg
                  accent: Commons.Color.accent
                  fontFamily: root.fontFamily
                  onClicked: root.setDraftValue("notifyOnDue", !checked)
                }

                Toggle {
                  Layout.fillWidth: true
                  id: digestToggle
                  label: "Daily digest"
                  description: checked ? ("One summary popup every day at " + root.draftValue("digestTimeHour", 9) + ":00") : "No daily summary"
                  checked: root.draftValue("digestEnabled", false) === true
                  foreground: root.fg
                  accent: Commons.Color.accent
                  fontFamily: root.fontFamily
                  onClicked: root.setDraftValue("digestEnabled", !checked)
                }

                Toggle {
                  Layout.fillWidth: true
                  id: mutationsToggle
                  label: "Allow completing/restoring tasks"
                  description: checked ? "Enabled: Complete/Restore edits todo.txt and done.txt" : "Read-only (recommended): plugin never edits todo.txt/done.txt"
                  checked: root.draftValue("allowTaskMutations", false) === true
                  foreground: root.fg
                  accent: Commons.Color.accent
                  fontFamily: root.fontFamily
                  onClicked: root.setDraftValue("allowTaskMutations", !checked)
                }

                Text {
                  visible: mutationsToggle.checked
                  Layout.fillWidth: true
                  text: "Warning: edits todo.txt and done.txt directly. Not safe during simultaneous edits by tuxedo, other CLIs, or a text editor (this plugin can only coordinate with its own actions). If a conflict is detected the action aborts; if a safe rollback can’t be proven, files are left as-is and you may need to resolve a duplicate/conflict manually."
                  color: root.overdueColor
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.caption
                  wrapMode: Text.WordWrap
                }

                NumberField {
                  id: digestHourField
                  property string settingKey: "digestTimeHour"
                  label: "Digest hour (0-23)"
                  value: Number(root.draftValue("digestTimeHour", 9))
                  from: 0
                  to: 23
                  stepSize: 1
                  fieldWidth: parent.width
                  foreground: root.fg
                  accent: Commons.Color.accent
                  fontFamily: root.fontFamily
                  onModified: function(value) { root.setDraftValue("digestTimeHour", value) }
                }

                NumberField {
                  id: refreshField
                  property string settingKey: "refreshIntervalSec"
                  label: "Rescan every (seconds)"
                  value: Number(root.draftValue("refreshIntervalSec", 60))
                  from: 30
                  to: 3600
                  stepSize: 30
                  fieldWidth: parent.width
                  foreground: root.fg
                  accent: Commons.Color.accent
                  fontFamily: root.fontFamily
                  onModified: function(value) { root.setDraftValue("refreshIntervalSec", value) }
                }
              }
            }

            SectionCard {
              title: "Filter & visibility"

              ColumnLayout {
                width: parent.width
                spacing: Style.space(8)

                Toggle {
                  Layout.fillWidth: true
                  id: alwaysShowToggle
                  label: "Always show icon"
                  description: checked ? "Icon visible even with nothing due" : "Icon hidden until something is due"
                  checked: root.draftValue("alwaysShow", true) === true
                  foreground: root.fg
                  accent: Commons.Color.accent
                  fontFamily: root.fontFamily
                  onClicked: root.setDraftValue("alwaysShow", !checked)
                }

                Toggle {
                  Layout.fillWidth: true
                  id: showDoneToggle
                  label: "Show completed tasks"
                  description: checked ? ("Recently done tasks listed under open ones (last " + root.draftValue("doneTaskLimit", 10) + ")") : "Only open tasks are listed"
                  checked: root.draftValue("showDoneTasks", false) === true
                  foreground: root.fg
                  accent: Commons.Color.accent
                  fontFamily: root.fontFamily
                  onClicked: root.setDraftValue("showDoneTasks", !checked)
                }

                NumberField {
                  id: doneLimitField
                  property string settingKey: "doneTaskLimit"
                  label: "Completed tasks shown (1-50)"
                  value: Number(root.draftValue("doneTaskLimit", 10))
                  from: 1
                  to: 50
                  stepSize: 5
                  fieldWidth: parent.width
                  foreground: root.fg
                  accent: Commons.Color.accent
                  fontFamily: root.fontFamily
                  onModified: function(value) { root.setDraftValue("doneTaskLimit", value) }
                }

                Text {
                  Layout.fillWidth: true
                  text: "Only track these projects (comma-separated +tags, empty = all):"
                  color: root.dim
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.caption
                  wrapMode: Text.WordWrap
                }

                TextField {
                  Layout.fillWidth: true
                  id: projectInput
                  foreground: root.fg
                  accent: Commons.Color.accent
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.bodySmall
                  text: String(root.draftValue("filterProjects", ""))
                  onActiveFocusChanged: {
                    if (activeFocus) {
                      text = String(root.draftValue("filterProjects", ""))
                      cursorPosition = length
                    }
                  }
                  onTextEdited: function(newText) { root.setDraftValue("filterProjects", newText) }
                  Keys.onEscapePressed: projectInput.focus = false
                }

                Text {
                  visible: root.settingsStatusText !== ""
                  Layout.fillWidth: true
                  text: root.settingsStatusText
                  color: root.dim
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.caption
                  horizontalAlignment: Text.AlignHCenter
                }
              }
            }
          }
        }
      }

      Text {
        visible: setting("showHelp", false)
        Layout.fillWidth: true
        text: root.settingsMode
          ? "j/k select · enter toggle · ←→ adjust · s save · esc close"
          : "↑↓ / jk select · enter done/restore · r refresh · s settings · esc close"
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
        wrapMode: Text.WordWrap
        horizontalAlignment: Text.AlignHCenter
      }
    }
  }

  // Settings-only section wrapper (used twice above, so kept local).
  component SectionCard: BorderSurface {
    id: section
    property string title: ""
    default property alias content: body.data

    Layout.fillWidth: true
    color: Qt.rgba(root.fg.r, root.fg.g, root.fg.b, 0.055)
    borderSpec: Border.flat(Qt.rgba(root.fg.r, root.fg.g, root.fg.b, 0.08), 1)
    radius: Style.cornerRadius
    padding: Style.space(10)
    implicitHeight: body.implicitHeight + contentTopInset + contentBottomInset

    ColumnLayout {
      id: body
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.top: parent.top
      anchors.topMargin: section.contentTopInset
      anchors.bottomMargin: section.contentBottomInset
      anchors.leftMargin: section.contentLeftInset
      anchors.rightMargin: section.contentRightInset
      spacing: Style.space(8)

      Text {
        visible: section.title !== ""
        Layout.fillWidth: true
        text: section.title
        color: root.fg
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption
        font.bold: true
      }
    }
  }

  // Hero icon for the native PanelHero headers.
  Component {
    id: heroIconComponent

    Item {
      implicitWidth: logo.width
      implicitHeight: logo.height
      width: implicitWidth
      height: implicitHeight

      Image {
        id: logo
        anchors.centerIn: parent
        source: root.logoSvgData
        width: 28
        height: 10
        sourceSize: Qt.size(28, 10)
        fillMode: Image.PreserveAspectFit
        smooth: false
        mipmap: false
      }
    }
  }

  IpcHandler {
    target: "niziul.tuxedo.window"

    function toggle(): void { root.winOpen = !root.winOpen; if (root.winOpen) root.refresh() }
    function open(): void { if (!root.winOpen) { root.winOpen = true; root.refresh() } }
    function close(): void { root.winOpen = false; if (root.opened) root.close() }

    // Single-key "task list": if either surface is open, close it;
    // otherwise open the free-floating window.
    function toggleTaskList(): void {
      if (root.winOpen) { root.winOpen = false; return }
      if (root.opened) { root.close(); return }
      root.showMain()
      root.winOpen = true
      root.refresh()
    }
  }

  // Standalone quickshell window (middle-click on the bar widget).
  PanelWindow {
    id: taskWindow
    visible: root.winOpen
    anchors { top: true; bottom: true; left: true; right: true }
    color: "transparent"
    exclusionMode: ExclusionMode.Ignore
    WlrLayershell.namespace: "niziul-tuxedo-window"
    WlrLayershell.layer: WlrLayer.Top
    WlrLayershell.keyboardFocus: WlrKeyboardFocus.Exclusive

    onVisibleChanged: {
      if (visible) Qt.callLater(function() { if (root.winOpen) winKeys.forceActiveFocus() })
      else if (root.opened) root.close()
    }

    Rectangle {
      anchors.fill: parent
      color: Qt.rgba(0, 0, 0, 0.45)

      MouseArea {
        anchors.fill: parent
        onClicked: root.winOpen = false
      }
    }

    Item {
      id: winKeys
      anchors.fill: parent
      focus: true

      // mouse presence suspends the keyboard selection ring
      HoverHandler {
        onHoveredChanged: if (hovered) root.keyboardMode = false
      }

      Keys.onEscapePressed: root.winOpen = false
      Keys.onUpPressed: { root.moveCursor("win", -1); root.ensureVisible("win") }
      Keys.onDownPressed: { root.moveCursor("win", 1); root.ensureVisible("win") }
      Keys.onReturnPressed: root.activateCursor("win")
      Keys.onEnterPressed: root.activateCursor("win")
      Keys.onSpacePressed: root.activateCursor("win")
      Keys.onPressed: function(event) {
        if (event.modifiers & Qt.ControlModifier || event.modifiers & Qt.AltModifier) return
        if (event.key === Qt.Key_R) root.refresh()
        else if (event.key === Qt.Key_O) { root.launchTuxedo(true); root.winOpen = false }
        // match PanelKeyCatcher's vim-style navigation
        else if (event.key === Qt.Key_J || event.text === "j") { root.moveCursor("win", 1); root.ensureVisible("win") }
        else if (event.key === Qt.Key_K || event.text === "k") { root.moveCursor("win", -1); root.ensureVisible("win") }
        else if (event.text === "?") root.toggleHelp()
      }

      BorderSurface {
        id: winCard
        // Size against the actual output, not this unmapped item's parent —
        // during first frame parent dimensions are still zero.
        readonly property real sw: taskWindow.screen ? taskWindow.screen.width : Screen.width
        readonly property real sh: taskWindow.screen ? taskWindow.screen.height : Screen.height
        anchors.centerIn: parent
        width: Math.max(Style.space(420), Math.min(sw * 0.45, sw - Style.space(80)))
        height: Math.max(Style.space(380), Math.min(sh * 0.7, sh - Style.space(80)))
        color: Commons.Color.popups.background
        radius: Style.cornerRadius
        padding: Style.space(14)

        ColumnLayout {
          id: winCardContent
          anchors.left: parent.left
          anchors.right: parent.right
          anchors.top: parent.top
          anchors.bottom: parent.bottom
          anchors.topMargin: winCard.contentTopInset
          anchors.bottomMargin: winCard.contentBottomInset
          anchors.leftMargin: winCard.contentLeftInset
          anchors.rightMargin: winCard.contentRightInset
          spacing: Style.space(12)

          RowLayout {
            Layout.fillWidth: true
            spacing: 8

            Item {
              Layout.fillWidth: true
              implicitHeight: winHero.implicitHeight

              PanelHero {
                id: winHero
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                title: "Tuxedo Tasks v" + root.pluginVersion
                meta: root.dueCount > 0 ? root.dueCount + " due · " + root.overdueCount + " overdue" : "nothing due"
                foreground: root.fg
                fontFamily: root.fontFamily
                iconComponent: heroIconComponent
              }
            }

            Button {
              text: "\uf021"
              tooltipText: "Rescan todo.txt"
              foreground: root.fg
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              horizontalPadding: Style.spacing.controlPaddingX
              verticalPadding: Style.spacing.controlPaddingY
              onClicked: root.refresh()
            }

            Button {
              text: "\uf120"
              tooltipText: "Open tuxedo (launch in terminal)"
              foreground: root.fg
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              horizontalPadding: Style.spacing.controlPaddingX
              verticalPadding: Style.spacing.controlPaddingY
              onClicked: { root.launchTuxedo(true); root.winOpen = false }
            }

            Button {
              text: "?"
              tooltipText: "Toggle keyboard shortcuts"
              foreground: root.fg
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              horizontalPadding: Style.spacing.controlPaddingX
              verticalPadding: Style.spacing.controlPaddingY
              onClicked: root.toggleHelp()
            }

            Button {
              text: "\u2715"
              tooltipText: "Close"
              foreground: root.fg
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              horizontalPadding: Style.spacing.controlPaddingX
              verticalPadding: Style.spacing.controlPaddingY
              onClicked: root.winOpen = false
            }
          }

          PanelSeparator { Layout.fillWidth: true; foreground: root.fg }

          Flickable {
            id: winScroller
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            contentWidth: width
            contentHeight: winList.implicitHeight
            boundsBehavior: Flickable.StopAtBounds

            ColumnLayout {
              id: winList
              width: winScroller.width
              spacing: Style.space(8)

              Text {
                visible: root.sortedTasks.length === 0
                Layout.fillWidth: true
                text: "Nothing due. Enjoy."
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.body
                horizontalAlignment: Text.AlignHCenter
              }

              Text {
                visible: !root.mutationsEnabled && (root.sortedTasks.length > 0 || root.doneTasks.length > 0)
                Layout.fillWidth: true
                text: "Read-only: task file edits are disabled. Open in tuxedo, or enable task mutations in settings (edits todo.txt/done.txt; not safe during concurrent external edits)."
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }

              Repeater {
                id: winRepeater
                model: root.sortedTasks

                delegate: TaskCard {
                  required property int index
                  selected: root.keyboardMode && index === root.winCursor
                  fg: root.fg
                  dim: root.dim
                  fontFamily: root.fontFamily
                  overdueColor: root.overdueColor
                  todayColor: root.todayColor
                  mutationsEnabled: root.mutationsEnabled
                  onDoneRequested: root.completeTask(modelData.key)
                }
              }


              ColumnLayout {
                id: winDoneSection
                visible: root.setting("showDoneTasks", false) === true && root.doneTasks.length > 0
                Layout.fillWidth: true
                spacing: Style.space(6)

                Text {
                  Layout.fillWidth: true
                  text: "Completed"
                  color: root.dim
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }

                Repeater {
                  id: winDoneRepeater
                  model: root.doneTasks

                  delegate: DoneRow {
                    required property int index
                    selected: root.keyboardMode && (root.sortedTasks.length + index) === root.winCursor
                    fg: root.fg
                    dim: root.dim
                    fontFamily: root.fontFamily
                    mutationsEnabled: root.mutationsEnabled
                    onRestoreRequested: root.restoreTask(modelData.key)
                    Layout.leftMargin: Style.space(4)
                    Layout.rightMargin: Style.space(4)
                  }
                }
              }
            }
          }

          Text {
            visible: setting("showHelp", false)
            Layout.fillWidth: true
            text: "↑↓ / jk select · enter done/restore · r refresh · o tuxedo · ? help · esc close"
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.bodySmall
            wrapMode: Text.WordWrap
            horizontalAlignment: Text.AlignHCenter
          }
        }
      }
    }
  }
}
