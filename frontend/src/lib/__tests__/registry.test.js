import { describe, it, expect, beforeEach, vi } from 'vitest'
import { WIDGET_REGISTRY, STORAGE_KEY, DEFAULT_LAYOUT, loadLayout } from '../components/dashboard/registry.js'

// speedlimitd reads MapdCurveTargetLatAccel as m/s²; 0 means its own default.
const SPEEDLIMITD_DEFAULT = 1.8

describe('Curve Comfort tile', () => {
  const tile = WIDGET_REGISTRY.find(w => w.id === 'curve_comfort')

  it('labels every option with the m/s² that speedlimitd applies for its value', () => {
    expect(tile.labels.length).toBe(tile.values.length)
    tile.values.forEach((v, i) => {
      expect(Number(tile.labels[i])).toBe(Number(v) === 0 ? SPEEDLIMITD_DEFAULT : Number(v))
    })
  })

  it('offers 1.5, 1.8 and 2.0 only', () => {
    expect(tile.labels).toEqual(['1.5', '1.8', '2.0'])
    expect(tile.values).toEqual(['1.5', '0', '2.0'])      // the values handlers/params.py accepts
  })
})

describe('Speed Offset tile', () => {
  let stored
  beforeEach(() => {
    vi.stubGlobal('localStorage', { getItem: k => (k === STORAGE_KEY ? stored : null) })
  })

  it('is gone', () => {
    expect(WIDGET_REGISTRY.some(w => w.id === 'speed_offset')).toBe(false)
  })

  it('is dropped from a saved layout, keeping the rest in order', () => {
    stored = JSON.stringify(['speed', 'speed_offset', 'curve_comfort'])
    expect(loadLayout()).toEqual(['speed', 'curve_comfort'])
  })

  it('a layout of only removed tiles falls back to the default', () => {
    stored = JSON.stringify(['speed_offset'])
    expect(loadLayout()).toEqual(DEFAULT_LAYOUT)
  })
})
