// URL ↔ route selection decisions for App.svelte (pure, so they can be tested).

/** First path parts that name an app page rather than a dongle id */
const PAGE_PREFIXES = new Set(['tiles', 'settings', 'plugins', 'screenshots', 'clips', 'routes', 'dashboard', 'signals'])

/** URL: /{dongleId}/{localId}/{start?}/{end?} → localId, else null */
export function parseRoutePath(pathname) {
  const parts = pathname.split('/').filter(Boolean)
  if (parts.length < 2 || PAGE_PREFIXES.has(parts[0])) return null
  return parts[1]
}

/**
 * What to do with browser history when the selected route changes.
 * `listBelow`: the current entry was pushed by opening a route from the list,
 * so the entry below it is that list.
 * Returns { action: 'push', path } | { action: 'back' } | { action: null }.
 * After a push the detail page finalises the URL with replaceState.
 */
export function routeHistoryAction(route, { page, pathname, dongleId, listBelow }) {
  const urlRoute = parseRoutePath(pathname)
  if (route) {
    if (urlRoute === route) return { action: null }
    return { action: 'push', path: `/${dongleId}/${route}` }
  }
  if (page !== 'routes' || urlRoute == null) return { action: null }
  if (listBelow) return { action: 'back' }
  return { action: 'push', path: '/routes' }
}
