import { describe, it, expect, beforeAll, afterAll, vi } from 'vitest'
import { EPOCH, todayStr, daysAgo, monthsAgo, dateToEpoch, gpsBounds } from '../route-dates.js'

// Node re-reads TZ when it changes, so local-date code runs as on a UTC+8 phone.
let savedTz
beforeAll(() => {
  savedTz = process.env.TZ
  process.env.TZ = 'Asia/Shanghai'
  vi.useFakeTimers()
  // 07:30 local on 2026-11-10 is still 2026-11-09 in UTC
  vi.setSystemTime(new Date('2026-11-10T07:30:00+08:00'))
})
afterAll(() => {
  vi.useRealTimers()
  if (savedTz === undefined) delete process.env.TZ
  else process.env.TZ = savedTz
})

describe('local date strings (UTC+8 early morning)', () => {
  it('today is the local date, not the UTC date', () => {
    expect(todayStr()).toBe('2026-11-10')
  })

  it('daysAgo / monthsAgo count from the local date', () => {
    expect(daysAgo(30)).toBe('2026-10-11')
    expect(monthsAgo(6)).toBe('2026-05-10')
  })

  it("this morning's drive falls inside the default window", () => {
    const before = dateToEpoch(todayStr(), true)
    const driveAt = new Date('2026-11-10T07:00:00+08:00').getTime() / 1000
    expect(driveAt).toBeLessThanOrEqual(before)
    expect(before).toBe(new Date('2026-11-10T23:59:59+08:00').getTime() / 1000)
  })
})

describe('gpsBounds', () => {
  it('sends no bounds for the unbounded default (EPOCH..today, to not picked)', () => {
    expect(gpsBounds(EPOCH, todayStr(), { toPicked: false })).toEqual({})
  })

  it('sends the from bound for a narrower default window', () => {
    expect(gpsBounds('2026-10-11', todayStr(), { toPicked: false }))
      .toEqual({ afterGps: new Date('2026-10-11T00:00:00+08:00').getTime() / 1000 })
  })

  it('omits the to bound while the user has not picked it, even if the day rolled over', () => {
    expect(gpsBounds(EPOCH, '2026-11-09', { toPicked: false })).toEqual({})
  })

  it('sends a user-picked to date, including today', () => {
    expect(gpsBounds(EPOCH, '2026-11-10', { toPicked: true }))
      .toEqual({ beforeGps: new Date('2026-11-10T23:59:59+08:00').getTime() / 1000 })
    expect(gpsBounds('2026-01-01', '2026-03-31', { toPicked: true })).toEqual({
      afterGps: new Date('2026-01-01T00:00:00+08:00').getTime() / 1000,
      beforeGps: new Date('2026-03-31T23:59:59+08:00').getTime() / 1000,
    })
  })

  it('sends nothing for cleared inputs', () => {
    expect(gpsBounds('', '', { toPicked: true })).toEqual({})
  })
})
