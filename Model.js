var MAX_GAMES = 200
var MAX_FILES_PREVIEW = 40
var MAX_BACKUPS = 50
var MAX_JSON_BYTES = 2 * 1024 * 1024

function sanitizeText(value, maxLen) {
  var limit = typeof maxLen === "number" && maxLen > 0 ? Math.floor(maxLen) : 120
  var text = String(value === undefined || value === null ? "" : value)
  // Strip C0, DEL, C1, and Unicode bidi control characters
  text = text.replace(/[\u0000-\u001f\u007f-\u009f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/g, " ")
  text = text.replace(/[<>&]/g, function(ch) {
    if (ch === "<") return "("
    if (ch === ">") return ")"
    return "+"
  })
  text = text.replace(/\s+/g, " ").trim()
  if (text.length > limit) {
    return text.slice(0, Math.max(1, limit - 1)) + "…"
  }
  return text
}

function neutralizeMarkup(value, maxLen) {
  return sanitizeText(value, maxLen)
}

function clampInt(value, fallback) {
  var n = Number(value)
  if (!isFinite(n)) return fallback
  return Math.max(0, Math.floor(n))
}

function safePath(value, maxLen) {
  var limit = typeof maxLen === "number" && maxLen > 0 ? Math.floor(maxLen) : 512
  var text = String(value === undefined || value === null ? "" : value)
  text = text.replace(/[\u0000-\u001f\u007f-\u009f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/g, "").trim()
  if (text.length > limit) return ""
  return text
}

function safeImagePath(value, maxLen) {
  var p = safePath(value, maxLen)
  if (!p) return ""
  if (p.charAt(0) !== "/") return ""
  if (/(^|\/)\.\.(\/|$)/.test(p)) return ""
  if (!/\.(png|jpe?g|webp)$/i.test(p)) return ""
  return p
}

function parseLaunchArgv(raw) {
  var text = String(raw === undefined || raw === null ? "" : raw).trim()
  if (!text) return []
  var args = []
  var cur = ""
  var quote = ""
  var escaping = false
  for (var i = 0; i < text.length; i++) {
    var ch = text.charAt(i)
    if (escaping) {
      cur += ch
      escaping = false
    } else if (ch === "\\" && quote !== "'") {
      escaping = true
    } else if (quote) {
      if (ch === quote) quote = ""
      else cur += ch
    } else if (ch === "'" || ch === '"') {
      quote = ch
    } else if (/\s/.test(ch)) {
      if (cur.length > 0) {
        args.push(cur)
        cur = ""
      }
    } else {
      cur += ch
    }
  }
  if (cur.length > 0) args.push(cur)
  return args
}

function normalizeConflictSide(raw) {
  var obj = raw && typeof raw === "object" ? raw : {}
  var changedRaw = Array.isArray(obj.changedFiles) ? obj.changedFiles : []
  var changed = []
  var lim = Math.min(changedRaw.length, MAX_FILES_PREVIEW)
  for (var i = 0; i < lim; i++) {
    var cf = changedRaw[i]
    if (!cf || typeof cf !== "object") continue
    changed.push({
      rootId: sanitizeText(cf.rootId || "", 48),
      relPath: sanitizeText(cf.relPath || "", 160),
      fileState: sanitizeText(cf.state || "", 48),
      bytes: clampInt(cf.bytes, 0),
      mtime: cf.mtime ? sanitizeText(cf.mtime, 40) : "",
      sha256: sanitizeText(cf.sha256 || "", 64)
    })
  }
  return {
    fileCount: clampInt(obj.fileCount, 0),
    totalBytes: clampInt(obj.totalBytes, 0),
    latestMtime: obj.latestMtime ? sanitizeText(obj.latestMtime, 40) : "",
    changedFiles: changed
  }
}

function normalizeGame(raw) {
  if (!raw || typeof raw !== "object") return null
  var id = sanitizeText(raw.id || "", 128)
  if (!id) return null
  var cloudObj = raw.cloud && typeof raw.cloud === "object" ? raw.cloud : {}
  var coverObj = raw.cover && typeof raw.cover === "object" ? raw.cover : {}
  var iconObj = raw.icon && typeof raw.icon === "object" ? raw.icon : {}
  var statsObj = raw.stats && typeof raw.stats === "object" ? raw.stats : {}
  var launchObj = raw.launch && typeof raw.launch === "object" ? raw.launch : {}

  var rawCoverKind = coverObj.kind === "file" ? "file" : (coverObj.kind === "icon" ? "icon" : "generated")
  var coverPath = (rawCoverKind === "file" || rawCoverKind === "icon") ? safeImagePath(coverObj.path || "", 512) : ""
  var coverKind = coverPath ? rawCoverKind : "generated"

  var rawIconKind = iconObj.kind === "file" ? "file" : "none"
  var iconPath = rawIconKind === "file" ? safeImagePath(iconObj.path || "", 512) : ""
  var iconKind = iconPath ? "file" : "none"

  var conflictObj = raw.conflict && typeof raw.conflict === "object" ? {
    kind: sanitizeText(raw.conflict.kind || "both_modified", 48),
    reasonText: sanitizeText(raw.conflict.reasonText || "", 320),
    windows: normalizeConflictSide(raw.conflict.windows),
    omarchy: normalizeConflictSide(raw.conflict.omarchy)
  } : null

  return {
    id: id,
    isManual: id.indexOf("manual:") === 0 || raw.source === "manual",
    title: sanitizeText(raw.title || id, 120),
    steamAppId: raw.steamAppId ? clampInt(raw.steamAppId, 0) : 0,
    installedOnOmarchy: raw.installedOnOmarchy === true,
    installedOnWindows: raw.installedOnWindows === true,
    prefixReady: raw.prefixReady === true,
    running: raw.running === true,
    cloudDetected: cloudObj.detected === true,
    cloudProvider: sanitizeText(cloudObj.provider || "", 32),
    cloudSyncOverride: cloudObj.syncOverrideEnabled === true,
    autoSync: raw.autoSync !== false,
    registrySaves: sanitizeText(raw.registrySaves || "none", 32),
    coverKind: coverKind,
    coverPath: coverPath,
    iconKind: iconKind,
    iconPath: iconPath,
    statusKey: sanitizeText(raw.status || "blocked", 40),
    statusLabel: sanitizeText(raw.statusLabel || raw.status || "Unknown", 64),
    syncDirection: sanitizeText(raw.syncDirection || "none", 32),
    canSync: raw.canSync === true,
    syncDisabledReason: sanitizeText(raw.syncDisabledReason || "", 260),
    canPlay: raw.canPlay === true,
    playDisabledReason: sanitizeText(raw.playDisabledReason || "", 120),
    displayLauncher: sanitizeText(launchObj.displayLauncher || "", 64),
    changedFilesCount: clampInt(statsObj.changedFilesCount, 0),
    totalFilesWindows: clampInt(statsObj.totalFilesWindows, 0),
    totalFilesOmarchy: clampInt(statsObj.totalFilesOmarchy, 0),
    windowsTotalBytes: clampInt(statsObj.windowsTotalBytes, 0),
    omarchyTotalBytes: clampInt(statsObj.omarchyTotalBytes, 0),
    windowsLatestMtime: statsObj.windowsLatestMtime ? sanitizeText(statsObj.windowsLatestMtime, 40) : "",
    omarchyLatestMtime: statsObj.omarchyLatestMtime ? sanitizeText(statsObj.omarchyLatestMtime, 40) : "",
    lastSyncedAt: statsObj.lastSyncedAt ? sanitizeText(statsObj.lastSyncedAt, 40) : "",
    backupCount: clampInt(statsObj.backupCount, 0),
    conflict: conflictObj
  }
}

function defaultDrive() {
  return {
    uuid: "",
    device: "",
    mountPoint: "",
    driveState: "unmounted",
    writable: false,
    reasonCode: "unmounted",
    reasonText: "",
    userProfileFound: false
  }
}

function defaultSummary() {
  return {
    totalGames: 0,
    needsSyncCount: 0,
    conflictCount: 0,
    syncedCount: 0,
    blockedOrUnsupportedCount: 0,
    lastAutoSyncAt: "",
    lastAutoSyncResult: ""
  }
}

function defaultCapabilities() {
  return {
    rebootToWindows: false
  }
}

function isDriveErrorState(driveState) {
  var ds = String(driveState || "unmounted")
  return ds === "windows_hibernated"
    || ds === "volume_dirty"
    || ds === "bitlocker_locked"
    || ds === "profile_missing"
    || ds === "profile_ambiguous"
}

function isDriveWritable(drive) {
  if (!drive || typeof drive !== "object") return false
  var ds = String(drive.driveState || "unmounted")
  return drive.writable === true && ds === "ready_rw" && !isDriveErrorState(ds)
}

function parseSnapshot(rawText) {
  var text = String(rawText === undefined || rawText === null ? "" : rawText).trim()
  if (!text) {
    return {
      ok: false,
      errorCode: "empty_snapshot",
      error: "",
      drive: defaultDrive(),
      summary: defaultSummary(),
      capabilities: defaultCapabilities(),
      games: [],
      generatedAt: ""
    }
  }
  if (text.length > MAX_JSON_BYTES) {
    return {
      ok: false,
      errorCode: "snapshot_too_large",
      error: "",
      drive: defaultDrive(),
      summary: defaultSummary(),
      capabilities: defaultCapabilities(),
      games: [],
      generatedAt: ""
    }
  }
  var parsed
  try {
    parsed = JSON.parse(text)
  } catch (e) {
    return {
      ok: false,
      errorCode: "invalid_json",
      error: "",
      drive: defaultDrive(),
      summary: defaultSummary(),
      capabilities: defaultCapabilities(),
      games: [],
      generatedAt: ""
    }
  }
  if (!parsed || typeof parsed !== "object") {
    return {
      ok: false,
      errorCode: "malformed_snapshot",
      error: "",
      drive: defaultDrive(),
      summary: defaultSummary(),
      capabilities: defaultCapabilities(),
      games: [],
      generatedAt: ""
    }
  }
  if (parsed.ok === false) {
    return {
      ok: false,
      errorCode: sanitizeText(parsed.errorCode || "backend_error", 64),
      error: sanitizeText(parsed.message || "", 280),
      drive: defaultDrive(),
      summary: defaultSummary(),
      capabilities: defaultCapabilities(),
      games: [],
      generatedAt: ""
    }
  }
  var dRaw = parsed.drive && typeof parsed.drive === "object" ? parsed.drive : {}
  var drive = {
    uuid: sanitizeText(dRaw.uuid || "", 80),
    device: sanitizeText(dRaw.device || "", 64),
    mountPoint: safePath(dRaw.mountPoint || "", 256),
    driveState: sanitizeText(dRaw.state || "unmounted", 40),
    writable: dRaw.writable === true,
    reasonCode: sanitizeText(dRaw.reasonCode || "", 48),
    reasonText: sanitizeText(dRaw.reasonText || "", 280),
    userProfileFound: dRaw.userProfileFound === true
  }
  var sRaw = parsed.summary && typeof parsed.summary === "object" ? parsed.summary : {}
  var cRaw = parsed.capabilities && typeof parsed.capabilities === "object" ? parsed.capabilities : {}
  var capabilities = {
    rebootToWindows: cRaw.rebootToWindows === true
  }
  var gamesRaw = Array.isArray(parsed.games) ? parsed.games : []
  var games = []
  var lim = Math.min(gamesRaw.length, MAX_GAMES)
  for (var i = 0; i < lim; i++) {
    var g = normalizeGame(gamesRaw[i])
    if (g) games.push(g)
  }
  var summary = {
    totalGames: clampInt(sRaw.totalGames !== undefined ? sRaw.totalGames : games.length, games.length),
    needsSyncCount: clampInt(sRaw.needsSyncCount, 0),
    conflictCount: clampInt(sRaw.conflictCount, 0),
    syncedCount: clampInt(sRaw.syncedCount, 0),
    blockedOrUnsupportedCount: clampInt(sRaw.blockedOrUnsupportedCount, 0),
    lastAutoSyncAt: sRaw.lastAutoSyncAt ? sanitizeText(sRaw.lastAutoSyncAt, 40) : "",
    lastAutoSyncResult: sRaw.lastAutoSyncResult ? sanitizeText(sRaw.lastAutoSyncResult, 32) : ""
  }
  return {
    ok: true,
    errorCode: "",
    error: "",
    drive: drive,
    summary: summary,
    capabilities: capabilities,
    games: games,
    generatedAt: parsed.generatedAt ? sanitizeText(parsed.generatedAt, 40) : ""
  }
}

function parseBackups(rawText) {
  var text = String(rawText === undefined || rawText === null ? "" : rawText).trim()
  if (!text || text.length > MAX_JSON_BYTES) return []
  try {
    var parsed = JSON.parse(text)
    if (!parsed || !Array.isArray(parsed.backups)) return []
    var out = []
    var lim = Math.min(parsed.backups.length, MAX_BACKUPS)
    for (var i = 0; i < lim; i++) {
      var b = parsed.backups[i]
      if (!b || typeof b !== "object") continue
      out.push({
        backupId: sanitizeText(b.backupId || "", 96),
        createdAt: sanitizeText(b.createdAt || "", 40),
        targetSide: sanitizeText(b.targetSide || "", 24),
        trigger: sanitizeText(b.trigger || "", 40),
        totalFiles: clampInt(b.totalFiles, 0),
        totalBytes: clampInt(b.totalBytes, 0),
        emptyBeforeSync: b.emptyBeforeSync === true
      })
    }
    return out
  } catch (e) {
    return []
  }
}

function filterGames(games, filterKey, searchText) {
  var list = Array.isArray(games) ? games : []
  var fk = String(filterKey || "all")
  var query = String(searchText || "").trim().toLowerCase()
  var out = []
  for (var i = 0; i < list.length; i++) {
    var g = list[i]
    if (!g) continue
    if (fk === "needs_sync") {
      if (g.statusKey !== "windows_newer" && g.statusKey !== "omarchy_newer"
          && g.statusKey !== "conflict" && g.statusKey !== "deletion_pending") {
        continue
      }
    } else if (fk === "installed") {
      if (!g.installedOnOmarchy) continue
    }
    if (query) {
      var hay = (g.title + " " + g.id + " " + g.statusLabel + " " + g.displayLauncher).toLowerCase()
      if (hay.indexOf(query) === -1) continue
    }
    out.push(g)
  }
  return out
}

function statusPresentation(statusKey) {
  switch (String(statusKey || "")) {
    case "synced":
      return { glyph: "\u{F012C}", tone: "ok", key: "status.synced" }
    case "windows_newer":
      return { glyph: "\u{F0045}", tone: "accent", key: "status.windows_newer" }
    case "omarchy_newer":
      return { glyph: "\u{F005D}", tone: "accent", key: "status.omarchy_newer" }
    case "conflict":
      return { glyph: "\u{F0026}", tone: "urgent", key: "status.conflict" }
    case "deletion_pending":
      return { glyph: "\u{F0026}", tone: "urgent", key: "status.deletion_pending" }
    case "cloud_managed":
      return { glyph: "\u{F015F}", tone: "muted", key: "status.cloud_managed" }
    case "running":
      return { glyph: "\u{F040A}", tone: "ok", key: "status.running" }
    case "needs_first_run":
      return { glyph: "\u{F0450}", tone: "warn", key: "status.needs_first_run" }
    case "windows_only":
      return { glyph: "\u{F05B3}", tone: "muted", key: "status.windows_only" }
    case "shared_storage":
      return { glyph: "\u{F0337}", tone: "ok", key: "status.shared_storage" }
    case "unsupported_registry":
      return { glyph: "\u{F015A}", tone: "warn", key: "status.unsupported_registry" }
    case "unsupported_native":
      return { glyph: "\u{F015A}", tone: "muted", key: "status.unsupported_native" }
    case "blocked":
    default:
      return { glyph: "\u{F0026}", tone: "warn", key: "status.blocked" }
  }
}

function drivePresentation(drive) {
  var st = drive && drive.driveState ? String(drive.driveState) : "unmounted"
  switch (st) {
    case "ready_rw":
      return { glyph: "\u{F02CA}", tone: "ok", key: "drive.ready_rw", dot: true }
    case "read_only":
      return { glyph: "\u{F033E}", tone: "warn", key: "drive.read_only", dot: true }
    case "windows_hibernated":
      return { glyph: "\u{F0026}", tone: "urgent", key: "drive.windows_hibernated", dot: true }
    case "volume_dirty":
      return { glyph: "\u{F0026}", tone: "urgent", key: "drive.volume_dirty", dot: true }
    case "bitlocker_locked":
      return { glyph: "\u{F033E}", tone: "urgent", key: "drive.bitlocker_locked", dot: true }
    case "profile_missing":
      return { glyph: "\u{F0026}", tone: "urgent", key: "drive.profile_missing", dot: true }
    case "profile_ambiguous":
      return { glyph: "\u{F0026}", tone: "urgent", key: "drive.profile_ambiguous", dot: true }
    case "unmounted":
    default:
      return { glyph: "\u{F015A}", tone: "warn", key: "drive.unmounted", dot: false }
  }
}

function sideHasDeletion(sideObj) {
  if (!sideObj || !Array.isArray(sideObj.changedFiles)) return false
  for (var i = 0; i < sideObj.changedFiles.length; i++) {
    var cf = sideObj.changedFiles[i]
    if (cf && String(cf.fileState || "").indexOf("deleted") !== -1) return true
  }
  return false
}

// Returns 0 (windows) or 1 (omarchy). For deletion_pending, pre-selects the
// surviving side when selectable so hitting Enter never confirms an accidental delete.
function preferredConflictSide(conflictObj, driveWritable) {
  if (!driveWritable) return 0
  if (!conflictObj || typeof conflictObj !== "object") return 0
  if (conflictObj.kind === "deletion_pending") {
    var winDel = sideHasDeletion(conflictObj.windows)
    var linDel = sideHasDeletion(conflictObj.omarchy)
    if (winDel && !linDel) return 1
    if (linDel && !winDel) return 0
    var wc = conflictObj.windows ? Number(conflictObj.windows.fileCount || 0) : 0
    var lc = conflictObj.omarchy ? Number(conflictObj.omarchy.fileCount || 0) : 0
    if (lc > wc) return 1
    return 0
  }
  return 0
}

function formatBytes(value) {
  var bytes = Number(value)
  if (!isFinite(bytes) || bytes < 0) return "0 B"
  if (bytes === 0) return "0 B"
  var units = ["B", "KB", "MB", "GB"]
  var idx = 0
  var num = bytes
  while (num >= 1024 && idx < units.length - 1) {
    num /= 1024
    idx++
  }
  return (idx === 0 ? Math.round(num) : (num >= 10 ? num.toFixed(0) : num.toFixed(1))) + " " + units[idx]
}

function titleHash(title) {
  var str = String(title || "Game")
  var h = 2166136261
  for (var i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  return Math.abs(h)
}

function tileHue(title) {
  return (titleHash(title) % 360) / 360.0
}

function titleInitials(title) {
  var clean = sanitizeText(title || "G", 64)
  var parts = clean.split(/[\s:\-–—_]+/)
  var out = ""
  for (var i = 0; i < parts.length && out.length < 2; i++) {
    var word = parts[i]
    if (!word) continue
    var low = word.toLowerCase()
    if (low === "the" || low === "of" || low === "a" || low === "an") continue
    out += word.charAt(0).toUpperCase()
  }
  return out || clean.charAt(0).toUpperCase() || "G"
}

function parseHexColor(hex) {
  var s = String(hex || "").trim().replace(/^#/, "")
  if (s.length === 3) {
    s = s.charAt(0) + s.charAt(0) + s.charAt(1) + s.charAt(1) + s.charAt(2) + s.charAt(2)
  }
  if (s.length === 8) s = s.slice(2)
  if (s.length !== 6 || !/^[0-9a-fA-F]{6}$/.test(s)) return null
  return {
    r: parseInt(s.slice(0, 2), 16) / 255,
    g: parseInt(s.slice(2, 4), 16) / 255,
    b: parseInt(s.slice(4, 6), 16) / 255
  }
}

function relativeLuminance(hex) {
  var rgb = parseHexColor(hex)
  if (!rgb) return 0
  function ch(v) { return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4) }
  return 0.2126 * ch(rgb.r) + 0.7152 * ch(rgb.g) + 0.0722 * ch(rgb.b)
}

function isDarkColor(hex) {
  return relativeLuminance(hex) < 0.35
}

function contrastRatio(hexA, hexB) {
  var l1 = relativeLuminance(hexA)
  var l2 = relativeLuminance(hexB)
  var hi = Math.max(l1, l2)
  var lo = Math.min(l1, l2)
  return (hi + 0.05) / (lo + 0.05)
}

function pickReadableText(bgHex, preferredHex) {
  var pref = preferredHex || "#f4f6f8"
  if (contrastRatio(bgHex, pref) >= 4.5) return pref
  var light = "#f4f6f8"
  var dark = "#0e1116"
  return contrastRatio(bgHex, light) >= contrastRatio(bgHex, dark) ? light : dark
}

if (typeof module !== "undefined") {
  module.exports = {
    MAX_GAMES: MAX_GAMES,
    MAX_FILES_PREVIEW: MAX_FILES_PREVIEW,
    MAX_BACKUPS: MAX_BACKUPS,
    MAX_JSON_BYTES: MAX_JSON_BYTES,
    sanitizeText: sanitizeText,
    neutralizeMarkup: neutralizeMarkup,
    safePath: safePath,
    safeImagePath: safeImagePath,
    parseLaunchArgv: parseLaunchArgv,
    defaultDrive: defaultDrive,
    defaultSummary: defaultSummary,
    defaultCapabilities: defaultCapabilities,
    isDriveErrorState: isDriveErrorState,
    isDriveWritable: isDriveWritable,
    parseSnapshot: parseSnapshot,
    parseBackups: parseBackups,
    filterGames: filterGames,
    statusPresentation: statusPresentation,
    drivePresentation: drivePresentation,
    preferredConflictSide: preferredConflictSide,
    formatBytes: formatBytes,
    tileHue: tileHue,
    titleInitials: titleInitials,
    relativeLuminance: relativeLuminance,
    isDarkColor: isDarkColor,
    contrastRatio: contrastRatio,
    pickReadableText: pickReadableText
  }
}

// Presentation only: how a game counts in the library summary.
function attentionGroup(statusKey) {
  switch (String(statusKey || "")) {
    case "conflict":
    case "deletion_pending":
      return "choose"
    case "windows_newer":
    case "omarchy_newer":
      return "sync"
    case "synced":
    case "shared_storage":
      return "safe"
    default:
      return "other"
  }
}

function summarizeGames(games) {
  var counts = { choose: 0, sync: 0, safe: 0, other: 0 }
  var list = Array.isArray(games) ? games : []
  for (var i = 0; i < list.length; i++) {
    if (list[i]) counts[attentionGroup(list[i].statusKey)] += 1
  }
  return counts
}

// Games that need you come first; everything else keeps the backend's order.
function attentionFirst(games) {
  var list = Array.isArray(games) ? games : []
  var choose = [], sync = [], rest = []
  for (var i = 0; i < list.length; i++) {
    var group = list[i] ? attentionGroup(list[i].statusKey) : "other"
    if (group === "choose") choose.push(list[i])
    else if (group === "sync") sync.push(list[i])
    else rest.push(list[i])
  }
  return choose.concat(sync, rest)
}
