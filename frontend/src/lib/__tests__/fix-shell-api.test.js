import { describe, it, expect, vi, afterEach } from 'vitest'
import {
  responseError, fetchHudData, hudVideoUrl, prerenderHud,
  setToggle, deleteTile, mapdUpdate, applyUpdates, setSshKeys, createClip, installPluginRepo,
} from '../api.js'

function jsonResponse(status, body) {
  return new Response(body === undefined ? '' : JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function mockFetch(...responses) {
  const fn = vi.fn()
  for (const r of responses) fn.mockResolvedValueOnce(r)
  vi.stubGlobal('fetch', fn)
  return fn
}

afterEach(() => vi.unstubAllGlobals())

describe('responseError', () => {
  it('uses the JSON error string when the body carries one', async () => {
    const err = await responseError(jsonResponse(409, { error: 'Vehicle is driving — this action is unavailable onroad', isOnroad: true }), 'setToggle')
    expect(err).toBeInstanceOf(Error)
    expect(err.message).toBe('Vehicle is driving — this action is unavailable onroad')
    expect(err.status).toBe(409)
  })

  it('falls back to "name: status" without a JSON error', async () => {
    const err = await responseError(new Response('Internal Server Error', { status: 500 }), 'fetchRoutes')
    expect(err.message).toBe('fetchRoutes: 500')
    expect(err.status).toBe(500)
  })

  it('falls back when the JSON has no string error', async () => {
    const err = await responseError(jsonResponse(400, { error: { nested: true } }), 'x')
    expect(err.message).toBe('x: 400')
  })

  it('keeps the parsed body on the error', async () => {
    const err = await responseError(jsonResponse(500, { error: 'boom', cod_updated: false, plugins_updated: [] }), 'applyUpdates')
    expect(err.body).toEqual({ error: 'boom', cod_updated: false, plugins_updated: [] })
  })
})

describe('functions throw with the backend error text', () => {
  it('setToggle 409 onroad', async () => {
    mockFetch(jsonResponse(409, { error: 'Vehicle is driving — this action is unavailable onroad', isOnroad: true }))
    await expect(setToggle('AdbEnabled', true)).rejects.toMatchObject({
      message: 'Vehicle is driving — this action is unavailable onroad', status: 409,
    })
  })

  it('deleteTile 404 keeps status', async () => {
    mockFetch(jsonResponse(404, { error: 'Tile not found' }))
    await expect(deleteTile(38, 116)).rejects.toMatchObject({ message: 'Tile not found', status: 404 })
  })

  it('mapdUpdate error text', async () => {
    mockFetch(jsonResponse(500, { error: 'download failed' }))
    await expect(mapdUpdate()).rejects.toThrow('download failed')
  })

  it('applyUpdates non-2xx', async () => {
    mockFetch(jsonResponse(500, { error: 'git pull failed', cod_updated: false, plugins_updated: [] }))
    await expect(applyUpdates()).rejects.toMatchObject({ message: 'git pull failed', status: 500 })
  })

  it('setSshKeys, createClip, installPluginRepo keep their behaviour', async () => {
    mockFetch(jsonResponse(400, { error: 'no such user' }))
    await expect(setSshKeys('x')).rejects.toThrow('no such user')
    mockFetch(jsonResponse(400, { error: 'too long' }))
    await expect(createClip('r', { startSec: 0, endSec: 1, cameras: ['f'], bitrateMbps: 8 })).rejects.toThrow('too long')
    mockFetch(jsonResponse(500, { output: 'git clone failed' }))
    await expect(installPluginRepo()).rejects.toThrow('git clone failed')
  })
})

describe('HUD api', () => {
  it('fetchHudData throws on non-OK (409 while driving)', async () => {
    mockFetch(jsonResponse(409, { error: 'Vehicle is driving — this action is unavailable onroad', isOnroad: true }))
    await expect(fetchHudData('00000123--abc', 0, 60)).rejects.toMatchObject({ status: 409 })
  })

  it('fetchHudData returns frames on OK', async () => {
    const f = mockFetch(jsonResponse(200, [{ t: 0 }]))
    expect(await fetchHudData('00000123--abc', 10, 20)).toEqual([{ t: 0 }])
    expect(f.mock.calls[0][0]).toBe('/v1/route/00000123--abc/hud_data?start=10&end=20')
  })

  it('hudVideoUrl carries the range', () => {
    expect(hudVideoUrl('00000123--abc', 30, 90)).toBe('/v1/route/00000123--abc/hud/video?start=30&end=90')
  })

  it('prerenderHud sends only start and end', async () => {
    const f = mockFetch(jsonResponse(200, { status: 'started' }))
    await prerenderHud('00000123--abc', 5, 65, { scale: 2, fps: 20 })
    const [url, opts] = f.mock.calls[0]
    expect(url).toBe('/v1/route/00000123--abc/hud/prerender')
    expect(JSON.parse(opts.body)).toEqual({ start: 5, end: 65 })
  })
})
