import { describe, it, expect } from 'vitest'
import { spriteUrl, downloadUrl } from '../api.js'

// ── spriteUrl (and the internal connectdataUrl builder) ─────

describe('spriteUrl', () => {
  it('builds sprite URL', () => {
    const route = { fullname: 'abc/date' }
    expect(spriteUrl(route, 3)).toBe('/connectdata/abc/date/3/sprite.jpg')
  })

  it('with route.url field uses URL pathname', () => {
    const route = { url: 'http://localhost:8082/connectdata/abc/2025-01-01--12-00-00', fullname: 'abc/2025-01-01--12-00-00' }
    expect(spriteUrl(route, 0)).toBe('/connectdata/abc/2025-01-01--12-00-00/0/sprite.jpg')
  })

  it('appends the time when given', () => {
    expect(spriteUrl({ fullname: 'dongle/date' }, 5, 12)).toBe('/connectdata/dongle/date/5/sprite.jpg?t=12')
  })
})

// ── downloadUrl ─────────────────────────────────────────────

describe('downloadUrl', () => {
  it('default (rlog only, no segments)', () => {
    const result = downloadUrl('00000123--abc')
    expect(result).toBe('/v1/route/00000123--abc/download?files=rlog')
  })

  it('multiple file types with segments', () => {
    const result = downloadUrl('00000123--abc', ['rlog', 'qcamera'], [0, 1, 2])
    expect(result).toBe('/v1/route/00000123--abc/download?files=rlog,qcamera&segments=0,1,2')
  })

  it('no segments omits segment param', () => {
    const result = downloadUrl('00000123--abc', ['fcamera'], null)
    expect(result).toBe('/v1/route/00000123--abc/download?files=fcamera')
  })
})

import { clipUrl, clipEstimateMB, CLIP_MAX_SEC, CLIP_BOOKMARK_PAD_SEC, CLIP_BITRATES, CLIP_DEFAULT_BITRATE } from '../api.js'

describe('clips', () => {
  it('clipUrl encodes the filename', () => {
    expect(clipUrl('a b.mp4')).toBe('/v1/clips/a%20b.mp4')
  })
  it('estimate is duration × bitrate / 8 in MB', () => {
    expect(clipEstimateMB(120, 8)).toBe(120)
    expect(clipEstimateMB(60, 12)).toBe(90)
  })
  it('constants match the spec', () => {
    expect(CLIP_MAX_SEC).toBe(120)
    expect(CLIP_BOOKMARK_PAD_SEC).toBe(30)
    expect(CLIP_BITRATES).toEqual([5, 8, 12])
    expect(CLIP_DEFAULT_BITRATE).toBe(8)
  })
})
