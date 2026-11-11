import { describe, it, expect } from 'vitest'
import { wgs84ToGcj02 } from '../gcj02.js'

function metres([lat1, lng1], [lat2, lng2]) {
  const x = (lng2 - lng1) * Math.PI / 180 * Math.cos((lat1 + lat2) / 2 * Math.PI / 180)
  const y = (lat2 - lat1) * Math.PI / 180
  return Math.sqrt(x * x + y * y) * 6371000
}

describe('wgs84ToGcj02', () => {
  it('shifts points inside China by the GCJ-02 offset', () => {
    const p = [31.23, 121.47]  // Shanghai
    const d = metres(p, wgs84ToGcj02(...p))
    expect(d).toBeGreaterThan(100)
    expect(d).toBeLessThan(1000)
  })

  it('leaves points outside China unchanged', () => {
    for (const p of [[48.137, 11.575], [37.77, -122.42], [-33.87, 151.21], [51.5, -0.12]]) {
      expect(wgs84ToGcj02(...p)).toEqual(p)
    }
  })
})
