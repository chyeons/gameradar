// 게임레이더 v0.3 데이터 로더
// - deals.json (할인 10,741 + 무료): 네트워크 로드 → 실패 시 앱 내장 ./deals.json 오프라인 폴백
// - catalog/index.json + 스토어별 catalog/*.json: 필요한 스토어만 지연 로딩 후 메모리 캐시
// - Steam 공식 검색 API: '전체 게임' 탭 검색 보조 호출 (CORS/네트워크 실패 시 조용히 무시)
(function () {
  'use strict';

  const DEALS_URL = 'https://raw.githubusercontent.com/chyeons/gameradar/main/deals.json';
  const CATALOG_INDEX_URL = 'https://raw.githubusercontent.com/chyeons/gameradar/main/catalog/index.json';
  const CATALOG_BASE_URL = 'https://raw.githubusercontent.com/chyeons/gameradar/main/';
  const STEAM_SEARCH_URL = 'https://store.steampowered.com/api/storesearch/';
  const CATALOG_FILES = {
    steam: 'catalog/steam_top.json',
    nintendo: 'catalog/nintendo.json',
    epic: 'catalog/epic.json',
    playstation: 'catalog/ps.json',
    stove: 'catalog/stove.json'
  };
  const STORE_NAME = {
    steam: '스팀',
    nintendo: '닌텐도 e숍',
    playstation: '플레이스테이션',
    epic: '에픽게임즈',
    stove: 'STOVE'
  };
  const STORE_KEYS = {
    steam: 'steam', '스팀': 'steam',
    nintendo: 'nintendo', '닌텐도 e숍': 'nintendo', switch: 'nintendo',
    playstation: 'playstation', '플레이스테이션': 'playstation', ps: 'playstation',
    epic: 'epic', '에픽게임즈': 'epic',
    stove: 'stove', '스토브': 'stove'
  };

  let loadedDay = '';
  const catalogCache = {};    // store -> 정규화된 items 배열 (메모리 캐시)
  const catalogPending = {};  // store -> 진행 중 Promise (중복 요청 방지)
  let catalogIndex = null;
  let catalogIndexPromise = null;

  async function fetchJson(url, ms) {
    const ctrl = new AbortController();
    const timer = setTimeout(function () { ctrl.abort(); }, ms || 8000);
    try {
      const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      return await res.json();
    } finally {
      clearTimeout(timer);
    }
  }

  function numOrNull(v) {
    if (v === null || v === undefined || v === '') return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }

  function storeKeyOf(raw, storeName) {
    const a = STORE_KEYS[String(raw || '').toLowerCase()];
    if (a) return a;
    const b = STORE_KEYS[String(storeName || '')];
    return b || String(raw || '').toLowerCase();
  }

  // ---- deals.json 실제 필드 매핑 ----
  // free_games: id, store, store_name, title, name, price, original_krw, original_price,
  //             discount, end_date, endIso, image, url
  function normalizeFree(it) {
    const store = storeKeyOf(it.store, it.store_name);
    const origKrw = numOrNull(it.original_krw);
    const orig = numOrNull(it.original_price);
    let endIso = it.endIso || null;
    if (!endIso && it.end_date) {
      const t = Date.parse(it.end_date);
      if (!Number.isNaN(t)) endIso = new Date(t).toISOString();
    }
    return {
      id: String(it.id),
      kind: 'free',
      store: store,
      storeName: STORE_NAME[store] || it.store_name || store,
      title: it.title || it.name || '',
      image: it.image || '',
      url: it.url || '',
      price: 0,
      originalPrice: (origKrw && origKrw > 0) ? origKrw : ((orig && orig > 0) ? orig : 0),
      discount: numOrNull(it.discount) || 0,
      endIso: endIso
    };
  }

  // steam_deals: id, rank, store, store_name, app_id, title, name, discount_percent, discount,
  //              original_krw, original_price, sale_krw, price, players_now, review_desc,
  //              review_total, review_percent, released, endIso, image, url
  // epic_deals / nintendo_deals / playstation_deals / stove_deals:
  //              id, store, store_name, title, name, price, original_price, discount, endIso, image, url
  //              (+ platforms / discount_text / sales_status / product_type / slug)
  function normalizeDeal(it) {
    const store = storeKeyOf(it.store, it.store_name);
    const saleKrw = numOrNull(it.sale_krw);
    const origKrw = numOrNull(it.original_krw);
    const discPct = numOrNull(it.discount_percent);
    return {
      id: String(it.id),
      kind: 'deal',
      store: store,
      storeName: STORE_NAME[store] || it.store_name || store,
      title: it.title || it.name || '',
      image: it.image || '',
      url: it.url || '',
      price: saleKrw !== null ? saleKrw : numOrNull(it.price),
      originalPrice: origKrw !== null ? origKrw : numOrNull(it.original_price),
      discount: (discPct !== null ? discPct : numOrNull(it.discount)) || 0,
      endIso: it.endIso || null,
      rank: numOrNull(it.rank),
      appId: numOrNull(it.app_id),
      playersNow: numOrNull(it.players_now),
      reviewDesc: it.review_desc || '',
      reviewTotal: numOrNull(it.review_total),
      reviewPercent: numOrNull(it.review_percent),
      released: it.released || '',
      platforms: Array.isArray(it.platforms) ? it.platforms.slice() : null,
      salesStatus: it.sales_status || null,
      productType: it.product_type || null
    };
  }

  function normalizeDeals(raw) {
    const r = raw || {};
    const out = {
      updatedAt: r.updated_at || '',
      historyStartsFrom: r.history_starts_from || '',
      free: [],
      deals: []
    };
    let order = 0;
    const free = Array.isArray(r.free_games) ? r.free_games : [];
    for (let i = 0; i < free.length; i++) {
      const g = normalizeFree(free[i]);
      g.order = order++;
      out.free.push(g);
    }
    const lists = [r.steam_deals, r.epic_deals, r.nintendo_deals, r.playstation_deals, r.stove_deals];
    for (let k = 0; k < lists.length; k++) {
      const list = Array.isArray(lists[k]) ? lists[k] : [];
      for (let i = 0; i < list.length; i++) {
        const g = normalizeDeal(list[i]);
        g.order = order++;
        out.deals.push(g);
      }
    }
    return out;
  }

  // ---- catalog/*.json: items[{ id, store, title, price, original_price, discount, url, image, rank }] ----
  function normalizeCatalogItem(it, store) {
    const st = storeKeyOf(it.store, null) || store;
    return {
      id: String(it.id),
      kind: 'catalog',
      store: st,
      storeName: STORE_NAME[st] || st,
      title: it.title || it.name || '',
      image: it.image || '',
      url: it.url || '',
      price: numOrNull(it.price),
      originalPrice: numOrNull(it.original_price),
      discount: numOrNull(it.discount) || 0,
      rank: numOrNull(it.rank),
      endIso: null
    };
  }

  function loadCatalogIndex() {
    if (catalogIndex) return Promise.resolve(catalogIndex);
    if (!catalogIndexPromise) {
      catalogIndexPromise = fetchJson(CATALOG_INDEX_URL + '?t=' + Date.now(), 8000)
        .then(function (idx) {
          catalogIndex = idx || null;
          return catalogIndex;
        })
        .catch(function (e) {
          console.warn('[게임레이더] catalog/index.json 로드 실패 → 기본 경로 사용', e);
          catalogIndexPromise = null;
          return null;
        });
    }
    return catalogIndexPromise;
  }

  function loadCatalogStore(store) {
    if (catalogCache[store]) return Promise.resolve(catalogCache[store]);
    if (catalogPending[store]) return catalogPending[store];
    const p = (async function () {
      let file = CATALOG_FILES[store];
      const idx = await loadCatalogIndex();
      if (idx && idx.stores && idx.stores[store] && idx.stores[store].file) file = idx.stores[store].file;
      if (!file) throw new Error('unknown store: ' + store);
      const json = await fetchJson(CATALOG_BASE_URL + file + '?t=' + Date.now(), 20000);
      const rawItems = Array.isArray(json && json.items) ? json.items : (Array.isArray(json) ? json : []);
      const items = [];
      for (let i = 0; i < rawItems.length; i++) items.push(normalizeCatalogItem(rawItems[i], store));
      catalogCache[store] = items;
      return items;
    })();
    catalogPending[store] = p;
    p.then(function () { delete catalogPending[store]; }, function () { delete catalogPending[store]; });
    return p;
  }

  // ---- Steam 공식 검색 API (보조) ----
  // 응답: { total, items: [{ type:'app', id, name, price:{currency,initial,final}, tiny_image, platforms }] }
  // KRW 가격은 100분의 1 단위(예: 4212000 → 42,120원)로 내려온다.
  async function searchSteam(term) {
    const q = String(term || '').trim();
    if (!q) return [];
    const url = STEAM_SEARCH_URL + '?term=' + encodeURIComponent(q) + '&l=korean&cc=kr';
    const json = await fetchJson(url, 6000);
    const list = Array.isArray(json && json.items) ? json.items : [];
    const out = [];
    for (let i = 0; i < list.length; i++) {
      const it = list[i];
      if (!it || it.type !== 'app' || it.id === undefined || it.id === null) continue;
      let price = null;
      let original = null;
      let discount = 0;
      if (it.price && typeof it.price.final === 'number') {
        price = Math.round(it.price.final / 100);
        original = typeof it.price.initial === 'number' ? Math.round(it.price.initial / 100) : null;
        if (original && original > price) discount = Math.round((1 - price / original) * 100);
      }
      let platforms = null;
      if (it.platforms && typeof it.platforms === 'object') {
        platforms = Object.keys(it.platforms).filter(function (k) { return it.platforms[k]; }).map(function (k) { return k.toUpperCase(); });
        if (!platforms.length) platforms = null;
      }
      out.push({
        id: 'steam-' + it.id,
        kind: 'search',
        store: 'steam',
        storeName: STORE_NAME.steam,
        title: it.name || '',
        image: it.tiny_image || '',
        url: 'https://store.steampowered.com/app/' + it.id + '/',
        price: price,
        originalPrice: original,
        discount: discount,
        endIso: null,
        rank: i + 1,
        appId: it.id,
        platforms: platforms
      });
    }
    return out;
  }

  // 순서: 서버 → 앱에 포함된 deals.json (오프라인 폴백)
  async function loadDeals() {
    const day = new Date().toDateString();
    try {
      const raw = await fetchJson(DEALS_URL + '?t=' + Date.now(), 15000);
      if (raw && (Array.isArray(raw.steam_deals) || Array.isArray(raw.free_games))) {
        loadedDay = day;
        return { data: normalizeDeals(raw), source: 'network' };
      }
      throw new Error('unexpected deals.json shape');
    } catch (e) {
      console.warn('[게임레이더] 네트워크 로드 실패 → 앱 내장 deals.json 사용', e);
    }
    const raw = await fetchJson('./deals.json', 15000);
    loadedDay = day;
    return { data: normalizeDeals(raw), source: 'bundle' };
  }

  async function refreshDeals() {
    try {
      const res = await loadDeals();
      if (typeof window.renderDeals === 'function') window.renderDeals(res.data, res.source);
    } catch (e) {
      console.error('[게임레이더] 할인 정보를 불러올 수 없음', e);
      if (typeof window.renderDealsError === 'function') window.renderDealsError(e);
    }
  }

  function getCatalogTotal() {
    if (!catalogIndex) return 0;
    if (typeof catalogIndex.total_count === 'number') return catalogIndex.total_count;
    let n = 0;
    const stores = catalogIndex.stores || {};
    Object.keys(stores).forEach(function (k) { n += (stores[k] && stores[k].count) || 0; });
    return n;
  }

  window.GameRadarData = {
    DEALS_URL: DEALS_URL,
    CATALOG_INDEX_URL: CATALOG_INDEX_URL,
    CATALOG_FILES: CATALOG_FILES,
    loadDeals: loadDeals,
    normalizeDeals: normalizeDeals,
    loadCatalogIndex: loadCatalogIndex,
    loadCatalogStore: loadCatalogStore,
    searchSteam: searchSteam,
    getCatalogTotal: getCatalogTotal
  };
  window.GameRadarRefresh = refreshDeals;

  window.addEventListener('DOMContentLoaded', refreshDeals);
  window.addEventListener('online', refreshDeals);
  // 앱을 다시 열었을 때 날짜가 바뀌었으면 갱신
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden && loadedDay !== new Date().toDateString()) refreshDeals();
  });
})();
