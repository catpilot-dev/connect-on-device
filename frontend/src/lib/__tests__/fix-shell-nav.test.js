import { describe, it, expect } from 'vitest'
import { parseRoutePath, routeHistoryAction } from '../nav.js'

describe('parseRoutePath', () => {
  it('reads the local id from a route URL', () => {
    expect(parseRoutePath('/abc123/00000123--ecd17bc154')).toBe('00000123--ecd17bc154')
    expect(parseRoutePath('/abc123/00000123--ecd17bc154/30/90')).toBe('00000123--ecd17bc154')
  })

  it('returns null for the list and single-part paths', () => {
    expect(parseRoutePath('/')).toBe(null)
    expect(parseRoutePath('/routes')).toBe(null)
    expect(parseRoutePath('/abc123')).toBe(null)
  })

  it('ignores every known page prefix', () => {
    for (const p of ['tiles', 'settings', 'plugins', 'screenshots', 'clips', 'routes', 'dashboard', 'signals']) {
      expect(parseRoutePath(`/${p}/x`)).toBe(null)
    }
  })
})

describe('routeHistoryAction', () => {
  it('pushes a route entry when a route is opened from the list', () => {
    expect(routeHistoryAction('r1', { page: 'routes', pathname: '/routes', dongleId: 'd', listBelow: false }))
      .toEqual({ action: 'push', path: '/d/r1' })
    expect(routeHistoryAction('r1', { page: 'routes', pathname: '/', dongleId: 'd', listBelow: false }))
      .toEqual({ action: 'push', path: '/d/r1' })
  })

  it('does nothing when the URL already names the route (deep link, clip row)', () => {
    expect(routeHistoryAction('r1', { page: 'routes', pathname: '/d/r1/10/20', dongleId: 'd', listBelow: false }))
      .toEqual({ action: null })
  })

  it('goes back to the list entry it pushed from', () => {
    expect(routeHistoryAction(null, { page: 'routes', pathname: '/d/r1/10/20', dongleId: 'd', listBelow: true }))
      .toEqual({ action: 'back' })
  })

  it('pushes /routes when leaving a route with no list entry below (deep link)', () => {
    expect(routeHistoryAction(null, { page: 'routes', pathname: '/d/r1', dongleId: 'd', listBelow: false }))
      .toEqual({ action: 'push', path: '/routes' })
  })

  it('does nothing when the URL is already a list URL (popstate)', () => {
    expect(routeHistoryAction(null, { page: 'routes', pathname: '/routes', dongleId: 'd', listBelow: true }))
      .toEqual({ action: null })
  })

  it('leaves history to the page switcher when leaving to another page', () => {
    expect(routeHistoryAction(null, { page: 'tiles', pathname: '/d/r1', dongleId: 'd', listBelow: true }))
      .toEqual({ action: null })
  })
})
