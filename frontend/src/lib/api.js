// API layer for connect-on-device
// All fetch functions target the comma-compatible /v1 endpoints

/** Route identifier for API URLs — local_id is the canonical key (e.g. "00000123--ecd17bc154") */
const routeId = (name) => name

/**
 * Build the Error for a non-OK response: the backend's JSON `error` string when
 * the body carries one, else `name: status`. `status` and the parsed `body`
 * (or null) are kept on the error.
 */
export async function responseError(res, name) {
  let body = null
  try { body = await res.json() } catch {}
  const msg = typeof body?.error === 'string' && body.error ? body.error : `${name}: ${res.status}`
  const err = new Error(msg)
  err.status = res.status
  err.body = body
  return err
}

// ── Device & auth ───────────────────────────────────────────

export async function fetchDevices() {
  const res = await fetch('/v1/me/devices/')
  if (!res.ok) throw await responseError(res, 'fetchDevices')
  return res.json()
}

export async function fetchStorage() {
  const res = await fetch('/v1/storage')
  if (!res.ok) throw await responseError(res, 'fetchStorage')
  return res.json()
}

export async function fetchHealth() {
  const res = await fetch('/health')
  if (!res.ok) return null
  return res.json()
}

// ── Routes ──────────────────────────────────────────────────

export async function fetchRoutes(dongleId, { limit = 5, offset, beforeCounter, filter, afterGps, beforeGps } = {}) {
  let url = `/v1/devices/${dongleId}/routes?limit=${limit}`
  if (offset != null) url += `&offset=${offset}`
  if (beforeCounter != null) url += `&before_counter=${beforeCounter}`
  if (filter) url += `&filter=${filter}`
  if (afterGps != null) url += `&after_gps=${afterGps}`
  if (beforeGps != null) url += `&before_gps=${beforeGps}`
  const res = await fetch(url)
  if (!res.ok) throw await responseError(res, 'fetchRoutes')
  return res.json()
}

export async function fetchRoute(routeName) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/`)
  if (!res.ok) throw await responseError(res, 'fetchRoute')
  return res.json()
}

export async function fetchRouteFiles(routeName) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/files`)
  if (!res.ok) throw await responseError(res, 'fetchRouteFiles')
  return res.json()
}

export async function enrichRoute(routeName) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/enrich`, { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'enrichRoute')
  return res.json()
}

export async function scanRoute(localId) {
  const res = await fetch(`/v1/route/${localId}/scan`, { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'scanRoute')
  return res.json()
}

// ── Route actions ───────────────────────────────────────────

export async function preserveRoute(routeName) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/preserve`, { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'preserveRoute')
  return res.json()
}

export async function unpreserveRoute(routeName) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/preserve`, { method: 'DELETE' })
  if (!res.ok) throw await responseError(res, 'unpreserveRoute')
  return res.json()
}

export async function deleteRoute(routeName) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/`, { method: 'DELETE' })
  if (!res.ok) throw await responseError(res, 'deleteRoute')
  return res.json()
}

export async function saveNote(routeName, note) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/note`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ note }),
  })
  if (!res.ok) throw await responseError(res, 'saveNote')
  return res.json()
}

export async function addBookmark(routeName, timeSec, label) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/bookmark`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ time_sec: timeSec, label }),
  })
  if (!res.ok) throw await responseError(res, 'addBookmark')
  return res.json()
}

export async function updateBookmark(routeName, index, label) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/bookmark/${index}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ label }),
  })
  if (!res.ok) throw await responseError(res, 'updateBookmark')
  return res.json()
}

export async function deleteBookmark(routeName, index) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/bookmark/${index}`, { method: 'DELETE' })
  if (!res.ok) throw await responseError(res, 'deleteBookmark')
  return res.json()
}

export async function takeScreenshot(routeName, timeSec, camera = 'fcamera') {
  const res = await fetch(`/v1/route/${routeId(routeName)}/screenshot`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ time: timeSec, camera }),
  })
  if (!res.ok) throw await responseError(res, 'screenshot')
  return res  // Raw response for blob download
}

/** Build URL for HD camera MP4 (HEVC muxed to container) for a specific segment */
export function cameraUrl(routeName, cameraType, segment) {
  return `/v1/route/${routeId(routeName)}/camera/${cameraType}/${segment}`
}

/** Build MJPEG stream URL for qcamera (universal browser support) */
export function mjpegUrl(routeName, t = 0, fps = 20, q = 5) {
  return `/v1/route/${routeId(routeName)}/mjpeg?t=${t}&fps=${fps}&q=${q}`
}

/** Fetch pre-projected HUD overlay data (model + telemetry) for a time range.
 *  Throws on non-OK (e.g. 409 while driving) so callers don't cache "no frames". */
export async function fetchHudData(routeName, start = 0, end = 60) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/hud_data?start=${start}&end=${end}`)
  if (!res.ok) throw await responseError(res, 'fetchHudData')
  return res.json()
}

/** Build download URL with file type and segment selection */
export function downloadUrl(routeName, fileTypes = ['rlog'], segments = null) {
  let url = `/v1/route/${routeId(routeName)}/download?files=${fileTypes.join(',')}`
  if (segments && segments.length > 0) url += `&segments=${segments.join(',')}`
  return url
}

// ── HUD pre-render ─────────────────────────────────────────

/**
 * Start HUD video prerender.
 * @param {string} routeName
 * @param {number} start - start time in seconds
 * @param {number} end - end time in seconds
 */
export async function prerenderHud(routeName, start, end) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/hud/prerender`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ start, end }),
  })
  if (!res.ok) throw await responseError(res, 'prerenderHud')
  return res.json()
}

export async function cancelHudRender(routeName) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/hud/cancel`, { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'cancelHudRender')
  return res.json()
}

export async function hudProgress(routeName) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/hud/progress`)
  if (!res.ok) throw await responseError(res, 'hudProgress')
  return res.json()
}

/** URL of the rendered HUD video for exactly the [start, end] range (seconds) */
export function hudVideoUrl(routeName, start, end) {
  return `/v1/route/${routeId(routeName)}/hud/video?start=${start}&end=${end}`
}

/** Per-frame wall-clock capture times (epoch seconds) for a segment's fcamera */
export async function fetchFrameTimes(routeName, segment) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/frame_times/${segment}`)
  if (!res.ok) throw await responseError(res, 'fetchFrameTimes')
  return res.json()
}

// ── Connectdata URL builders ────────────────────────────────

/** Build /connectdata/... URL for media files */
function connectdataUrl(route, segment, filename) {
  if (route.url) {
    try {
      const u = new URL(route.url)
      return `${u.pathname}/${segment}/${filename}`
    } catch {
      return `${route.url}/${segment}/${filename}`
    }
  }
  const [dongle, date] = route.fullname.split('/')
  return `/connectdata/${dongle}/${date}/${segment}/${filename}`
}

/** Sprite thumbnail URL for a segment, optionally at a specific second */
export function spriteUrl(route, segment, timeSec) {
  const url = connectdataUrl(route, segment, 'sprite.jpg')
  return timeSec != null ? `${url}?t=${timeSec}` : url
}

// ── Derived data (coords, events) ───────────────────────────

async function fetchCoords(route, segment) {
  const url = connectdataUrl(route, segment, 'coords.json')
  const res = await fetch(url)
  if (!res.ok) return []
  return res.json()
}

export async function fetchEvents(route, segment) {
  const url = connectdataUrl(route, segment, 'events.json')
  const res = await fetch(url)
  if (!res.ok) return []
  return res.json()
}

/** Fetch coords for all segments in parallel */
export async function fetchAllCoords(route) {
  const count = (route.maxqlog ?? 0) + 1
  const results = await Promise.all(
    Array.from({ length: count }, (_, i) =>
      fetchCoords(route, i).catch(() => [])
    )
  )
  return results.flat()
}

/** Fetch events for all segments with progress callback */
export async function fetchAllEventsWithProgress(route, onProgress) {
  const count = (route.maxqlog ?? 0) + 1
  let done = 0
  const results = new Array(count)
  await Promise.all(
    Array.from({ length: count }, (_, i) =>
      fetchEvents(route, i).catch(() => []).then(data => {
        results[i] = data
        done++
        onProgress?.(done, count)
      })
    )
  )
  return results.flat()
}

// ── Signal browser ───────────────────────────────────────────

export async function fetchSignalAll(routeName, segments) {
  const url = `/v1/route/${routeId(routeName)}/signals/all/${segments}`
  const res = await fetch(url)
  if (!res.ok) throw await responseError(res, 'fetchSignalAll')
  return res.json()
}

// ── Dashboard telemetry ──────────────────────────────────────

export async function fetchDashboardTelemetry(routeName, segments) {
  const res = await fetch(`/v1/dashboard/telemetry/${routeId(routeName)}/${segments}`)
  if (!res.ok) throw await responseError(res, 'fetchDashboardTelemetry')
  return res.json()
}

// ── Software update management ──────────────────────────────

export async function fetchSoftware() {
  const res = await fetch('/v1/software')
  if (!res.ok) throw await responseError(res, 'fetchSoftware')
  return res.json()
}

export async function softwareCheck() {
  const res = await fetch('/v1/software/check', { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'softwareCheck')
  return res.json()
}

export async function softwareDownload() {
  const res = await fetch('/v1/software/download', { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'softwareDownload')
  return res.json()
}

export async function softwareInstall() {
  const res = await fetch('/v1/software/install', { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'softwareInstall')
  return res.json()
}

export async function softwareBranch(branch) {
  const res = await fetch('/v1/software/branch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ branch }),
  })
  if (!res.ok) throw await responseError(res, 'softwareBranch')
  return res.json()
}

export async function softwareUninstall() {
  const res = await fetch('/v1/software/uninstall', { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'softwareUninstall')
  return res.json()
}

// ── Lateral delay ───────────────────────────────────────────

export async function fetchLateralDelay() {
  const res = await fetch('/v1/lateral-delay')
  if (!res.ok) throw await responseError(res, 'fetchLateralDelay')
  return res.json()
}

// ── Device panel ────────────────────────────────────────────

export async function fetchDeviceInfo() {
  const res = await fetch('/v1/device')
  if (!res.ok) throw await responseError(res, 'fetchDeviceInfo')
  return res.json()
}

export async function deviceReboot() {
  const res = await fetch('/v1/device/reboot', { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'deviceReboot')
  return res.json()
}

export async function devicePoweroff() {
  const res = await fetch('/v1/device/poweroff', { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'devicePoweroff')
  return res.json()
}

export async function deviceSetLanguage(language) {
  const res = await fetch('/v1/device/language', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ language }),
  })
  if (!res.ok) throw await responseError(res, 'deviceSetLanguage')
  return res.json()
}

// ── Toggles panel ───────────────────────────────────────────

export async function fetchToggles() {
  const res = await fetch('/v1/toggles')
  if (!res.ok) throw await responseError(res, 'fetchToggles')
  return res.json()
}

export async function setToggle(key, value) {
  const res = await fetch('/v1/toggles', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ key, value }),
  })
  if (!res.ok) throw await responseError(res, 'setToggle')
  return res.json()
}

// ── SSH keys ──────────────────────────────────────────────

export async function fetchSshKeys() {
  const res = await fetch('/v1/ssh-keys')
  if (!res.ok) throw await responseError(res, 'fetchSshKeys')
  return res.json()
}

export async function setSshKeys(username) {
  const res = await fetch('/v1/ssh-keys', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username }),
  })
  const data = await res.json()
  if (!res.ok) throw new Error(data.error || `setSshKeys: ${res.status}`)
  return data
}

export async function removeSshKeys() {
  const res = await fetch('/v1/ssh-keys', { method: 'DELETE' })
  if (!res.ok) throw await responseError(res, 'removeSshKeys')
  return res.json()
}

// ── Device state ──────────────────────────────────────────

export async function fetchIsOnroad() {
  const res = await fetch('/v1/device/isOnroad')
  if (!res.ok) return false
  const data = await res.json()
  return data.isOnroad === true
}

// ── BMW params ─────────────────────────────────────────────

export async function fetchParams() {
  const res = await fetch('/v1/params')
  if (!res.ok) throw await responseError(res, 'fetchParams')
  return res.json()
}

export async function setParam(key, value) {
  const res = await fetch('/v1/params', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ key, value }),
  })
  if (!res.ok) throw await responseError(res, 'setParam')
  return res.json()
}

// ── Model management ──────────────────────────────────────

export async function fetchModels() {
  const res = await fetch('/v1/models')
  if (!res.ok) throw await responseError(res, 'fetchModels')
  return res.json()
}

export async function fetchModelsActive() {
  const res = await fetch('/v1/models/active')
  if (!res.ok) throw await responseError(res, 'fetchModelsActive')
  return res.json()
}

export async function swapModel(type, modelId) {
  const res = await fetch('/v1/models/swap', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ type, model_id: modelId }),
  })
  if (!res.ok) throw await responseError(res, 'swapModel')
  return res.json()
}

export async function checkModelUpdates() {
  const res = await fetch('/v1/models/check-updates', { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'checkModelUpdates')
  return res.json()
}

export async function downloadModel(type, modelId) {
  const res = await fetch('/v1/models/download', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ type, model_id: modelId }),
  })
  if (!res.ok) throw await responseError(res, 'downloadModel')
  return res.json()
}

// ── OSM tile management ────────────────────────────────────

export async function fetchTileList() {
  const res = await fetch('/v1/mapd/tiles')
  if (!res.ok) throw await responseError(res, 'fetchTileList')
  return res.json()
}

export async function startTileDownload(tiles) {
  const res = await fetch('/v1/mapd/tiles/download', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ tiles }),
  })
  if (!res.ok) throw await responseError(res, 'startTileDownload')
  return res.json()
}

export async function fetchTileProgress() {
  const res = await fetch('/v1/mapd/tiles/progress')
  if (!res.ok) throw await responseError(res, 'fetchTileProgress')
  return res.json()
}

export async function cancelTileDownload() {
  const res = await fetch('/v1/mapd/tiles/cancel', { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'cancelTileDownload')
  return res.json()
}

export async function deleteTile(lat, lon) {
  const res = await fetch(`/v1/mapd/tiles/${lat}/${lon}`, { method: 'DELETE' })
  if (!res.ok) throw await responseError(res, 'deleteTile')
  return res.json()
}

// ── Screenshots ──────────────────────────────────────────

export async function fetchScreenshots() {
  const res = await fetch('/v1/screenshots')
  if (!res.ok) throw await responseError(res, 'fetchScreenshots')
  return res.json()
}

export function screenshotUrl(filename) {
  return `/v1/screenshots/${encodeURIComponent(filename)}`
}

export async function deleteScreenshot(filename) {
  const res = await fetch(`/v1/screenshots/${encodeURIComponent(filename)}`, { method: 'DELETE' })
  if (!res.ok) throw await responseError(res, 'deleteScreenshot')
  return res.json()
}

export async function fetchScreenshotByTime(epoch) {
  const res = await fetch(`/v1/screenshots/at/${epoch.toFixed(3)}`)
  if (!res.ok) throw await responseError(res, 'fetchScreenshotByTime')
  return res  // raw Response for blob download
}

// ── Dashcam clips ────────────────────────────────────────

export const CLIP_MAX_SEC = 120
export const CLIP_BOOKMARK_PAD_SEC = 30
export const CLIP_BITRATES = [5, 8, 12]
export const CLIP_DEFAULT_BITRATE = 8

export function clipEstimateMB(durationSec, bitrateMbps) {
  return durationSec * bitrateMbps / 8
}

export async function createClip(routeName, { startSec, endSec, cameras, bitrateMbps, name }) {
  const body = { start_sec: startSec, end_sec: endSec, cameras, bitrate_mbps: bitrateMbps }
  if (name) body.name = name
  const res = await fetch(`/v1/route/${routeId(routeName)}/clips`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!res.ok) throw new Error((await res.json()).error || `createClip: ${res.status}`)
  return res.json()
}

export async function fetchRouteClips(routeName) {
  const res = await fetch(`/v1/route/${routeId(routeName)}/clips`)
  if (!res.ok) throw await responseError(res, 'fetchRouteClips')
  return res.json()
}

export async function fetchClips() {
  const res = await fetch('/v1/clips')
  if (!res.ok) throw await responseError(res, 'fetchClips')
  return res.json()
}

export function clipUrl(filename) {
  return `/v1/clips/${encodeURIComponent(filename)}`
}

export async function deleteClip(filename) {
  const res = await fetch(`/v1/clips/${encodeURIComponent(filename)}`, { method: 'DELETE' })
  if (!res.ok) throw await responseError(res, 'deleteClip')
  return res.json()
}

// ── Plugins ──────────────────────────────────────────────

export async function fetchPlugins() {
  const res = await fetch('/v1/plugins')
  if (!res.ok) throw await responseError(res, 'fetchPlugins')
  return res.json()
}

export async function togglePlugin(pluginId) {
  const res = await fetch(`/v1/plugins/${pluginId}/toggle`, { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'togglePlugin')
  return res.json()
}

export async function setPluginParam(pluginId, key, value) {
  const res = await fetch(`/v1/plugins/${pluginId}/param`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ key, value }),
  })
  if (!res.ok) throw await responseError(res, 'setPluginParam')
  return res.json()
}

export async function fetchPluginRepo() {
  const res = await fetch('/v1/plugins/repo')
  if (!res.ok) throw await responseError(res, 'fetchPluginRepo')
  return res.json()
}

export async function setPluginRepo(url) {
  const res = await fetch('/v1/plugins/repo', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ url }),
  })
  if (!res.ok) throw await responseError(res, 'setPluginRepo')
  return res.json()
}

export async function installPluginRepo() {
  const res = await fetch('/v1/plugins/repo/install', { method: 'POST' })
  if (!res.ok) {
    const data = await res.json().catch(() => ({}))
    throw new Error(data.output || `installPluginRepo: ${res.status}`)
  }
  return res.json()
}

// ── COD + plugin updates ─────────────────────────────────

export async function fetchUpdates() {
  const res = await fetch('/v1/updates/check')
  if (!res.ok) throw await responseError(res, 'fetchUpdates')
  return res.json()
}

export async function applyUpdates() {
  const res = await fetch('/v1/updates/apply', { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'applyUpdates')
  return res.json()
}

// ── Mapd binary update ──────────────────────────────────

export async function mapdCheckUpdate() {
  const res = await fetch('/v1/mapd/check-update', { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'mapdCheckUpdate')
  return res.json()
}

export async function mapdUpdate() {
  const res = await fetch('/v1/mapd/update', { method: 'POST' })
  if (!res.ok) throw await responseError(res, 'mapdUpdate')
  return res.json()
}
