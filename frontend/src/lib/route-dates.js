// Date-window helpers for RouteListPage. Dates are YYYY-MM-DD strings as used
// by <input type="date">, always in the phone's local timezone.

// Effectively unbounded — predates any comma 3 footage.
export const EPOCH = '2020-01-01'

/** YYYY-MM-DD of a Date in local time (toISOString would give the UTC date) */
function localDateStr(d) {
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

export function todayStr() {
  return localDateStr(new Date())
}
export function daysAgo(n) {
  const d = new Date()
  d.setDate(d.getDate() - n)
  return localDateStr(d)
}
export function monthsAgo(n) {
  const d = new Date()
  d.setMonth(d.getMonth() - n)
  return localDateStr(d)
}

/** Local midnight (or 23:59:59) of a YYYY-MM-DD date, in epoch seconds */
export function dateToEpoch(dateStr, endOfDay = false) {
  if (!dateStr) return null
  const d = new Date(dateStr + (endOfDay ? 'T23:59:59' : 'T00:00:00'))
  return d.getTime() / 1000
}

/**
 * after_gps / before_gps for a date range. A bound that is only the tab's
 * "unbounded" default is left out (from === EPOCH; to while the user has not
 * picked it), because the backend can only list routes without a GPS time
 * when no bound is sent.
 */
export function gpsBounds(dateFrom, dateTo, { toPicked = false } = {}) {
  const opts = {}
  const afterGps = dateFrom === EPOCH ? null : dateToEpoch(dateFrom)
  const beforeGps = toPicked ? dateToEpoch(dateTo, true) : null
  if (afterGps) opts.afterGps = afterGps
  if (beforeGps) opts.beforeGps = beforeGps
  return opts
}
