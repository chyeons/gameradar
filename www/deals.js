const DEALS_URL = 'https://raw.githubusercontent.com/chyeons/gameradar/main/deals.json';
const CACHE_KEY = 'gameradar:deals';
let loadedDay = '';

async function fetchJson(url, ms = 8000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), ms);
  try {
    const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    return await res.json();
  } finally {
    clearTimeout(timer);
  }
}

// 순서: 서버 → 마지막 저장본 → 앱에 포함된 deals.json
async function loadDeals() {
  const day = new Date().toDateString();
  try {
    const data = await fetchJson(DEALS_URL + '?t=' + Date.now());
    try { localStorage.setItem(CACHE_KEY, JSON.stringify(data)); } catch {}
    loadedDay = day;
    return { data, source: 'network' };
  } catch (e) {
    console.warn('네트워크 로드 실패', e);
  }
  try {
    const cached = JSON.parse(localStorage.getItem(CACHE_KEY));
    if (cached) return { data: cached, source: 'cache' };
  } catch {}
  return { data: await fetchJson('./deals.json'), source: 'bundle' };
}

async function refreshDeals() {
  try {
    const { data, source } = await loadDeals();
    window.renderDeals(data, source); // 기존 화면 그리기 함수
  } catch (e) {
    console.error('할인 정보를 불러올 수 없음', e);
  }
}

window.addEventListener('DOMContentLoaded', refreshDeals);
window.addEventListener('online', refreshDeals);
// 앱을 다시 열었을 때 날짜가 바뀌었으면 갱신
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && loadedDay !== new Date().toDateString()) refreshDeals();
});
