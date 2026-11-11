import { describe, it, expect } from 'vitest'
import {
  findHudFrame,
  hudWindow,
  segmentsInRange,
  frameInSecond,
  nextHudPoll,
  HUD_POLL_MAX_FAILURES,
  classifyHdError,
  hlsRefused,
} from '../playback-logic.js'

// ── findHudFrame ────────────────────────────────────────────

describe('findHudFrame', () => {
  const frames = [0, 0.05, 0.1, 0.15, 0.2].map(t => ({ t }))

  it('returns the last frame at or before t', () => {
    expect(findHudFrame(frames, 0.12).t).toBe(0.1)
    expect(findHudFrame(frames, 0.15).t).toBe(0.15)
  })

  it('returns null with no frames', () => {
    expect(findHudFrame([], 1)).toBeNull()
  })

  it('returns null before the first frame', () => {
    expect(findHudFrame([{ t: 5 }], 4)).toBeNull()
  })

  it('returns null over an unloaded stretch (nearest frame is minutes old)', () => {
    // segment 0 loaded, playhead in segment 3
    expect(findHudFrame(frames, 200)).toBeNull()
  })

  it('accepts a frame up to about a second old', () => {
    expect(findHudFrame(frames, 1.0).t).toBe(0.2)
    expect(findHudFrame(frames, 1.3)).toBeNull()
  })
})

// ── HUD windows / segments ─────────────────────────────────

describe('hudWindow', () => {
  it('loads the segment containing t plus one either side', () => {
    expect(hudWindow(130, 600)).toEqual({ start: 60, end: 240 })
  })
  it('clamps at the route start and end', () => {
    expect(hudWindow(10, 600)).toEqual({ start: 0, end: 120 })
    expect(hudWindow(590, 600)).toEqual({ start: 480, end: 600 })
  })
})

describe('segmentsInRange', () => {
  it('lists every segment the [start, end) range touches', () => {
    expect(segmentsInRange(60, 240)).toEqual([1, 2, 3])
    expect(segmentsInRange(480, 590)).toEqual([8, 9])
  })
})

// ── frameInSecond ──────────────────────────────────────────

describe('frameInSecond', () => {
  function stepped(n) {
    let t = 0
    for (let i = 0; i < n; i++) t += 1 / 20
    return t
  }

  it('counts accumulated single-frame steps exactly', () => {
    expect(frameInSecond(stepped(8))).toBe(8)
    expect(frameInSecond(stepped(10))).toBe(10)
    expect(frameInSecond(stepped(11))).toBe(11)
    expect(frameInSecond(stepped(19))).toBe(19)
    expect(frameInSecond(stepped(20))).toBe(0)
    expect(frameInSecond(61 + stepped(7))).toBe(7)
  })

  it('shows the frame on screen during playback (not the next one)', () => {
    expect(frameInSecond(0.98)).toBe(19)
    expect(frameInSecond(12.024)).toBe(0)
  })
})

// ── nextHudPoll ─────────────────────────────────────────────

describe('nextHudPoll', () => {
  it('keeps polling while rendering and resets the failure count', () => {
    expect(nextHudPoll({ status: 'rendering' }, 2)).toEqual({ outcome: 'continue', failures: 0 })
  })

  it('ends on complete', () => {
    expect(nextHudPoll({ status: 'complete' }, 0).outcome).toBe('complete')
  })

  it('ends on error with the server message', () => {
    expect(nextHudPoll({ status: 'error', error: 'boom' }, 0)).toMatchObject({ outcome: 'error', error: 'boom' })
    expect(nextHudPoll({ status: 'error' }, 0).error).toBeTruthy()
  })

  it('treats idle (server has no render) as an error', () => {
    const r = nextHudPoll({ status: 'idle' }, 0)
    expect(r.outcome).toBe('error')
    expect(r.error).toBeTruthy()
  })

  it('tolerates a few failed polls, then gives up', () => {
    let failures = 0
    for (let i = 1; i < HUD_POLL_MAX_FAILURES; i++) {
      const r = nextHudPoll(null, failures)
      expect(r.outcome).toBe('continue')
      failures = r.failures
    }
    const last = nextHudPoll(null, failures)
    expect(last.outcome).toBe('error')
    expect(last.error).toBeTruthy()
  })
})

// ── classifyHdError ─────────────────────────────────────────

describe('classifyHdError', () => {
  it('decode failures mean HEVC is unsupported', () => {
    expect(classifyHdError(3, 200)).toBe('unsupported')
    expect(classifyHdError(3, null)).toBe('unsupported')
  })

  it('src-not-supported with a good response means HEVC is unsupported', () => {
    expect(classifyHdError(4, 200)).toBe('unsupported')
    expect(classifyHdError(4, 206)).toBe('unsupported')
  })

  it('an HTTP failure for one segment is a segment problem, not codec support', () => {
    expect(classifyHdError(4, 404)).toBe('segment')
    expect(classifyHdError(4, 500)).toBe('segment')
    expect(classifyHdError(2, null)).toBe('segment')
    expect(classifyHdError(4, null)).toBe('segment')
  })

  it('an onroad refusal stops instead of walking the segments', () => {
    expect(classifyHdError(4, 409)).toBe('refused')
    expect(classifyHdError(2, 409)).toBe('refused')
  })

  it('ignores aborts', () => {
    expect(classifyHdError(1, null)).toBe('ignore')
  })
})

// ── hlsRefused ──────────────────────────────────────────────

describe('hlsRefused', () => {
  it('recognises an HTTP 409 in hls.js error data', () => {
    expect(hlsRefused({ response: { code: 409, text: 'Conflict' } })).toBe(true)
  })
  it('anything else is retryable', () => {
    expect(hlsRefused({ response: { code: 0 } })).toBe(false)
    expect(hlsRefused({})).toBe(false)
    expect(hlsRefused(undefined)).toBe(false)
  })
})
