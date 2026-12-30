// Pure helpers for the GardePro bar widget. Kept free of QML imports so the
// parsing, bounds, and output-sanitizing rules can be unit-tested with node.

var EVENT_PREFIX = "@@GARDECAM@@ "

var KNOWN_EVENTS = {
  stage: true,
  plan: true,
  progress: true,
  status: true,
  complete: true
}

var KNOWN_STAGES = {
  waking: true,
  joining: true,
  connected: true,
  restoring: true,
  restored: true
}

function boundedInt(value, fallback, min, max) {
  var n = Number(value)
  if (!isFinite(n)) return fallback
  n = Math.floor(n)
  if (n < min) n = min
  if (n > max) n = max
  return n
}

function boundedNumber(value, fallback, min, max) {
  var n = Number(value)
  if (!isFinite(n)) return fallback
  if (n < min) n = min
  if (n > max) n = max
  return n
}

// Single-line, control-character-free string for PlainText labels and logs.
function cleanLine(text, maxLen) {
  var s = text === undefined || text === null ? "" : String(text)
  s = s.replace(/[\x00-\x1f\x7f]+/g, " ").replace(/ {2,}/g, " ").replace(/^ | $/g, "")
  var limit = (typeof maxLen === "number" && maxLen > 0) ? Math.floor(maxLen) : 220
  if (s.length > limit) s = s.substring(0, Math.max(1, limit - 1)) + "…"
  return s
}

// Safe for every text sink (PlainText, StyledText, or AutoText) without HTML
// entity artifacts: angle brackets become guillemets so no tag can ever open.
function plainSafe(text, maxLen) {
  return cleanLine(text, maxLen).replace(/</g, "‹").replace(/>/g, "›")
}

function stripLeadingDashes(s) {
  var out = s
  while (out.charAt(0) === "-") out = out.substring(1)
  out = out.replace(/^ +/, "")
  return out
}

function safeHeadline(text, fallback, maxLen) {
  var s = stripLeadingDashes(plainSafe(text, maxLen || 100))
  if (!s || s === "…") s = stripLeadingDashes(plainSafe(fallback || "GardePro", 100))
  return s || "GardePro"
}

// omarchy-notification-send treats a description starting with a known flag
// (like "--exec" or "-u") as an option instead of body text. Strip leading
// dashes so untrusted body text can never be parsed as a command option.
function safeBody(text, fallback, maxLen) {
  var s = stripLeadingDashes(plainSafe(text, maxLen || 240))
  if (!s) s = stripLeadingDashes(plainSafe(fallback || "GardePro sync", maxLen || 240))
  return s || "GardePro sync"
}

function notificationArgs(opts) {
  opts = opts || {}
  var urgency = opts.urgency === "normal" || opts.urgency === "critical" ? opts.urgency : "low"
  return [
    "omarchy-notification-send",
    "--app-name", "GardePro",
    "-g", String(opts.glyph || "󰶶"),
    "-u", urgency,
    safeHeadline(opts.headline, opts.fallbackTitle || "GardePro"),
    safeBody(opts.body, opts.fallbackBody || opts.fallbackTitle || "GardePro", 260),
    "--exec", "xdg-open", String(opts.mediaDir || "")
  ]
}

function parseEventLine(line) {
  var raw = line === undefined || line === null ? "" : String(line)
  if (raw.indexOf(EVENT_PREFIX) !== 0) return null
  // Bound the JSON payload size we are willing to parse.
  if (raw.length > 65536) return null
  var obj
  try {
    obj = JSON.parse(raw.substring(EVENT_PREFIX.length))
  } catch (e) {
    return null
  }
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) return null
  if (typeof obj.event !== "string" || !KNOWN_EVENTS[obj.event]) return null

  if (obj.event === "stage") {
    var st = typeof obj.stage === "string" ? obj.stage : ""
    if (!KNOWN_STAGES[st]) return null
    return { event: "stage", stage: st }
  }
  if (obj.event === "plan") {
    return {
      event: "plan",
      files: boundedInt(obj.files, 0, 0, 1000000),
      megabytes: boundedNumber(obj.megabytes, 0, 0, 1e12),
      already: boundedInt(obj.already, 0, 0, 100000000)
    }
  }
  if (obj.event === "progress") {
    return {
      event: "progress",
      done: boundedInt(obj.done, 0, 0, 1000000),
      total: boundedInt(obj.total, 0, 0, 1000000),
      downloaded: boundedInt(obj.downloaded, 0, 0, 1000000),
      ok: obj.ok === true,
      name: cleanLine(obj.name, 120)
    }
  }
  if (obj.event === "status") {
    return {
      event: "status",
      batteryPct: boundedNumber(obj.batteryPct, -1, -1, 100),
      batteryMv: boundedInt(obj.batteryMv, -1, -1, 10000),
      sdUsedMb: boundedNumber(obj.sdUsedMb, 0, 0, 1e9),
      sdTotalMb: boundedNumber(obj.sdTotalMb, 0, 0, 1e9),
      photos: boundedInt(obj.photos, 0, 0, 10000000),
      videos: boundedInt(obj.videos, 0, 0, 10000000),
      pending: boundedInt(obj.pending, 0, 0, 10000000)
    }
  }
  // complete
  return {
    event: "complete",
    downloaded: boundedInt(obj.downloaded, 0, 0, 1000000),
    failed: boundedInt(obj.failed, 0, 0, 1000000),
    planned: boundedInt(obj.planned, 0, 0, 1000000),
    done: boundedInt(obj.done, 0, 0, 1000000),
    seconds: boundedInt(obj.seconds, 0, 0, 86400)
  }
}

// Returns a NEW array (QML change notification requires a new reference),
// drops backend protocol/BLE chatter (including Wi-Fi passwords in BLE JSON),
// and collapses consecutive duplicates such as repeated "OK" lines.
function pushLog(lines, line, maxLines) {
  var raw = line === undefined || line === null ? "" : String(line)
  if (raw.indexOf(EVENT_PREFIX) === 0) return Array.isArray(lines) ? lines.slice() : []
  if (raw.indexOf("[BLE] camera said:") !== -1) return Array.isArray(lines) ? lines.slice() : []
  var clean = cleanLine(raw, 200)
  if (!clean || clean === "{" || clean === "}") return Array.isArray(lines) ? lines.slice() : []

  var out = Array.isArray(lines) ? lines.slice() : []
  if (out.length > 0 && out[out.length - 1] === clean) return out
  out.push(clean)
  var cap = (typeof maxLines === "number" && maxLines > 0) ? Math.floor(maxLines) : 40
  while (out.length > cap) out.shift()
  return out
}

// Builds the exact string bound to WidgetButton.tooltipText.
function tooltipFor(opts) {
  opts = opts || {}
  if (opts.running) {
    var tmpl = String(opts.runningTemplate || "%1")
    var detail = plainSafe(opts.phaseText || "", 90)
    return plainSafe(tmpl.replace("%1", detail), 200)
  }
  if (opts.failed) return plainSafe(opts.failedText || opts.idleText || "", 200)
  return plainSafe(opts.idleText || "", 200)
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    EVENT_PREFIX: EVENT_PREFIX,
    cleanLine: cleanLine,
    plainSafe: plainSafe,
    safeHeadline: safeHeadline,
    safeBody: safeBody,
    notificationArgs: notificationArgs,
    parseEventLine: parseEventLine,
    pushLog: pushLog,
    tooltipFor: tooltipFor
  }
}
