// Formatting/parsing helpers for the niziul.tuxedo plugin.

var DAY_MS = 86400000
var DAY_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
var MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

function parseScan(raw) {
  var empty = { tasks: [], overdueCount: 0, todayCount: 0, notify: [], doneTasks: [], digestFired: false }
  try {
    var data = JSON.parse(String(raw || "{}"))
    if (!data || !Array.isArray(data.tasks)) return empty
    return {
      tasks: data.tasks,
      overdueCount: data.overdueCount || 0,
      todayCount: data.todayCount || 0,
      notify: Array.isArray(data.notify) ? data.notify : [],
      doneTasks: Array.isArray(data.doneTasks) ? data.doneTasks : [],
      digestFired: data.digestFired === true
    }
  } catch (e) {
    return empty
  }
}

// "2026-08-24T18:00" -> { label: "overdue · today 18:00", state: "overdue|today|future" }
// Day part becomes today/tomorrow/yesterday, then weekday (within a week),
// then "Mon D". Date-only dues arrive as T23:59 (end of day — also keeps the
// string parsing as local time, not UTC) with allDay=true so no time shows.
function relativeDue(dueStr, allDay) {
  var s = String(dueStr || "")
  if (!s) return { label: "", state: "future" }
  var d = new Date(s)
  if (isNaN(d.getTime())) return { label: s, state: "future" }
  var now = new Date()
  function midnight(x) { return new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime() }
  var diffDays = Math.round((midnight(d) - midnight(now)) / DAY_MS)
  var timed = s.indexOf("T") !== -1 && allDay !== true
  var isPast = d.getTime() < now.getTime()
  var day
  if (diffDays === 0) day = "today"
  else if (diffDays === 1) day = "tomorrow"
  else if (diffDays === -1) day = "yesterday"
  else if (diffDays >= -6 && diffDays <= 6) day = DAY_NAMES[d.getDay()]
  else day = MONTH_NAMES[d.getMonth()] + " " + d.getDate()
  var time = timed ? " " + s.substring(11, 16) : ""
  var label = (isPast ? "overdue · " : "") + day + time
  var state = isPast ? "overdue" : (diffDays === 0 ? "today" : "future")
  return { label: label, state: state }
}

// "2026-08-24T18:00" -> "18:00"; date-only dues -> "anytime"
function dueLabel(due, allDay) {
  var s = String(due || "")
  if (s.indexOf("T") !== -1 && allDay !== true) return s.substring(11, 16)
  return "anytime"
}

function shortLabel(task) {
  var text = String(task.text || "").trim()
  if (text.length > 64) text = text.substring(0, 61) + "..."
  return relativeDue(task.due, task.allDay).label + " - " + text
}

function summaryLine(tasks) {
  if (!tasks || tasks.length === 0) return ""
  var parts = []
  for (var i = 0; i < Math.min(3, tasks.length); i++) parts.push(shortLabel(tasks[i]))
  if (tasks.length > 3) parts.push("+" + (tasks.length - 3) + " more")
  return parts.join("\n")
}

// "2026-08-24T18:00" -> "Aug 24 18:00"; allDay -> "Aug 24"
function shortDue(due, allDay) {
  var s = String(due || "")
  if (!s) return ""
  var d = new Date(s)
  if (isNaN(d.getTime())) return s
  var month = MONTH_NAMES[d.getMonth()]
  var day = d.getDate()
  if (s.indexOf("T") === -1 || allDay === true) return month + " " + day
  return month + " " + day + " " + s.substring(11, 16)
}

function filterList(value) {
  return String(value || "").split(",").map(function(p) {
    return p.trim().replace(/^\+/, "")
  }).filter(function(p) { return p !== "" }).join(",")
}

if (typeof module !== "undefined") {
  module.exports = {
    parseScan: parseScan,
    relativeDue: relativeDue,
    dueLabel: dueLabel,
    shortDue: shortDue,
    shortLabel: shortLabel,
    summaryLine: summaryLine,
    filterList: filterList
  }
}
