// Pure helpers for route playback (RouteDetailPage / VideoPlayer / HudOverlay).

const FPS = 20
const SEG_SEC = 60

/** Oldest HUD frame (seconds before t) still drawn; beyond that the stretch is unloaded. */
export const HUD_FRAME_MAX_AGE_SEC = 1

/** Last HUD frame at or before t, or null when there is none within maxAge. */
export function findHudFrame(frames, t, maxAge = HUD_FRAME_MAX_AGE_SEC) {
  if (!frames?.length) return null
  let lo = 0, hi = frames.length - 1
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1
    if (frames[mid].t <= t) lo = mid
    else hi = mid - 1
  }
  const f = frames[lo]
  return f.t <= t && t - f.t <= maxAge ? f : null
}

/** The segment containing t plus one segment either side, clamped to [0, totalEnd]. */
export function hudWindow(t, totalEnd) {
  const seg = Math.floor(t / SEG_SEC)
  return {
    start: Math.max(0, (seg - 1) * SEG_SEC),
    end: Math.min((seg + 2) * SEG_SEC, totalEnd),
  }
}

/** Segment numbers touched by the time range [start, end). */
export function segmentsInRange(start, end) {
  const segs = []
  for (let s = Math.floor(start / SEG_SEC); s * SEG_SEC < end; s++) segs.push(s)
  return segs
}

/**
 * Frame number within the current second (0-19). Floors, so playback shows the
 * frame on screen, but with a small tolerance so accumulated 1/20 s steps
 * (0.39999… after 8 steps) land on the frame they were stepped to.
 */
export function frameInSecond(t) {
  return Math.floor(t * FPS + 1e-3) % FPS
}

/** Consecutive failed progress polls tolerated before the render is given up. */
export const HUD_POLL_MAX_FAILURES = 3

/**
 * Decide what one HUD progress poll means.
 * @param {object|null} p - the /hud/progress response, or null when the poll failed
 * @param {number} failures - consecutive failed polls before this one
 * @returns {{outcome: 'continue'|'complete'|'error', failures: number, error?: string}}
 */
export function nextHudPoll(p, failures) {
  if (!p) {
    const n = failures + 1
    return n >= HUD_POLL_MAX_FAILURES
      ? { outcome: 'error', failures: n, error: 'Lost contact with the render' }
      : { outcome: 'continue', failures: n }
  }
  if (p.status === 'complete') return { outcome: 'complete', failures: 0 }
  if (p.status === 'error') return { outcome: 'error', failures: 0, error: p.error || 'Render failed' }
  if (p.status === 'idle') return { outcome: 'error', failures: 0, error: 'The render is no longer running' }
  return { outcome: 'continue', failures: 0 }
}

/**
 * Classify an HD <video> error. Browsers report an HTTP failure on a media src
 * as MEDIA_ERR_SRC_NOT_SUPPORTED too, so the code alone cannot tell a missing
 * segment from a missing codec; httpStatus is the status of a probe of the
 * same URL (null when the probe itself failed).
 * @returns {'unsupported'|'segment'|'refused'|'ignore'}
 */
export function classifyHdError(code, httpStatus) {
  if (code === 1) return 'ignore'            // MEDIA_ERR_ABORTED
  if (code === 3) return 'unsupported'       // MEDIA_ERR_DECODE
  if (httpStatus === 409) return 'refused'   // onroad guard
  if (code === 4 && httpStatus >= 200 && httpStatus < 300) return 'unsupported'
  return 'segment'
}

/** True when an hls.js error is an HTTP 409 (onroad refusal), which retrying cannot fix. */
export function hlsRefused(data) {
  return data?.response?.code === 409
}
