<script>
  import { onMount } from 'svelte'
  import { get } from 'svelte/store'
  import { dongleId, selectedRoute, isMetric } from './lib/stores.js'
  import { fetchDevices, fetchIsOnroad, fetchToggles, fetchUpdates, applyUpdates } from './lib/api.js'
  import { parseRoutePath, routeHistoryAction } from './lib/nav.js'
  import DeviceHeader from './lib/components/DeviceHeader.svelte'
  import UpdateBanner from './lib/components/UpdateBanner.svelte'
  import RouteListPage from './lib/pages/RouteListPage.svelte'
  import RouteDetailPage from './lib/pages/RouteDetailPage.svelte'
  import TileManager from './lib/pages/TileManager.svelte'
  import SettingsPage from './lib/pages/SettingsPage.svelte'
  import DashboardPage from './lib/pages/DashboardPage.svelte'
  import SignalBrowserPage from './lib/pages/SignalBrowserPage.svelte'
  import PluginsPage from './lib/pages/PluginsPage.svelte'
  import ScreenshotsPage from './lib/pages/ScreenshotsPage.svelte'
  import ClipsPage from './lib/pages/ClipsPage.svelte'

  let error = $state(null)
  let isOnroad = $state(false)
  let updates = $state(null)
  let updatesDismissed = $state(false)
  function parsePage() {
    const parts = location.pathname.split('/').filter(Boolean)
    if (parts[0] === 'tiles') return 'tiles'
    if (parts[0] === 'settings') return 'settings'
    if (parts[0] === 'plugins') return 'plugins'
    if (parts[0] === 'screenshots') return 'screenshots'
    if (parts[0] === 'clips') return 'clips'
    if (parts[0] === 'routes') return 'routes'
    // if (parts[0] === 'dashboard') return 'dashboard'  // disabled for now
    if (parts[0] === 'signals') return 'signals'
    // Route detail (/{dongleId}/{localId}) and anything unrecognised — including
    // the old /home — all land on the route list.
    return 'routes'
  }

  let page = $state(parsePage())

  // ── Screen wake lock ─────────────────────────────────────────────────────
  // Keeps the phone screen on while COD is open.
  // Re-acquires automatically after tab visibility is restored (e.g. unlock).
  function startWakeLock() {
    if (!navigator.wakeLock) return
    let lock = null
    async function acquire() {
      try { lock = await navigator.wakeLock.request('screen') } catch {}
    }
    acquire()
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') acquire()
    })
    return () => lock?.release()
  }

  function startOnroadWatcher() {
    const timer = setInterval(async () => {
      try { isOnroad = await fetchIsOnroad() } catch {}
    }, 30000)
    return () => clearInterval(timer)
  }

  onMount(() => {
    // Startup data in parallel; each applies as soon as it resolves. The update
    // check can take tens of seconds offline, so nothing waits for it.
    fetchIsOnroad().then(v => { isOnroad = v }).catch(() => {})
    fetchDevices().then(devices => {
      if (devices?.length > 0) dongleId.set(devices[0].dongle_id)
    }).catch(e => { error = e?.message ?? 'Connection error' })
    fetchToggles().then(t => {
      if (typeof t?.IsMetric === 'boolean') isMetric.set(t.IsMetric)
    }).catch(() => {})
    fetchUpdates().then(u => { updates = u }).catch(() => {})

    page = parsePage()
    const initialRoute = parseRoutePath(location.pathname)
    if (initialRoute) selectedRoute.set(initialRoute)

    // Sync selectedRoute → history. Opening a route from the list pushes an
    // entry (RouteDetailPage then finalises the URL with replaceState), so
    // Back returns to the list; the in-app back pops that entry again.
    let lastRoute = initialRoute
    let listBelow = false
    const unsub = selectedRoute.subscribe(route => {
      if (route === lastRoute) return
      lastRoute = route
      if (route && page === 'clips') page = 'routes'  // opened from a clip row
      const { action, path } = routeHistoryAction(route, {
        page, pathname: location.pathname, dongleId: get(dongleId), listBelow,
      })
      if (action === 'push') history.pushState(null, '', path)
      else if (action === 'back') history.back()
      listBelow = !!route && action === 'push'
    })

    window.addEventListener('popstate', () => {
      const p = parsePage()
      // if (isOnroad && (p === 'routes')) {
      //   page = 'dashboard'
      //   history.replaceState(null, '', '/dashboard')
      //   return
      // }
      page = p
      const route = parseRoutePath(location.pathname)
      lastRoute = route
      listBelow = false
      selectedRoute.set(route)
    })

    const stopWakeLock = startWakeLock()
    const stopOnroadWatcher = startOnroadWatcher()
    return () => { unsub(); if (stopWakeLock) stopWakeLock(); stopOnroadWatcher() }
  })

  function showRoutes() {
    const fromRoute = get(selectedRoute) != null
    page = 'routes'
    selectedRoute.set(null)  // leaving a route: the subscriber updates history
    if (!fromRoute && location.pathname !== '/routes') history.pushState(null, '', '/routes')
  }

  function showTiles() {
    page = 'tiles'
    selectedRoute.set(null)
    history.pushState(null, '', '/tiles')
  }

  function showSettings() {
    page = 'settings'
    selectedRoute.set(null)
    history.pushState(null, '', '/settings')
  }

  function showDashboard() {
    page = 'dashboard'
    selectedRoute.set(null)
    history.pushState(null, '', '/dashboard')
  }

  function showPlugins() {
    page = 'plugins'
    selectedRoute.set(null)
    history.pushState(null, '', '/plugins')
  }

  function showScreenshots() {
    page = 'screenshots'
    selectedRoute.set(null)
    history.pushState(null, '', '/screenshots')
  }

  function showClips() {
    page = 'clips'
    selectedRoute.set(null)
    history.pushState(null, '', '/clips')
  }

  async function handleUpdate() {
    let data
    try {
      data = await applyUpdates()
    } catch (e) {
      // A partial failure can still have updated COD, which restarts the server
      if (e.body?.cod_updated) setTimeout(() => location.reload(), 4000)
      throw e
    }
    if (data.cod_updated) {
      // Server will restart — reload page after delay
      setTimeout(() => location.reload(), 4000)
    }
    return data
  }
</script>

{#if page === 'signals'}
  <SignalBrowserPage />
<!-- Dashboard disabled for now
{:else if isOnroad && page === 'dashboard'}
  <DashboardPage {isOnroad} />
-->
{:else}
  <div class="min-h-dvh flex flex-col">
    <DeviceHeader>
      {#snippet nav()}
        <div class="flex items-center gap-1">
          <button
            class="px-3 py-1.5 text-sm rounded transition-colors {page === 'routes' && !$selectedRoute ? 'bg-surface-700 text-surface-50' : 'text-surface-400 hover:text-surface-200'}"
            onclick={showRoutes}
          >
            Routes
          </button>
          <!-- Dashboard button disabled for now
          <button
            class="px-3 py-1.5 text-sm rounded transition-colors {page === 'dashboard' ? 'bg-surface-700 text-surface-50' : 'text-surface-400 hover:text-surface-200'}"
            onclick={showDashboard}
          >
            Dashboard
          </button>
          -->
          <button
            class="px-3 py-1.5 text-sm rounded transition-colors {page === 'tiles' ? 'bg-surface-700 text-surface-50' : 'text-surface-400 hover:text-surface-200'}"
            onclick={showTiles}
          >
            Map Tiles
          </button>
          <button
            class="px-3 py-1.5 text-sm rounded transition-colors {page === 'settings' ? 'bg-surface-700 text-surface-50' : 'text-surface-400 hover:text-surface-200'}"
            onclick={showSettings}
          >
            Settings
          </button>
          <button
            class="px-3 py-1.5 text-sm rounded transition-colors {page === 'plugins' ? 'bg-surface-700 text-surface-50' : 'text-surface-400 hover:text-surface-200'}"
            onclick={showPlugins}
          >
            Plugins
          </button>
          <button
            class="px-3 py-1.5 text-sm rounded transition-colors {page === 'screenshots' ? 'bg-surface-700 text-surface-50' : 'text-surface-400 hover:text-surface-200'}"
            onclick={showScreenshots}
          >
            Captures
          </button>
          <button
            class="px-3 py-1.5 text-sm rounded transition-colors {page === 'clips' ? 'bg-surface-700 text-surface-50' : 'text-surface-400 hover:text-surface-200'}"
            onclick={showClips}
          >
            Clips
          </button>
        </div>
      {/snippet}
    </DeviceHeader>

    {#if updates && !updatesDismissed && (updates.cod?.available || updates.plugins?.available)}
      <UpdateBanner {updates} {isOnroad} onDismiss={() => updatesDismissed = true} onUpdate={handleUpdate} />
    {/if}

    <main class="flex-1 flex flex-col">
      {#if error}
        <div class="flex items-center justify-center h-64">
          <div class="text-center">
            <p class="text-engage-red text-lg mb-2">Connection Error</p>
            <p class="text-surface-400 text-sm">{error}</p>
            <button class="btn-ghost mt-4" onclick={() => location.reload()}>
              Retry
            </button>
          </div>
        </div>
      <!-- {:else if page === 'dashboard'}
        <DashboardPage {isOnroad} /> -->
      {:else if page === 'tiles'}
        <TileManager {isOnroad} />
      {:else if page === 'settings'}
        <SettingsPage {isOnroad} />
      {:else if page === 'plugins'}
        <PluginsPage {isOnroad} onOpenTiles={showTiles} />
      {:else if page === 'screenshots'}
        <ScreenshotsPage />
      {:else if page === 'clips'}
        <ClipsPage />
      {:else if $selectedRoute}
        <RouteDetailPage {isOnroad} />
      {:else}
        <RouteListPage />
      {/if}
    </main>
  </div>
{/if}
