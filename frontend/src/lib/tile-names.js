/**
 * Human-readable names for 2°x2° OSM tile grid cells.
 * Key format: "lat,lon" (even integers, grid-aligned): floor(v/2)*2, as
 * tile_manager._snap_to_grid. Each tile covers [lat, lat+2) x [lon, lon+2).
 * Each cell is labelled with the cities whose centre lies inside it (generated
 * from city-centre coordinates, not hand-placed).
 */
const TILE_NAMES = {
  // Northeast
  '44,126': 'Harbin',
  '42,124': 'Changchun',
  '40,122': 'Shenyang',
  '38,120': 'Dalian',

  // Beijing-Tianjin-Hebei
  '38,116': 'Beijing / Tianjin',
  '38,118': 'Tangshan',
  '38,114': 'Shijiazhuang',

  // Shandong
  '36,116': 'Jinan',
  '36,120': 'Qingdao / Yantai',
  '36,122': 'Weihai',
  '36,118': 'Weifang',
  '34,118': 'Linyi / Lianyungang',

  // Jiangsu / Anhui
  '34,116': 'Xuzhou',
  '32,118': 'Nanjing / Yangzhou / Chuzhou',
  '32,120': 'Yancheng',
  '30,116': 'Hefei / Anqing',
  '28,118': 'Huangshan / Jinhua / Lishui',

  // Shanghai / Zhejiang
  '30,120': 'Shanghai / Hangzhou / Nantong',
  '28,120': 'Taizhou / Wenling',
  '26,120': 'Wenzhou',

  // Fujian
  '26,118': 'Fuzhou / Nanping',
  '24,118': 'Putian / Xiamen',
  '24,116': 'Zhangzhou / Longyan / Meizhou',
  '26,116': 'Sanming',

  // Jiangxi
  '28,114': 'Nanchang / Jiujiang',
  '28,116': 'Shangrao / Yingtan',
  '26,114': 'Ji\'an',
  '24,114': 'Ganzhou',

  // Guangdong
  '22,112': 'Guangzhou / Zhuhai / Zhongshan',
  '22,114': 'Shenzhen / Heyuan',
  '22,116': 'Shantou / Chaozhou',
  '24,112': 'Shaoguan / Chenzhou',

  // Hubei / Hunan
  '30,114': 'Wuhan',
  '30,112': 'Jingzhou',
  '30,110': 'Yichang',
  '28,112': 'Changsha',
  '26,112': 'Zhuzhou / Hengyang',
  '26,110': 'Yongzhou',

  // Guangxi
  '22,108': 'Nanning',
  '24,110': 'Guilin / Hezhou',
  '24,108': 'Liuzhou / Hechi',

  // Sichuan / Chongqing
  '30,104': 'Chengdu / Mianyang',
  '28,106': 'Chongqing',
  '32,104': 'Guangyuan',
  '28,102': 'Leshan',
  '28,104': 'Yibin / Luzhou',

  // Hainan
  '20,110': 'Haikou',
  '18,108': 'Sanya',
  '18,110': 'Wanning',

  // Yunnan
  '24,102': 'Kunming / Qujing',
  '22,100': 'Xishuangbanna',

  // Henan
  '34,112': 'Zhengzhou / Luoyang',
  '34,114': 'Kaifeng / Shangqiu',
  '32,112': 'Nanyang',
  '32,114': 'Xinyang',

  // Shaanxi
  '34,108': 'Xi\'an',
  '32,106': 'Hanzhong',

  // Guizhou
  '26,106': 'Guiyang / Zunyi',

  // Inner Mongolia
  '40,110': 'Hohhot',
  '40,108': 'Baotou',
  '40,112': 'Ulanqab',

  // Xinjiang
  '42,86': 'Urumqi',
  '38,74': 'Kashgar',

  // Tibet
  '28,90': 'Lhasa',
}

/**
 * Get human-readable name for a tile, or null if not mapped.
 * @param {number} lat - Grid-aligned latitude (even integer)
 * @param {number} lon - Grid-aligned longitude (even integer)
 * @returns {string|null}
 */
export function tileName(lat, lon) {
  return TILE_NAMES[`${lat},${lon}`] || null
}

/**
 * Format tile label: "Shanghai / Hangzhou (30, 120)" or "30, 120"
 * @param {number} lat
 * @param {number} lon
 * @returns {string}
 */
export function tileLabel(lat, lon) {
  const name = tileName(lat, lon)
  return name ? `${name} (${lat}, ${lon})` : `${lat}, ${lon}`
}
