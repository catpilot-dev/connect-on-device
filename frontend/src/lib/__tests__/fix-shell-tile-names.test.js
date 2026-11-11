import { describe, it, expect } from 'vitest'
import { tileName, tileLabel } from '../tile-names.js'

// Same snapping as tile_manager._snap_to_grid: cell [k, k+2) has key floor(v/2)*2
const cell = (v) => Math.floor(v / 2) * 2

// City centres (WGS-84)
const CITIES = {
  Beijing: [39.90, 116.40],
  Tianjin: [39.13, 117.20],
  Shanghai: [31.23, 121.47],
  Hangzhou: [30.27, 120.15],
  Guangzhou: [23.13, 113.26],
  Shenzhen: [22.54, 114.06],
  Harbin: [45.80, 126.53],
  Chongqing: [29.56, 106.55],
  Chengdu: [30.66, 104.06],
  Hefei: [31.82, 117.23],
  Haikou: [20.02, 110.35],
  Sanya: [18.25, 109.51],
  Wuhan: [30.59, 114.31],
  "Xi'an": [34.34, 108.94],
  Kunming: [25.04, 102.71],
  Urumqi: [43.83, 87.62],
}

describe('tileName', () => {
  for (const [city, [lat, lon]] of Object.entries(CITIES)) {
    it(`${city} is named on the cell that contains it`, () => {
      expect(tileName(cell(lat), cell(lon)) ?? '').toContain(city)
    })
  }

  it('returns null for an unnamed cell', () => {
    expect(tileName(52, 72)).toBe(null)
  })
})

describe('tileLabel', () => {
  it('appends the cell key to the name', () => {
    expect(tileLabel(38, 116)).toBe('Beijing / Tianjin (38, 116)')
    expect(tileLabel(52, 72)).toBe('52, 72')
  })
})
