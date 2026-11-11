import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { TILE_SOURCES, getTileSource, setTileSource, getTileConfig, tileLayerOptions } from '../tileSource.js'

// Vitest runs in the node environment: provide an in-memory localStorage.
function stubStorage(initial = {}) {
  const store = { ...initial }
  vi.stubGlobal('localStorage', {
    getItem: k => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v) },
  })
  return store
}

describe('tile sources', () => {
  beforeEach(() => { stubStorage() })
  afterEach(() => { vi.unstubAllGlobals() })

  it('defaults to osm', () => {
    expect(getTileSource()).toBe('osm')
    expect(getTileConfig()).toBe(TILE_SOURCES.osm)
  })

  it('falls back to OSM for a retired or unknown stored key', () => {
    setTileSource('cartodb')
    expect(getTileSource()).toBe('osm')   // so the Tiles panel highlights the source in use
    expect(getTileConfig()).toBe(TILE_SOURCES.osm)
    setTileSource('nonsense')
    expect(getTileConfig()).toBe(TILE_SOURCES.osm)
  })

  it('returns AMap when amap is stored', () => {
    setTileSource('amap')
    expect(getTileConfig()).toBe(TILE_SOURCES.amap)
    expect(getTileConfig().gcj02).toBe(true)
  })

  it('round-trips the stored preference', () => {
    setTileSource('amap')
    expect(getTileSource()).toBe('amap')
    setTileSource('osm')
    expect(getTileSource()).toBe('osm')
  })

  it('has no cartocdn url', () => {
    for (const src of Object.values(TILE_SOURCES)) expect(src.url).not.toContain('cartocdn')
    expect(TILE_SOURCES.cartodb).toBeUndefined()
  })

  it('osm has attribution, no subdomains, and a plain url', () => {
    const osm = TILE_SOURCES.osm
    expect(osm.attribution).toContain('OpenStreetMap')
    expect('subdomains' in osm).toBe(false)
    expect(osm.url).toBe('https://tile.openstreetmap.org/{z}/{x}/{y}.png')
    expect(osm.gcj02).toBe(false)
  })

  it('tileLayerOptions omits subdomains when undefined', () => {
    const o = tileLayerOptions(TILE_SOURCES.osm)
    expect('subdomains' in o).toBe(false)
    expect(o.attribution).toBeTruthy()
    const a = tileLayerOptions(TILE_SOURCES.amap)
    expect(a.subdomains).toBe('1234')
    expect('attribution' in a).toBe(false)
    expect(a.className).toBe('map-tiles-dark')
  })
})
