/** Map tile source preference — persisted to localStorage */

const STORAGE_KEY = 'mapTileSource'
const DEFAULT = 'osm'

export const TILE_SOURCES = {
  osm: {
    label: 'OSM',
    desc: 'OpenStreetMap (global)',
    url: 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
    className: 'map-tiles-dark',  // light tiles, darkened by CSS filter (app.css)
    gcj02: false,  // standard WGS-84
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  },
  amap: {
    label: 'AMap',
    desc: 'Gaode Maps (China)',
    url: 'https://wprd0{s}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=7&x={x}&y={y}&z={z}',
    subdomains: '1234',
    className: 'map-tiles-dark',
    gcj02: true,  // needs WGS-84 → GCJ-02 transform
    maxZoom: 18,
  },
}

/** Key of the stored preference; unknown or retired keys (e.g. 'cartodb') give the default. */
export function getTileSource() {
  if (typeof localStorage === 'undefined') return DEFAULT
  const key = localStorage.getItem(STORAGE_KEY)
  return key in TILE_SOURCES ? key : DEFAULT
}

export function setTileSource(key) {
  if (typeof localStorage !== 'undefined') {
    localStorage.setItem(STORAGE_KEY, key)
  }
}

/** Config for the stored preference. */
export function getTileConfig() {
  return TILE_SOURCES[getTileSource()]
}

/** Leaflet tileLayer options for a source; optional fields are omitted, not undefined. */
export function tileLayerOptions(cfg) {
  const opts = { maxZoom: cfg.maxZoom }
  if (cfg.subdomains) opts.subdomains = cfg.subdomains
  if (cfg.className) opts.className = cfg.className
  if (cfg.attribution) opts.attribution = cfg.attribution
  return opts
}
