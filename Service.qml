import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons as Commons
import "Model.js" as Model

Item {
  id: root

  property var shell: null
  property var manifest: null

  readonly property string pluginId: manifest && manifest.id ? String(manifest.id) : "arslan.savesync"
  readonly property string pluginDir: decodeURIComponent(String(Qt.resolvedUrl(".")).replace(/^file:\/\//, ""))
  readonly property string scriptPath: pluginDir + "bin/savesync"
  readonly property string homeDir: Quickshell.env("HOME") || ""
  readonly property string stateHome: Quickshell.env("XDG_STATE_HOME") || (homeDir ? (homeDir + "/.local/state") : "")
  readonly property string snapshotPath: stateHome ? (stateHome + "/savesync/ui-snapshot.json") : ""

  readonly property int maxStdoutBytes: 2 * 1024 * 1024
  readonly property int maxStderrBytes: 64 * 1024

  property bool loaded: false
  property bool loading: false
  property bool syncing: false
  property bool actionBusy: false
  readonly property bool busy: loading || syncing || actionBusy
  property string activeGameId: ""

  property var drive: Model.defaultDrive()
  property var summary: Model.defaultSummary()
  property var capabilities: Model.defaultCapabilities()
  property var games: []
  property string generatedAt: ""

  // Structured, translatable error & action banner state
  property string lastErrorKey: ""
  property string lastErrorDetail: ""
  property string bannerKey: ""
  property var bannerArgs: []
  property int bannerCount: -1
  property string bannerDetail: ""
  property string bannerTone: "info"
  property bool bannerPersistent: false

  property string backupsGameId: ""
  property var backupsList: []
  property bool backupsLoading: false

  readonly property int needsSyncCount: summary && summary.needsSyncCount !== undefined ? Number(summary.needsSyncCount) : 0
  readonly property int conflictCount: summary && summary.conflictCount !== undefined ? Number(summary.conflictCount) : 0
  readonly property int badgeCount: needsSyncCount + conflictCount
  readonly property bool driveHasError: Model.isDriveErrorState(drive ? drive.driveState : "")
  readonly property bool driveWritable: Model.isDriveWritable(drive)
  readonly property bool rebootToWindowsAvailable: Boolean(capabilities && capabilities.rebootToWindows === true)

  signal manualAddSucceeded()
  signal manualAddFailed(string message)

  property bool _destroying: false
  property int _nextGen: 0
  property int _statusGen: 0
  property int _syncGen: 0
  property int _actionGen: 0
  property int _backupsGen: 0
  property int _rebootGen: 0
  property string _pendingActionKind: ""
  property string _pendingActionGameId: ""
  property bool _pendingCloudEnabled: true
  property bool _rebootAfterSync: false

  Commons.WatchedFile {
    id: snapshotWatcher
    path: root.snapshotPath
    onTextChanged: {
      if (!root._destroying && !root.syncing && !root.actionBusy) {
        snapshotDebounce.restart()
      }
    }
  }

  Timer {
    id: snapshotDebounce
    interval: 250
    repeat: false
    onTriggered: {
      if (!root._destroying) root.loadSnapshotFromDisk()
    }
  }

  Timer {
    id: bannerClearTimer
    interval: 4500
    repeat: false
    onTriggered: {
      if (!root.bannerPersistent) {
        root.clearBanner()
      }
    }
  }

  Timer {
    id: statusTimeout
    interval: 60000
    repeat: false
    onTriggered: {
      if (statusProc.running) {
        statusProc.timedOut = true
        statusProc.running = false
      }
    }
  }

  Timer {
    id: syncTimeout
    interval: 180000
    repeat: false
    onTriggered: {
      if (syncProc.running) {
        syncProc.timedOut = true
        syncProc.running = false
      }
    }
  }

  Timer {
    id: actionTimeout
    interval: 60000
    repeat: false
    onTriggered: {
      if (actionProc.running) {
        actionProc.timedOut = true
        actionProc.running = false
      }
    }
  }

  Timer {
    id: backupsTimeout
    interval: 60000
    repeat: false
    onTriggered: {
      if (backupsProc.running) {
        backupsProc.timedOut = true
        backupsProc.running = false
      }
    }
  }

  Timer {
    id: rebootTimeout
    interval: 60000
    repeat: false
    onTriggered: {
      if (rebootProc.running) {
        rebootProc.timedOut = true
        rebootProc.running = false
      }
    }
  }

  function _startProc(proc, timer, argv) {
    if (root._destroying) return 0
    var gen = ++root._nextGen
    proc.activeGen = gen
    proc.stdoutBuf = ""
    proc.stderrBuf = ""
    proc.overflowed = false
    proc.timedOut = false
    proc.command = argv
    proc.running = true
    timer.restart()
    return gen
  }

  function clearBanner() {
    bannerClearTimer.stop()
    root.bannerKey = ""
    root.bannerArgs = []
    root.bannerCount = -1
    root.bannerDetail = ""
    root.bannerTone = "info"
    root.bannerPersistent = false
  }

  function clearError() {
    root.lastErrorKey = ""
    root.lastErrorDetail = ""
  }

  function showBannerKey(key, tone, args, count, detail) {
    root.bannerKey = String(key || "")
    root.bannerArgs = Array.isArray(args) ? args : []
    root.bannerCount = typeof count === "number" ? count : -1
    root.bannerDetail = detail ? Model.sanitizeText(detail, 240) : ""
    root.bannerTone = tone || "info"
    root.bannerPersistent = (root.bannerTone === "urgent")
    if (root.bannerPersistent) {
      bannerClearTimer.stop()
    } else {
      bannerClearTimer.restart()
    }
  }

  function applySnapshotPayload(rawText) {
    var parsed = Model.parseSnapshot(rawText)
    if (!parsed.ok) {
      if (parsed.errorCode === "snapshot_too_large") {
        root.lastErrorKey = "banner.outputTooLarge"
        root.lastErrorDetail = ""
      } else if (parsed.error) {
        root.lastErrorKey = ""
        root.lastErrorDetail = parsed.error
      } else {
        root.lastErrorKey = "banner.invalidSnapshot"
        root.lastErrorDetail = ""
      }
      root.loading = false
      return false
    }
    root.drive = parsed.drive
    root.summary = parsed.summary
    root.capabilities = parsed.capabilities
    root.games = parsed.games
    root.generatedAt = parsed.generatedAt
    root.lastErrorKey = ""
    root.lastErrorDetail = ""
    root.loaded = true
    root.loading = false
    return true
  }

  function loadSnapshotFromDisk() {
    var txt = snapshotWatcher.text
    if (!txt || String(txt).trim() === "") return false
    return root.applySnapshotPayload(txt)
  }

  function reloadAfterMutation() {
    // Backend commands atomically update ui-snapshot.json; read it directly
    // and let snapshotDebounce catch any delayed watcher flush without double-scanning.
    if (!root.loadSnapshotFromDisk()) {
      root.refreshStatus()
    } else {
      snapshotDebounce.restart()
    }
  }

  function refreshStatus() {
    if (statusProc.running || root._destroying) return
    root.loading = true
    root.clearError()
    root._statusGen = root._startProc(statusProc, statusTimeout, [root.scriptPath, "status", "--json"])
  }

  function rescan(fetchCovers) {
    if (statusProc.running || root._destroying) return
    root.loading = true
    root.clearError()
    var args = [root.scriptPath, "scan"]
    if (fetchCovers === true) {
      args.push("--fetch-covers")
      args.push("--refresh-manifest")
    }
    args.push("--json")
    root._statusGen = root._startProc(statusProc, statusTimeout, args)
  }

  function syncGame(gameId) {
    if (syncProc.running || root._destroying) return
    var gid = String(gameId || "")
    if (!gid) return
    root._rebootAfterSync = false
    root.syncing = true
    root.activeGameId = gid
    root.clearError()
    root._syncGen = root._startProc(syncProc, syncTimeout, [root.scriptPath, "sync", "--json", "--", gid])
  }

  function syncAll() {
    if (syncProc.running || root._destroying || !root.driveWritable) return
    root._rebootAfterSync = false
    root.syncing = true
    root.activeGameId = "__all__"
    root.clearError()
    root._syncGen = root._startProc(syncProc, syncTimeout, [root.scriptPath, "sync", "--auto", "--trigger", "manual", "--json"])
  }

  function syncAndRebootToWindows() {
    if (syncProc.running || rebootProc.running || root._destroying) return
    if (!root.rebootToWindowsAvailable || !root.driveWritable) return
    root._rebootAfterSync = true
    root.syncing = true
    root.activeGameId = "__reboot__"
    root.clearError()
    root.showBannerKey("banner.syncingForReboot", "info", [], -1, "")
    root._syncGen = root._startProc(syncProc, syncTimeout, [root.scriptPath, "sync", "--auto", "--trigger", "shutdown", "--json"])
  }

  function resolveConflict(gameId, chooseSide) {
    if (actionProc.running || root._destroying) return
    var gid = String(gameId || "")
    var side = String(chooseSide || "")
    if (!gid || (side !== "windows" && side !== "omarchy")) return
    root.actionBusy = true
    root.activeGameId = gid
    root._pendingActionKind = "resolve"
    root._pendingActionGameId = gid
    root._actionGen = root._startProc(
      actionProc,
      actionTimeout,
      [root.scriptPath, "resolve", "--choose", side, "--json", "--", gid]
    )
  }

  function loadBackups(gameId) {
    var gid = String(gameId || "")
    if (!gid || root._destroying) return
    root.backupsGameId = gid
    if (backupsProc.running) return
    root.backupsLoading = true
    root.backupsList = []
    root._backupsGen = root._startProc(
      backupsProc,
      backupsTimeout,
      [root.scriptPath, "restore", "--list", "--json", "--", gid]
    )
  }

  function restoreBackup(gameId, backupId, targetSide) {
    if (actionProc.running || root._destroying) return
    var gid = String(gameId || "")
    var bid = String(backupId || "")
    var tgt = String(targetSide || "omarchy")
    if (!gid || !bid) return
    root.actionBusy = true
    root.activeGameId = gid
    root._pendingActionKind = "restore"
    root._pendingActionGameId = gid
    root._actionGen = root._startProc(
      actionProc,
      actionTimeout,
      [root.scriptPath, "restore", "--backup=" + bid, "--target=" + tgt, "--json", "--", gid]
    )
  }

  function playGame(gameId) {
    if (actionProc.running || root._destroying) return
    var gid = String(gameId || "")
    if (!gid) return
    root.actionBusy = true
    root.activeGameId = gid
    root._pendingActionKind = "play"
    root._pendingActionGameId = gid
    root._actionGen = root._startProc(actionProc, actionTimeout, [root.scriptPath, "play", "--json", "--", gid])
  }

  function toggleCloudSync(gameId, enabledFlag) {
    if (actionProc.running || root._destroying) return
    var gid = String(gameId || "")
    if (!gid) return
    root.actionBusy = true
    root.activeGameId = gid
    root._pendingActionKind = "cloud"
    root._pendingActionGameId = gid
    root._pendingCloudEnabled = enabledFlag === true
    root._actionGen = root._startProc(
      actionProc,
      actionTimeout,
      [root.scriptPath, "config-game", "--cloud-sync=" + (enabledFlag ? "on" : "off"), "--json", "--", gid]
    )
  }

  function addManualGame(title, winPath, linPath, launchCmd) {
    if (actionProc.running || root._destroying) return
    var t = String(title || "").trim()
    var wp = String(winPath || "").trim()
    var lp = String(linPath || "").trim()
    if (!t || !wp || !lp) return
    var argv = [
      root.scriptPath,
      "manual",
      "add",
      "--title=" + t,
      "--win-path=" + wp,
      "--linux-path=" + lp,
      "--json"
    ]
    var launchParts = Model.parseLaunchArgv(launchCmd)
    if (launchParts.length > 0) {
      argv.push("--launch-argv=" + JSON.stringify(launchParts))
    }
    root.actionBusy = true
    root.activeGameId = ""
    root._pendingActionKind = "manual_add"
    root._pendingActionGameId = ""
    root._actionGen = root._startProc(actionProc, actionTimeout, argv)
  }

  function removeManualGame(gameId) {
    if (actionProc.running || root._destroying) return
    var gid = String(gameId || "")
    if (!gid) return
    root.actionBusy = true
    root.activeGameId = gid
    root._pendingActionKind = "manual_remove"
    root._pendingActionGameId = gid
    root._actionGen = root._startProc(
      actionProc,
      actionTimeout,
      [root.scriptPath, "manual", "remove", "--json", "--", gid]
    )
  }

  function handleActionResult(rawStdout, rawStderr, exitCode, timedOut, overflowed) {
    var kind = root._pendingActionKind
    var cloudEnabled = root._pendingCloudEnabled
    root._pendingActionKind = ""
    root._pendingActionGameId = ""
    root.actionBusy = false
    root.activeGameId = ""

    if (timedOut) {
      root.showBannerKey("banner.timeout", "urgent", [], -1, "")
      if (kind === "manual_add") root.manualAddFailed("Operation timed out")
      return
    }
    if (overflowed) {
      root.showBannerKey("banner.outputTooLarge", "urgent", [], -1, "")
      if (kind === "manual_add") root.manualAddFailed("Backend output exceeded safety limit")
      return
    }

    var txt = String(rawStdout || "").trim()
    var parsed = null
    if (txt) {
      try { parsed = JSON.parse(txt) } catch (e) { parsed = null }
    }
    if (exitCode !== 0 || (parsed && parsed.ok === false)) {
      var errDetail = parsed && parsed.message
        ? Model.sanitizeText(parsed.message, 240)
        : Model.sanitizeText(rawStderr || "", 240)
      if (kind === "manual_add") {
        root.manualAddFailed(errDetail || ("Exit " + exitCode))
      }
      var errCode = parsed && parsed.errorCode ? String(parsed.errorCode) : ""
      var backupPath = parsed && parsed.details && parsed.details.backupPath
        ? Model.sanitizeText(parsed.details.backupPath, 240)
        : ""
      if (errCode === "rollback_conflict" && backupPath) {
        root.showBannerKey("banner.rollbackConflict", "urgent", [backupPath], -1, "")
      } else if (errCode === "atomic_create_unsupported") {
        root.showBannerKey("banner.atomicCreateUnsupported", "urgent", [], -1, "")
      } else if (errDetail) {
        root.showBannerKey("", "urgent", [], -1, errDetail)
      } else {
        root.showBannerKey("banner.cmdFailed", "urgent", [String(exitCode)], -1, "")
      }
      return
    }
    if (kind === "play") {
      var title = parsed && parsed.title ? Model.sanitizeText(parsed.title, 64) : ""
      if (title) root.showBannerKey("banner.launched", "ok", [title], -1, "")
      else root.showBannerKey("banner.launchedGeneric", "ok", [], -1, "")
    } else if (kind === "resolve") {
      root.showBannerKey("banner.conflictResolved", "ok", [], -1, "")
      root.reloadAfterMutation()
    } else if (kind === "restore") {
      root.showBannerKey("banner.backupRestored", "ok", [], -1, "")
      root.reloadAfterMutation()
    } else if (kind === "cloud") {
      root.showBannerKey(cloudEnabled ? "banner.cloudEnabled" : "banner.cloudDisabled", "ok", [], -1, "")
      root.reloadAfterMutation()
    } else if (kind === "manual_add") {
      root.showBannerKey("banner.manualAdded", "ok", [], -1, "")
      root.manualAddSucceeded()
      root.reloadAfterMutation()
    } else if (kind === "manual_remove") {
      root.showBannerKey("banner.manualRemoved", "ok", [], -1, "")
      root.reloadAfterMutation()
    }
  }

  Component.onCompleted: {
    if (!root.loadSnapshotFromDisk()) {
      root.refreshStatus()
    }
  }

  Component.onDestruction: {
    root._destroying = true
    root._nextGen++
    snapshotDebounce.stop()
    bannerClearTimer.stop()
    statusTimeout.stop()
    syncTimeout.stop()
    actionTimeout.stop()
    backupsTimeout.stop()
    rebootTimeout.stop()
    statusProc.running = false
    syncProc.running = false
    actionProc.running = false
    backupsProc.running = false
    rebootProc.running = false
  }

  Process {
    id: statusProc
    property int activeGen: 0
    property string stdoutBuf: ""
    property string stderrBuf: ""
    property bool overflowed: false
    property bool timedOut: false
    running: false
    command: []
    stdout: SplitParser {
      splitMarker: ""
      onRead: function(chunk) {
        if (statusProc.overflowed) return
        var s = String(chunk || "")
        if (statusProc.stdoutBuf.length + s.length > root.maxStdoutBytes) {
          statusProc.overflowed = true
          statusProc.running = false
          return
        }
        statusProc.stdoutBuf += s
      }
    }
    stderr: SplitParser {
      splitMarker: ""
      onRead: function(chunk) {
        if (statusProc.overflowed) return
        var s = String(chunk || "")
        if (statusProc.stderrBuf.length + s.length > root.maxStderrBytes) {
          statusProc.overflowed = true
          statusProc.running = false
          return
        }
        statusProc.stderrBuf += s
      }
    }
    onExited: function(exitCode) {
      statusTimeout.stop()
      if (root._destroying || statusProc.activeGen !== root._statusGen) return
      root.loading = false
      if (statusProc.timedOut) {
        root.lastErrorKey = "banner.timeout"
        root.lastErrorDetail = ""
        return
      }
      if (statusProc.overflowed) {
        root.lastErrorKey = "banner.outputTooLarge"
        root.lastErrorDetail = ""
        return
      }
      var txt = String(statusProc.stdoutBuf || "").trim()
      if (!txt) {
        var err = Model.sanitizeText(statusProc.stderrBuf || "", 240)
        if (err) {
          root.lastErrorKey = ""
          root.lastErrorDetail = err
        } else {
          root.lastErrorKey = "banner.statusFailed"
          root.lastErrorDetail = String(exitCode)
        }
        return
      }
      root.applySnapshotPayload(txt)
    }
  }

  Process {
    id: syncProc
    property int activeGen: 0
    property string stdoutBuf: ""
    property string stderrBuf: ""
    property bool overflowed: false
    property bool timedOut: false
    running: false
    command: []
    stdout: SplitParser {
      splitMarker: ""
      onRead: function(chunk) {
        if (syncProc.overflowed) return
        var s = String(chunk || "")
        if (syncProc.stdoutBuf.length + s.length > root.maxStdoutBytes) {
          syncProc.overflowed = true
          syncProc.running = false
          return
        }
        syncProc.stdoutBuf += s
      }
    }
    stderr: SplitParser {
      splitMarker: ""
      onRead: function(chunk) {
        if (syncProc.overflowed) return
        var s = String(chunk || "")
        if (syncProc.stderrBuf.length + s.length > root.maxStderrBytes) {
          syncProc.overflowed = true
          syncProc.running = false
          return
        }
        syncProc.stderrBuf += s
      }
    }
    onExited: function(exitCode) {
      syncTimeout.stop()
      if (root._destroying || syncProc.activeGen !== root._syncGen) return
      var wantsReboot = root._rebootAfterSync
      root._rebootAfterSync = false
      root.syncing = false
      root.activeGameId = ""

      if (syncProc.timedOut) {
        root.showBannerKey("banner.timeout", "urgent", [], -1, "")
        root.reloadAfterMutation()
        return
      }
      if (syncProc.overflowed) {
        root.showBannerKey("banner.outputTooLarge", "urgent", [], -1, "")
        root.reloadAfterMutation()
        return
      }

      var txt = String(syncProc.stdoutBuf || "").trim()
      var parsed = null
      if (txt) {
        try { parsed = JSON.parse(txt) } catch (e) { parsed = null }
      }
      if (exitCode !== 0 || (parsed && parsed.ok === false)) {
        var msg = parsed && parsed.message
          ? Model.sanitizeText(parsed.message, 240)
          : Model.sanitizeText(syncProc.stderrBuf || "", 240)
        var syncErrCode = parsed && parsed.errorCode ? String(parsed.errorCode) : ""
        var syncBackupPath = parsed && parsed.details && parsed.details.backupPath
          ? Model.sanitizeText(parsed.details.backupPath, 240)
          : ""
        if (wantsReboot) {
          root.showBannerKey("banner.rebootCancelledReason", "urgent", [msg || String(exitCode)], -1, "")
        } else if (syncErrCode === "rollback_conflict" && syncBackupPath) {
          root.showBannerKey("banner.rollbackConflict", "urgent", [syncBackupPath], -1, "")
        } else if (syncErrCode === "atomic_create_unsupported") {
          root.showBannerKey("banner.atomicCreateUnsupported", "urgent", [], -1, "")
        } else if (msg) {
          root.showBannerKey("", "urgent", [], -1, msg)
        } else {
          root.showBannerKey("banner.syncFailed", "urgent", [String(exitCode)], -1, "")
        }
        root.reloadAfterMutation()
        return
      }
      var results = parsed && Array.isArray(parsed.results) ? parsed.results : []
      var syncedCount = 0
      var skippedConflict = 0
      var skippedBlocking = 0
      for (var i = 0; i < results.length; i++) {
        var r = results[i]
        if (!r) continue
        if (r.outcome === "synced" || r.outcome === "baseline_updated") syncedCount++
        if (r.outcome === "skipped_conflict" || r.outcome === "skipped_deletion_pending") skippedConflict++
        if (r.outcome === "skipped_running" || r.outcome === "skipped_blocked" || r.outcome === "failed" || r.outcome === "error") skippedBlocking++
      }
      if (wantsReboot) {
        if (skippedConflict > 0 || skippedBlocking > 0) {
          root.showBannerKey(
            "banner.rebootCancelledCounts",
            "urgent",
            [String(skippedConflict), String(skippedBlocking)],
            -1,
            ""
          )
          root.reloadAfterMutation()
          return
        }
        root.showBannerKey("banner.rebootClean", "ok", [], -1, "")
        root._rebootGen = root._startProc(
          rebootProc,
          rebootTimeout,
          [root.homeDir + "/.local/bin/reboot-to-windows"]
        )
        return
      }
      if (syncedCount > 0 && skippedConflict > 0) {
        root.showBannerKey("banner.syncedWithConflicts", "warn", [String(syncedCount), String(skippedConflict)], -1, "")
      } else if (syncedCount > 0) {
        root.showBannerKey("banner.syncedGames", "ok", [String(syncedCount)], syncedCount, "")
      } else if (skippedConflict > 0) {
        root.showBannerKey("banner.conflictsPending", "warn", [String(skippedConflict)], skippedConflict, "")
      } else {
        root.showBannerKey("banner.upToDate", "info", [], -1, "")
      }
      root.reloadAfterMutation()
    }
  }

  Process {
    id: rebootProc
    property int activeGen: 0
    property string stdoutBuf: ""
    property string stderrBuf: ""
    property bool overflowed: false
    property bool timedOut: false
    running: false
    command: []
    stdout: SplitParser {
      splitMarker: ""
      onRead: function(chunk) {
        if (rebootProc.overflowed) return
        var s = String(chunk || "")
        if (rebootProc.stdoutBuf.length + s.length > root.maxStderrBytes) {
          rebootProc.overflowed = true
          rebootProc.running = false
          return
        }
        rebootProc.stdoutBuf += s
      }
    }
    stderr: SplitParser {
      splitMarker: ""
      onRead: function(chunk) {
        if (rebootProc.overflowed) return
        var s = String(chunk || "")
        if (rebootProc.stderrBuf.length + s.length > root.maxStderrBytes) {
          rebootProc.overflowed = true
          rebootProc.running = false
          return
        }
        rebootProc.stderrBuf += s
      }
    }
    onExited: function(exitCode) {
      rebootTimeout.stop()
      if (root._destroying || rebootProc.activeGen !== root._rebootGen) return
      if (rebootProc.timedOut) {
        root.showBannerKey("banner.timeout", "urgent", [], -1, "")
        return
      }
      if (exitCode !== 0) {
        var msg = Model.sanitizeText(rebootProc.stderrBuf || rebootProc.stdoutBuf || ("exit " + exitCode), 200)
        root.showBannerKey("banner.rebootFailed", "urgent", [msg], -1, "")
      }
    }
  }

  Process {
    id: actionProc
    property int activeGen: 0
    property string stdoutBuf: ""
    property string stderrBuf: ""
    property bool overflowed: false
    property bool timedOut: false
    running: false
    command: []
    stdout: SplitParser {
      splitMarker: ""
      onRead: function(chunk) {
        if (actionProc.overflowed) return
        var s = String(chunk || "")
        if (actionProc.stdoutBuf.length + s.length > root.maxStdoutBytes) {
          actionProc.overflowed = true
          actionProc.running = false
          return
        }
        actionProc.stdoutBuf += s
      }
    }
    stderr: SplitParser {
      splitMarker: ""
      onRead: function(chunk) {
        if (actionProc.overflowed) return
        var s = String(chunk || "")
        if (actionProc.stderrBuf.length + s.length > root.maxStderrBytes) {
          actionProc.overflowed = true
          actionProc.running = false
          return
        }
        actionProc.stderrBuf += s
      }
    }
    onExited: function(exitCode) {
      actionTimeout.stop()
      if (root._destroying || actionProc.activeGen !== root._actionGen) return
      root.handleActionResult(actionProc.stdoutBuf, actionProc.stderrBuf, exitCode, actionProc.timedOut, actionProc.overflowed)
    }
  }

  Process {
    id: backupsProc
    property int activeGen: 0
    property string stdoutBuf: ""
    property string stderrBuf: ""
    property bool overflowed: false
    property bool timedOut: false
    running: false
    command: []
    stdout: SplitParser {
      splitMarker: ""
      onRead: function(chunk) {
        if (backupsProc.overflowed) return
        var s = String(chunk || "")
        if (backupsProc.stdoutBuf.length + s.length > root.maxStdoutBytes) {
          backupsProc.overflowed = true
          backupsProc.running = false
          return
        }
        backupsProc.stdoutBuf += s
      }
    }
    stderr: SplitParser {
      splitMarker: ""
      onRead: function(chunk) {
        if (backupsProc.overflowed) return
        var s = String(chunk || "")
        if (backupsProc.stderrBuf.length + s.length > root.maxStderrBytes) {
          backupsProc.overflowed = true
          backupsProc.running = false
          return
        }
        backupsProc.stderrBuf += s
      }
    }
    onExited: function(exitCode) {
      backupsTimeout.stop()
      if (root._destroying || backupsProc.activeGen !== root._backupsGen) return
      root.backupsLoading = false
      if (backupsProc.timedOut) {
        root.backupsList = []
        root.showBannerKey("banner.timeout", "urgent", [], -1, "")
        return
      }
      if (backupsProc.overflowed) {
        root.backupsList = []
        root.showBannerKey("banner.outputTooLarge", "urgent", [], -1, "")
        return
      }
      if (exitCode !== 0) {
        root.backupsList = []
        var err = Model.sanitizeText(backupsProc.stderrBuf || "", 200)
        if (err) root.showBannerKey("", "urgent", [], -1, err)
        else root.showBannerKey("banner.backupsFailed", "urgent", [], -1, "")
        return
      }
      root.backupsList = Model.parseBackups(backupsProc.stdoutBuf)
    }
  }
}
