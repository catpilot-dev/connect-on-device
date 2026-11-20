<script>
  import { onMount } from 'svelte'
  import { fetchTileList } from '../api.js'
  import { getTileSource, setTileSource as saveTileSource, TILE_SOURCES } from '../tileSource.js'

  let { onOpenTiles } = $props()

  let tileStorage = $state(null)
  let tileSource = $state(getTileSource())

  onMount(() => {
    fetchTileList().then(d => { tileStorage = d.storage }).catch(() => {})
  })
</script>

<div class="space-y-4">
  <div>
    <button class="w-full flex items-center justify-between group" onclick={() => { if (onOpenTiles) onOpenTiles(); else window.location.href = '/tiles' }}>
      <div class="text-left">
        <div class="text-sm text-surface-100">Map Tiles Management</div>
        <div class="text-xs text-surface-500 mt-0.5">{#if tileStorage}{tileStorage.tile_count} tiles &middot; {tileStorage.total_mb} MB{:else}Download and manage OSM offline tiles{/if}</div>
      </div>
      <svg class="w-5 h-5 text-surface-500 group-hover:text-surface-300 transition-colors" viewBox="0 0 20 20" fill="currentColor">
        <path fill-rule="evenodd" d="M7.21 14.77a.75.75 0 01.02-1.06L11.168 10 7.23 6.29a.75.75 0 111.04-1.08l4.5 4.25a.75.75 0 010 1.08l-4.5 4.25a.75.75 0 01-1.06-.02z" clip-rule="evenodd" />
      </svg>
    </button>
  </div>
  <div class="pt-3 flex items-center gap-2">
    <div class="text-sm text-surface-100">Tile Source</div>
    <div class="flex-1"></div>
    {#each Object.entries(TILE_SOURCES) as [key, src]}
      <button
        class="px-2.5 py-1 text-xs rounded-full transition-colors {tileSource === key ? 'bg-engage-blue/20 text-engage-blue border border-engage-blue/40' : 'bg-surface-700 text-surface-300 border border-surface-600 hover:border-surface-500'}"
        onclick={() => { tileSource = key; saveTileSource(key) }}
      >
        {src.label}
      </button>
    {/each}
  </div>
</div>
