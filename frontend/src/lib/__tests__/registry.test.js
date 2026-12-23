import { describe, it, expect } from 'vitest'
import { WIDGET_REGISTRY } from '../components/dashboard/registry.js'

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

  it('shows the default first, because the tile falls back to the first option', () => {
    expect(tile.values[0]).toBe('0')
  })
})
