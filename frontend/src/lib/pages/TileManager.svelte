<script>
  import { onMount, onDestroy } from 'svelte'
  import { fetchTileList, startTileDownload, fetchTileProgress, cancelTileDownload, deleteTile } from '../api.js'
  import { wgs84ToGcj02 } from '../gcj02.js'
  import { tileLabel, tileName } from '../tile-names.js'
  import { getTileConfig, tileLayerOptions } from '../tileSource.js'

  // The backend refuses tile download and delete while driving
  let { isOnroad = false } = $props()

  let mapContainer = $state(null)
  let map = null
  let L = null
  let gridLayers = []
  let resizeObserver = null
  const tileConfig = getTileConfig()

  // State
  // Every cell the manifest offers plus every cell on disk (see GET /v1/osm/tiles):
  // {lat, lon, installed: 'none' | <build> | 'unknown', available_build, update_available, size_mb, download_mb}
  let cells = $state([])
  let manifestBuild = $state(null)
  let reachable = $state(true)
  let selected = $state([])
  let selectedForDelete = $state([])
  let storage = $state({ total_mb: 0, tile_count: 0 })
  let progress = $state({ active: false, total: 0, done: 0, current: null, error: null })
  let error = $state(null)
  let pollTimer = null
  let gridLayerMap = {}  // "lat,lon" -> Leaflet rectangle layer

  // Grid range covering China (18-54N, 72-136E)
  const LAT_MIN = 18, LAT_MAX = 54
  const LON_MIN = 72, LON_MAX = 136
  const GRID_STEP = 2

  const downloaded = $derived(cells.filter(c => c.installed !== 'none'))
  // What "Refresh all installed" fetches: cells with an update or of unknown build.
  // The backend decides (needs_refresh); cells already at the latest build are skipped.
  const refreshable = $derived(cells.filter(c => c.needs_refresh))
  const updateCount = $derived(cells.filter(c => c.update_available).length)
  const unknownCount = $derived(cells.filter(c => c.installed === 'unknown').length)
  const refreshMb = $derived(
    Math.round(refreshable.reduce((sum, c) => sum + (c.download_mb || 0), 0) * 10) / 10
  )

  function tileKey(lat, lon) { return `${lat},${lon}` }

  function cellAt(lat, lon) {
    return cells.find(c => c.lat === lat && c.lon === lon)
  }

  // 'update' | 'installed' | 'unknown' | 'offered' | 'none'
  function cellStatus(c) {
    if (!c) return 'none'
    if (c.installed === 'none') return c.available_build ? 'offered' : 'none'
    if (c.installed === 'unknown') return 'unknown'
    return c.update_available ? 'update' : 'installed'
  }

  function applyList(data) {
    cells = data.cells || []
    manifestBuild = data.manifest_build || null
    reachable = data.reachable !== false
    storage = data.storage
  }

  function isDownloaded(lat, lon) {
    const c = cellAt(lat, lon)
    return !!c && c.installed !== 'none'
  }

  function isSelected(lat, lon) {
    return selected.some(t => t.lat === lat && t.lon === lon)
  }

  function isSelectedForDelete(lat, lon) {
    return selectedForDelete.some(t => t.lat === lat && t.lon === lon)
  }

  function toggleTile(lat, lon) {
    if (progress.active) return
    if (isDownloaded(lat, lon)) {
      // Toggle delete selection for downloaded tiles
      const idx = selectedForDelete.findIndex(t => t.lat === lat && t.lon === lon)
      if (idx >= 0) {
        selectedForDelete = selectedForDelete.filter((_, i) => i !== idx)
      } else {
        selectedForDelete = [...selectedForDelete, { lat, lon }]
      }
    } else {
      // Toggle download selection for empty tiles. Only cells the build offers can be fetched.
      if (cellStatus(cellAt(lat, lon)) !== 'offered') return
      const idx = selected.findIndex(t => t.lat === lat && t.lon === lon)
      if (idx >= 0) {
        selected = selected.filter((_, i) => i !== idx)
      } else {
        selected = [...selected, { lat, lon }]
      }
    }
    updateGrid()
  }

  function clearSelection() {
    selected = []
    selectedForDelete = []
    updateGrid()
  }

  const TILE_WEIGHT = 1

  const COLOR_INSTALLED = '#22c55e'
  const COLOR_UPDATE = '#f59e0b'
  const COLOR_UNKNOWN = '#a78bfa'

  function tileStyle(lat, lon) {
    if (isSelectedForDelete(lat, lon)) return { color: '#ef4444', weight: TILE_WEIGHT, fillOpacity: 0.28 }
    const status = cellStatus(cellAt(lat, lon))
    if (status === 'update') return { color: COLOR_UPDATE, weight: TILE_WEIGHT, fillOpacity: 0.18 }
    if (status === 'unknown') return { color: COLOR_UNKNOWN, weight: TILE_WEIGHT, fillOpacity: 0.16 }
    if (status === 'installed') return { color: COLOR_INSTALLED, weight: TILE_WEIGHT, fillOpacity: 0.14 }
    if (isSelected(lat, lon)) return { color: '#3b82f6', weight: TILE_WEIGHT, fillOpacity: 0.20 }
    // Offered but not installed: faintly marked, so it is clear where a download is possible
    if (status === 'offered') return { color: '#3a4254', weight: TILE_WEIGHT, fillOpacity: 0.07 }
    return { color: '#3a4254', weight: TILE_WEIGHT, fillOpacity: 0.01 }
  }

  function tileTooltip(lat, lon) {
    const c = cellAt(lat, lon)
    const status = cellStatus(c)
    const name = tileName(lat, lon)
    let label = name ? `${name}` : `${lat}, ${lon}`
    const size = c?.size_mb ?? '?'
    if (status === 'installed') label += ` — installed (${c.installed}) — ${size} MB`
    else if (status === 'update') label += ` — update available (${c.available_build}) — ${size} MB`
    else if (status === 'unknown') label += ` — installed (build unknown) — ${size} MB`
    else if (isSelected(lat, lon)) label += ' — selected'
    else if (status === 'offered') label += ` — ${c.download_mb} MB to download`
    else if (reachable && manifestBuild) label += ' — not in the current build'
    return label
  }

  function updateGrid() {
    if (!L || !map) return

    // Remove old grid layers
    for (const layer of gridLayers) map.removeLayer(layer)
    gridLayers = []
    gridLayerMap = {}

    for (let lat = LAT_MIN; lat < LAT_MAX; lat += GRID_STEP) {
      for (let lon = LON_MIN; lon < LON_MAX; lon += GRID_STEP) {
        // Transform grid corners for tile alignment
        const sw = tileConfig.gcj02 ? wgs84ToGcj02(lat, lon) : [lat, lon]
        const ne = tileConfig.gcj02 ? wgs84ToGcj02(lat + GRID_STEP, lon + GRID_STEP) : [lat + GRID_STEP, lon + GRID_STEP]
        const bounds = [sw, ne]
        const style = tileStyle(lat, lon)

        const rect = L.rectangle(bounds, {
          color: style.color,
          weight: style.weight,
          fillColor: style.color,
          fillOpacity: style.fillOpacity,
          className: 'tile-rect',
        })

        rect.on('click', () => {
          toggleTile(lat, lon)
        })

        rect.bindTooltip(tileTooltip(lat, lon), { sticky: true, className: 'tile-tooltip' })

        rect.addTo(map)
        gridLayers.push(rect)
        gridLayerMap[tileKey(lat, lon)] = rect
      }
    }

    // Bring selected tiles to front so borders aren't overlapped by neighbors
    for (const t of selected) {
      gridLayerMap[tileKey(t.lat, t.lon)]?.bringToFront()
    }
    for (const t of selectedForDelete) {
      gridLayerMap[tileKey(t.lat, t.lon)]?.bringToFront()
    }
  }

  async function refresh() {
    try {
      applyList(await fetchTileList())
      updateGrid()
    } catch (e) {
      error = e.message
    }
  }

  async function startDownload() {
    if (selected.length === 0 || progress.active || isOnroad) return
    error = null
    try {
      await startTileDownload(selected)
      startPolling()
    } catch (e) {
      error = e.message
    }
  }

  // Re-downloading every installed cell is a large transfer, so state the size
  // and make the user confirm or abort rather than firing on a single click.
  let confirmRefresh = $state(false)

  function armRefresh() {
    if (refreshable.length === 0 || progress.active || isOnroad) return
    confirmRefresh = true
  }

  async function refreshDownloaded() {
    confirmRefresh = false
    if (refreshable.length === 0 || progress.active || isOnroad) return
    error = null
    try {
      // Each cell is fetched, checked against its sha256 and swapped in whole,
      // so this also repairs stale or corrupt cells in place.
      await startTileDownload(refreshable.map(t => ({ lat: t.lat, lon: t.lon })))
      startPolling()
    } catch (e) {
      error = e.message
    }
  }

  async function cancelDownload() {
    try {
      await cancelTileDownload()
    } catch (e) {
      error = e.message
    }
  }

  async function handleDeleteSelected() {
    if (selectedForDelete.length === 0 || isOnroad) return
    error = null
    // Keep going past failures; a 404 means the tile is already gone.
    const failed = []
    for (const t of selectedForDelete) {
      try {
        await deleteTile(t.lat, t.lon)
      } catch (e) {
        if (e.status !== 404) failed.push({ ...t, message: e.message })
      }
    }
    selectedForDelete = failed.map(({ lat, lon }) => ({ lat, lon }))
    await refresh()
    if (failed.length) {
      error = `Could not delete ${failed.map(t => tileLabel(t.lat, t.lon)).join(', ')}: ${failed[0].message}`
    }
  }

  function startPolling() {
    stopPolling()
    pollTimer = setInterval(async () => {
      try {
        progress = await fetchTileProgress()
        if (!progress.active) {
          stopPolling()
          await refresh()
          // Remove successfully downloaded tiles from selection (after refresh updates downloaded list)
          selected = selected.filter(t => !isDownloaded(t.lat, t.lon))
          updateGrid()
        }
      } catch (e) {
        console.warn('poll error:', e)
      }
    }, 1000)
  }

  function stopPolling() {
    if (pollTimer) {
      clearInterval(pollTimer)
      pollTimer = null
    }
  }

  onMount(async () => {
    // Dynamic Leaflet import
    const leaflet = await import('leaflet')
    L = leaflet.default || leaflet

    await import('leaflet/dist/leaflet.css')

    if (!mapContainer) return

    // Center on China for AMap, wider view for OSM
    const center = tileConfig.gcj02 ? wgs84ToGcj02(32, 118) : [32, 118]
    map = L.map(mapContainer, {
      zoomControl: true,
      attributionControl: false,  // added below with prefix: false
      center,
      zoom: 5,
    })
    L.control.attribution({ prefix: false }).addTo(map)

    L.tileLayer(tileConfig.url, tileLayerOptions(tileConfig)).addTo(map)

    // Leaflet measures its container once, at init, but the surrounding flex
    // layout settles afterwards. Observe the container instead of guessing at
    // delays, so the map re-measures whenever it actually gets a size.
    resizeObserver = new ResizeObserver(() => map?.invalidateSize())
    resizeObserver.observe(mapContainer)

    try {
      applyList(await fetchTileList())

      // Check if download is active
      progress = await fetchTileProgress()
      if (progress.active) startPolling()
    } catch (e) {
      error = e.message
    }

    updateGrid()
  })

  onDestroy(() => {
    resizeObserver?.disconnect()
    stopPolling()
    if (map) {
      map.remove()
      map = null
    }
  })

  const progressPct = $derived(
    progress.total > 0 ? Math.round((progress.done / progress.total) * 100) : 0
  )

  const currentTileLabel = $derived(
    progress.current
      ? tileLabel(...progress.current.split(',').map(Number))
      : '...'
  )

</script>

<style>
  :global(.tile-rect) {
    cursor: pointer;
    transition: fill-opacity 0.15s;
  }
  :global(.tile-rect:hover) {
    fill-opacity: 0.5 !important;
  }
  :global(.tile-tooltip) {
    background: #161b28;
    color: #d1d5de;
    border: 1px solid #2a3040;
    font-size: 12px;
    padding: 3px 8px;
    border-radius: 4px;
    box-shadow: 0 2px 8px rgba(0,0,0,0.4);
  }
  :global(.tile-tooltip::before) {
    border-top-color: #2a3040 !important;
  }
  .animate-pulse-border {
    animation: pulse-border 2.5s ease-in-out infinite;
  }
  @keyframes pulse-border {
    0%, 100% { border-color: rgba(100, 116, 139, 0.4); }
    50% { border-color: rgba(100, 116, 139, 1); }
  }
</style>

<div class="flex flex-col flex-1 min-h-0">
  <!-- Map fills all available space -->
  <div class="flex-1 min-h-0 flex flex-col px-2 sm:px-4 pt-2 sm:pt-4">
    <div
      bind:this={mapContainer}
      class="w-full flex-1 min-h-0 rounded-lg overflow-hidden"
    ></div>
  </div>

  <!-- Controls pinned to bottom -->
  <div class="shrink-0 sticky bottom-0 z-[1000] bg-surface-900/95 backdrop-blur px-2 sm:px-4 py-2 space-y-2">
    {#if error}
      <div class="text-engage-red text-xs">{error}</div>
    {/if}
    <!-- Build and per-cell state -->
    <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-surface-400">
      {#if reachable && manifestBuild}
        <span title="Build date of the published catpilot map tiles">Latest build {manifestBuild}</span>
      {:else}
        <span class="text-amber-400">Can't check for updates (no connection to the tile server)</span>
      {/if}
      <span class="inline-flex items-center gap-1">
        <span class="inline-block w-2 h-2 rounded-sm" style="background:#22c55e"></span>
        installed ({downloaded.length - updateCount - unknownCount})
      </span>
      {#if updateCount > 0}
        <span class="inline-flex items-center gap-1 text-amber-400">
          <span class="inline-block w-2 h-2 rounded-sm" style="background:#f59e0b"></span>
          update available ({manifestBuild}): {updateCount}
        </span>
      {/if}
      {#if unknownCount > 0}
        <span class="inline-flex items-center gap-1" title="On the device without a build record, for example tiles copied by hand. Refresh to replace them with the published build.">
          <span class="inline-block w-2 h-2 rounded-sm" style="background:#a78bfa"></span>
          installed (build unknown): {unknownCount}
        </span>
      {/if}
    </div>
    {#if isOnroad && !progress.active}
      <div class="text-surface-400 text-xs">Downloading and deleting tiles is unavailable while driving.</div>
    {/if}
    {#if progress.error}
      <div class="text-engage-red text-xs p-1.5 rounded bg-engage-red/10">{progress.error}</div>
    {/if}

    {#if progress.active}
      <!-- Download progress -->
      <div class="flex items-center gap-3 min-h-[34px]">
        <div class="flex-1 min-w-0">
          <div class="flex items-center justify-between text-xs text-surface-300 mb-1">
            <span class="truncate">{currentTileLabel}</span>
            <span class="shrink-0 ml-2">{progressPct}%</span>
          </div>
          <div class="w-full h-1.5 rounded-full bg-surface-700 overflow-hidden">
            <div
              class="h-full rounded-full bg-engage-blue transition-all duration-300"
              style="width: {progressPct}%"
            ></div>
          </div>
        </div>
        <button
          class="shrink-0 px-3 py-1.5 text-xs rounded-lg bg-engage-red/20 text-engage-red hover:bg-engage-red/30 transition-colors"
          onclick={cancelDownload}
        >Cancel</button>
      </div>
    {:else}
      <!-- Action bar -->
      <div class="flex items-center gap-2 min-h-[34px]">
        {#if confirmRefresh}
          <div class="flex-1 flex items-center justify-center gap-2">
            <span class="text-xs text-surface-200">
              Re-download {refreshable.length} tile{refreshable.length === 1 ? '' : 's'} needing a refresh — about {refreshMb} MB?
            </span>
            <button
              class="px-3 py-1.5 text-xs rounded-lg bg-engage-blue text-white hover:bg-engage-blue/80 transition-colors"
              onclick={refreshDownloaded}
            >Confirm</button>
            <button
              class="px-2 py-1.5 text-xs text-surface-500 hover:text-surface-300 transition-colors"
              onclick={() => confirmRefresh = false}
            >Abort</button>
          </div>
        {:else if selectedForDelete.length > 0}
          <div class="flex-1 flex items-center justify-center gap-2">
            <button
              class="px-3 py-1.5 text-xs rounded-lg bg-engage-red/20 text-engage-red hover:bg-engage-red/30 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
              disabled={isOnroad}
              onclick={handleDeleteSelected}
            >
              Delete {selectedForDelete.length} selected
            </button>
            <button
              class="px-2 py-1.5 text-xs text-surface-500 hover:text-surface-300 transition-colors"
              onclick={() => { selectedForDelete = []; updateGrid() }}
            >Clear</button>
          </div>
        {:else if selected.length > 0}
          <div class="flex-1 flex items-center justify-center gap-2">
            <button
              class="px-3 py-1.5 text-xs rounded-lg bg-engage-blue text-white hover:bg-engage-blue/80 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
              disabled={isOnroad}
              onclick={startDownload}
            >
              Download {selected.length} selected
            </button>
            <button
              class="px-2 py-1.5 text-xs text-surface-500 hover:text-surface-300 transition-colors"
              onclick={clearSelection}
            >Clear</button>
          </div>
        {:else}
          <div class="flex-1 flex justify-center">
            <span class="text-sm text-surface-200 px-4 py-1.5 rounded-lg border border-dashed border-surface-500 animate-pulse-border">Click map to select tiles</span>
          </div>
        {/if}

        {#if downloaded.length > 0 && !confirmRefresh}
          <button
            class="shrink-0 px-3 py-1.5 text-xs rounded-lg bg-engage-blue text-white hover:bg-engage-blue/80 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
            disabled={isOnroad || refreshable.length === 0}
            onclick={armRefresh}
            title={refreshable.length === 0
              ? "All installed tiles are already at the latest build"
              : `Re-download ${refreshable.length} tiles that have an update or an unknown build (about ${refreshMb} MB) from build ${manifestBuild}`}
          >
            Refresh all installed
          </button>
        {/if}

      </div>
    {/if}
  </div>
</div>
