#!/usr/bin/env python3
"""게임레이더 가격 수집기 (한국 KRW) — 스팀·에픽·닌텐도·플레이스테이션·STOVE.

한 번 실행할 때마다:
  - deals.json          : 5개 스토어의 현재 가격·할인 목록
  - price-history.json  : 게임별 가격 스냅샷 — 직전 기록과 price·discount가 달라진 날만 추가(변경분 저장, 첫 수집은 항상 추가)

2027-01-01(KST) 자정부터 자체 수집한 값만 쌓는다. 과거 이력은 가져오지 않는다.
스토어 하나가 실패해도 다른 스토어 수집은 계속된다(수집기별 try/except, 5개 스토어는 병렬 수집).
요청 사이 지연(호스트별 잠금) + 평범한 브라우저 User-Agent 사용, 하루 1회 실행 전제.
"""
import argparse
import html as html_lib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path

KST = timezone(timedelta(hours=9))
HISTORY_STARTS_FROM = "2027-01-01"

# 평범한 브라우저 User-Agent (회사명·에이전트 이름 금지)
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Accept-Encoding": "identity",
}

# 호스트별 최소 요청 간격(초) — 차단(403/429) 회피용
MIN_INTERVAL = {
    "store.steampowered.com": 1.2,
    "store-site-backend-static.ak.epicgames.com": 1.0,
    "store.epicgames.com": 1.0,
    "api.ec.nintendo.com": 1.0,
    "store.nintendo.co.kr": 1.5,
    "web.np.playstation.com": 1.2,
    "store.playstation.com": 1.0,
    "api.onstove.com": 1.5,
    "store.onstove.com": 1.2,
}
_last_request = {}
_host_locks = {}
_host_locks_guard = threading.Lock()


def _host_lock(host):
    """호스트별 요청 간격을 지키기 위한 잠금(스토어를 병렬로 수집해도 같은 호스트에는 한 번에 하나만)."""
    with _host_locks_guard:
        lk = _host_locks.get(host)
        if lk is None:
            lk = _host_locks[host] = threading.Lock()
        return lk


class StoreError(Exception):
    pass


SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent if SCRIPT_DIR.name == "scripts" else SCRIPT_DIR


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------
def _request(url, data=None, headers=None, timeout=20, retries=1):
    host = urllib.parse.urlparse(url).netloc
    interval = MIN_INTERVAL.get(host, 0.6)
    h = dict(HEADERS)
    if headers:
        h.update(headers)
    with _host_lock(host):
        last = _last_request.get(host)
        if last is not None:
            wait = interval - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        for attempt in range(retries + 1):
            _last_request[host] = time.monotonic()
            try:
                req = urllib.request.Request(url, data=data, headers=h)
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return r.status, r.read(), r.headers.get("Content-Type", "")
            except urllib.error.HTTPError as e:
                if e.code in (403, 429) or attempt >= retries:
                    raise StoreError(f"HTTP {e.code}")
            except Exception as e:  # timeout, URLError, ...
                if attempt >= retries:
                    raise StoreError(f"{type(e).__name__}: {e}")
            time.sleep(2.0)
    raise StoreError("request failed")


def get_json(url, headers=None, timeout=15, data=None):
    _, body, _ = _request(url, data=data, headers=headers, timeout=timeout)
    return json.loads(body.decode("utf-8", "replace"))


def get_text(url, headers=None, timeout=20):
    _, body, _ = _request(url, headers=headers, timeout=timeout)
    return body.decode("utf-8", "replace")


def krw(text):
    """'19,800원' / '₩ 19,800' → 19800. 숫자가 없으면 None."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return int(text)
    digits = re.sub(r"[^\d]", "", str(text))
    return int(digits) if digits else None


def to_kst_iso(utc_str):
    if not utc_str:
        return None
    try:
        dt = datetime.fromisoformat(str(utc_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(KST).isoformat(timespec="seconds")
    except Exception:
        return str(utc_str)


# --------------------------------------------------------------------------
# 앱 카탈로그 (www/index.html 의 DEALS / GAMES / CATALOG_ONLY)
# --------------------------------------------------------------------------
def load_app_catalog(root):
    path = None
    for cand in (root / "www" / "index.html", root / "app-repo" / "www" / "index.html"):
        if cand.exists():
            path = cand
            break
    if path is None:
        return []
    html = path.read_text(encoding="utf-8")
    marks = list(re.finditer(r'\n  \{\n    id: "([^"]+)"', html))
    items = []
    for i, m in enumerate(marks):
        start = m.start()
        end = marks[i + 1].start() if i + 1 < len(marks) else min(len(html), start + 8000)
        seg = html[start:end]

        def s(key):
            mm = re.search(rf'\b{key}: "([^"]*)"', seg)
            return mm.group(1) if mm else None

        def n(key):
            mm = re.search(rf'\b{key}: (\d+)', seg)
            return int(mm.group(1)) if mm else None

        url = s("url") or ""
        aid = re.search(r'store\.steampowered\.com/app/(\d+)', url)
        stove_no = re.search(r'store\.onstove\.com/ko/games/(\d+)', url)
        epic_slug = re.search(r'store\.epicgames\.com/(?:ko/)?p/([^/?"]+)', url)
        items.append({
            "id": m.group(1),
            "title": s("title") or m.group(1),
            "store": s("store") or "",
            "url": url,
            "steam_app_id": int(aid.group(1)) if aid else None,
            "stove_gameno": stove_no.group(1) if stove_no else None,
            "epic_slug": epic_slug.group(1) if epic_slug else None,
            "embedded_price": n("saleKrw"),
            "embedded_original": n("worthKrw"),
            "embedded_original_text": s("originalPrice"),
            "embedded_discount": n("discount"),
        })
    return items


def embedded_snap(blk):
    """라이브 조회가 실패했을 때 앱에 박혀 있는 값으로 대신한다."""
    store = blk["store"]
    orig = blk["embedded_original"] or krw(blk["embedded_original_text"]) or 0
    if store in ("epic", "stove"):
        return {"price": 0, "original_price": orig, "discount": 100}
    price = blk["embedded_price"]
    if price is None:
        price = 0
    disc = blk["embedded_discount"]
    if disc is None:
        disc = round((orig - price) * 100 / orig) if orig else 0
    return {"price": price, "original_price": orig, "discount": disc}


# --------------------------------------------------------------------------
# Steam
# --------------------------------------------------------------------------
def fetch_steam_players(app_id: int):
    try:
        data = get_json(f"https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/?appid={app_id}", timeout=8)
        return int((data.get("response") or {}).get("player_count") or 0)
    except Exception:
        return None


def fetch_steam_review(app_id: int):
    try:
        data = get_json(
            f"https://store.steampowered.com/appreviews/{app_id}?json=1&language=korean&purchase_type=all&num_per_page=0",
            timeout=8,
        )
        qs = data.get("query_summary") or {}
        total = int(qs.get("total_reviews") or 0)
        pos = int(qs.get("total_positive") or 0)
        desc = qs.get("review_score_desc") or ""
        pct = round((pos / total) * 100) if total > 0 else None
        return {"desc": desc, "total": total, "percent": pct}
    except Exception:
        return {"desc": "", "total": 0, "percent": None}


def fetch_steam_price(app_id):
    url = f"https://store.steampowered.com/api/appdetails?appids={app_id}&cc=kr&l=korean&filters=price_overview"
    d = get_json(url)
    data = (d.get(str(app_id)) or {}).get("data") or {}
    po = data.get("price_overview")
    if not po:
        return None
    return {
        "price": int(po.get("final", 0)) // 100,
        "original_price": int(po.get("initial", 0)) // 100,
        "discount": int(po.get("discount_percent") or 0),
    }


STEAM_SEARCH_URL = "https://store.steampowered.com/search/results/"
STEAM_PAGE_SIZE = 100
STEAM_MAX_PAGES = 60  # 100개×60 = 6,000건 상한 (2026-12-31 기준 한국 할인 전체 5,466건)


def parse_steam_search_html(html_text):
    """스팀 검색 결과 HTML(results_html)에서 할인 게임 행을 파싱한다.
    행마다: data-ds-appid, <span class="title">, discount_block의 data-discount·
    data-price-final(원×100), discount_original_price, 사용자 평가 툴팁.
    """
    items = []
    chunks = re.split(r'(?=<a href="https?://store\.steampowered\.com/app/\d+/)', html_text)
    for seg in chunks[1:]:
        head = seg[:1800]
        if "search_result_row" not in head:
            continue
        m_app = re.search(r'data-ds-appid="(\d+)"', head)
        if not m_app:
            continue  # 꾸러미(package) 등 app id가 없는 행은 건너뜀
        aid = int(m_app.group(1))
        m_title = re.search(r'<span class="title">(.*?)</span>', seg, re.S)
        title = html_lib.unescape(m_title.group(1)).strip() if m_title else None
        if not title:
            continue
        m_disc = re.search(r'data-discount="(\d+)"', seg)
        disc = int(m_disc.group(1)) if m_disc else 0
        if disc <= 0:
            continue
        sale = orig = None
        m_final = re.search(r'data-price-final="(\d+)"', seg)
        if m_final:
            sale = int(m_final.group(1)) // 100  # 스팀 원화 가격은 ×100 단위로 내려온다
        m_orig = re.search(r'discount_original_price[^>]*>\s*([^<]+)<', seg)
        if m_orig:
            orig = krw(m_orig.group(1))
        if sale is None and orig is None:
            continue
        if sale is None:
            sale = round(orig * (100 - disc) / 100) if orig else 0
        if not orig or orig <= sale:
            orig = round(sale * 100 / (100 - disc)) if disc < 100 else sale
        m_img = re.search(r'<div class="search_capsule"><img src="([^"]+)"', seg)
        img = html_lib.unescape(m_img.group(1)) if m_img else \
            f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{aid}/header.jpg"
        m_rel = re.search(r'search_released[^>]*>\s*([^<]*)<', seg)
        released = m_rel.group(1).strip() if m_rel else None
        rdesc, rtotal, rpct = "", 0, None
        m_rev = re.search(r'<span class="search_review_summary[^"]*" data-tooltip-html="([^"]*)"', seg)
        if m_rev:
            tip = html_lib.unescape(m_rev.group(1))
            rdesc = tip.split("<br>")[0].strip()
            m_cnt = re.search(r'평가\s*([\d,]+)개 중 (\d+)%', tip)
            if m_cnt:
                rtotal = int(m_cnt.group(1).replace(",", ""))
                rpct = int(m_cnt.group(2))
        items.append({
            "app_id": aid, "title": title, "discount": disc, "price": sale,
            "original_price": orig, "image": img, "released": released,
            "review_desc": rdesc, "review_total": rtotal, "review_percent": rpct,
        })
    return items


def _steam_row(item, rank):
    return {
        "id": f"steam-{item['app_id']}",
        "rank": rank,
        "store": "steam",
        "store_name": "스팀",
        "app_id": item["app_id"],
        "title": item["title"],
        "name": item["title"],
        "discount_percent": item["discount"],
        "discount": item["discount"],
        "original_krw": item["original_price"],
        "original_price": item["original_price"],
        "sale_krw": item["price"],
        "price": item["price"],
        "players_now": None,
        "review_desc": item.get("review_desc") or "",
        "review_total": item.get("review_total") or 0,
        "review_percent": item.get("review_percent"),
        "released": item.get("released"),
        "endIso": None,
        "image": item["image"],
        "url": f"https://store.steampowered.com/app/{item['app_id']}/",
    }


def fetch_steam_deals(max_pages: int = STEAM_MAX_PAGES, page_size: int = STEAM_PAGE_SIZE):
    """한국(cc=kr) 스팀 할인 게임 전체 목록 — 공식 스토어 검색(특가 필터, 인기순) 페이지네이션.
    응답 JSON {total_count, results_html}. 429/403 등 차단 시 그때까지 모은 것만 반환하고
    meta에 부분 수집 사실을 기록한다(재시도로 두드리지 않음).
    """
    out, seen = [], set()
    meta = {"total_count": None, "pages_ok": 0, "error": None, "complete": False}
    start = 0
    for _ in range(max_pages):
        qs = urllib.parse.urlencode({
            "specials": 1, "category1": 998, "cc": "kr", "l": "korean",
            "filter": "topsellers", "start": start, "count": page_size, "infinite": 1,
        })
        d = None
        for attempt in range(2):
            try:
                _, raw, _ = _request(STEAM_SEARCH_URL + "?" + qs,
                                     headers={"Accept": "application/json,text/html,*/*"}, retries=0)
                d = json.loads(raw.decode("utf-8", "replace"))
                break
            except Exception as e:
                if "429" in str(e) and attempt == 0:
                    # 스팀 요청 한도 초과 → 30초 쉬고 같은 페이지 한 번만 다시 시도(그래도 막히면 중단)
                    meta["cooled_down"] = True
                    time.sleep(30)
                    continue
                meta["error"] = str(e)
                break
        if d is None:
            break
        if meta["total_count"] is None:
            meta["total_count"] = int(d.get("total_count") or 0)
        rows = parse_steam_search_html(d.get("results_html") or "")
        meta["pages_ok"] += 1
        for it in rows:
            if it["app_id"] in seen:
                continue
            seen.add(it["app_id"])
            out.append(_steam_row(it, len(out) + 1))
        start += page_size
        if not rows or (meta["total_count"] and start >= meta["total_count"]):
            meta["complete"] = True
            break
    return out, meta


def fetch_steam_featured(limit: int = 15):
    """대체용: featuredcategories 특가·베스트셀러(기존 방식)."""
    url = "https://store.steampowered.com/api/featuredcategories/?cc=kr&l=korean"
    data = get_json(url)
    specials = data.get("specials", {}).get("items", [])
    top_sellers = data.get("top_sellers", {}).get("items", [])
    merged = specials + [x for x in top_sellers if (x.get("discount_percent") or 0) >= 15]
    seen = set()
    out = []
    rank = 1
    for it in merged:
        aid = it.get("id")
        disc = int(it.get("discount_percent") or 0)
        if not aid or aid in seen or disc < 15:
            continue
        seen.add(aid)
        orig = (it.get("original_price") or 0) // 100
        sale = (it.get("final_price") or 0) // 100
        if orig <= 0 or sale < 0:
            continue
        players = fetch_steam_players(aid)
        review = fetch_steam_review(aid)
        img = it.get("large_capsule_image") or it.get("header_image") or \
            f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{aid}/header.jpg"
        out.append({
            "id": f"steam-{aid}",
            "rank": rank,
            "store": "steam",
            "store_name": "스팀",
            "app_id": aid,
            "title": it.get("name"),
            "name": it.get("name"),
            "discount_percent": disc,
            "discount": disc,
            "original_krw": orig,
            "original_price": orig,
            "sale_krw": sale,
            "price": sale,
            "players_now": players,
            "review_desc": review["desc"],
            "review_total": review["total"],
            "review_percent": review["percent"],
            "endIso": None,
            "image": img,
            "url": f"https://store.steampowered.com/app/{aid}/",
        })
        rank += 1
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------
# Epic Games
# --------------------------------------------------------------------------
EPIC_GQL_URL = "https://store.epicgames.com/graphql"
EPIC_GQL_HEADERS = {
    "Content-Type": "application/json",
    "Origin": "https://store.epicgames.com",
    "Referer": "https://store.epicgames.com/ko/",
}
EPIC_PAGE_SIZE = 40   # searchStore가 한 번에 최대 40개까지만 돌려준다(100 요청해도 40)
EPIC_MAX_PAGES = 90   # 40개×90 = 3,600건 상한 (2026-12-31 기준 할인 본편 2,438건)
EPIC_GQL_QUERY = """query searchStoreQuery($country: String!, $locale: String, $keywords: String, $onSale: Boolean, $count: Int, $start: Int, $sortBy: String, $sortDir: String, $category: String) {
  Catalog { searchStore(country:$country, locale:$locale, keywords:$keywords, onSale:$onSale, count:$count, start:$start, sortBy:$sortBy, sortDir:$sortDir, category:$category) {
    paging { count total }
    elements { id title productSlug urlSlug offerType effectiveDate catalogNs { mappings { pageSlug pageType } } price(country:$country) { totalPrice { originalPrice discountPrice discount currencyCode } } promotions { promotionalOffers { promotionalOffers { startDate endDate discountSetting { discountPercentage } } } } keyImages { type url } }
  } }
}"""


def _epic_search(variables, retries=1):
    body = json.dumps({"query": EPIC_GQL_QUERY, "variables": variables}).encode("utf-8")
    _, raw, _ = _request(EPIC_GQL_URL, data=body, headers=EPIC_GQL_HEADERS, retries=retries)
    d = json.loads(raw.decode("utf-8", "replace"))
    if d.get("errors"):
        raise StoreError("GraphQL: " + str(d["errors"][0].get("message"))[:120])
    ss = ((d.get("data") or {}).get("Catalog") or {}).get("searchStore") or {}
    return ss.get("elements") or [], ss.get("paging") or {}


def _epic_slug(el):
    maps = (el.get("catalogNs") or {}).get("mappings") or []
    for m in maps:
        if m.get("pageType") == "productHome" and m.get("pageSlug"):
            return m["pageSlug"]
    for m in maps:
        if m.get("pageSlug"):
            return m["pageSlug"]
    return el.get("productSlug") or el.get("urlSlug") or ""


def _epic_end(el):
    now = datetime.now(timezone.utc)
    ends = []
    for po in (el.get("promotions") or {}).get("promotionalOffers") or []:
        for o in po.get("promotionalOffers") or []:
            s, e = o.get("startDate"), o.get("endDate")
            try:
                if s and e and datetime.fromisoformat(s.replace("Z", "+00:00")) <= now <= datetime.fromisoformat(e.replace("Z", "+00:00")):
                    ends.append(e)
            except Exception:
                pass
    return to_kst_iso(max(ends)) if ends else None


def _epic_image(el):
    img = ""
    for ki in el.get("keyImages") or []:
        if ki.get("type") in ("DieselStoreFrontWide", "OfferImageWide", "Thumbnail"):
            img = ki.get("url") or ""
            if ki.get("type") == "DieselStoreFrontWide":
                break
    return img


def fetch_epic_free():
    url = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions?locale=ko&country=KR&allowCountries=KR"
    data = get_json(url)
    elements = data.get("data", {}).get("Catalog", {}).get("searchStore", {}).get("elements", [])
    out = []
    for el in elements:
        promos = el.get("promotions") or {}
        offers = promos.get("promotionalOffers") or []
        if not offers:
            continue
        first_offer = (offers[0].get("promotionalOffers") or [{}])[0]
        disc = first_offer.get("discountSetting", {}).get("discountPercentage")
        if disc != 0:
            continue
        orig = (el.get("price", {}).get("totalPrice", {}).get("originalPrice") or 0)
        slug = el.get("productSlug") or (el.get("catalogNs", {}).get("mappings") or [{}])[0].get("pageSlug") or ""
        img = _epic_image(el)
        out.append({
            "id": f"epic-{el.get('id') or slug}",
            "store": "epic",
            "store_name": "에픽게임즈",
            "title": el.get("title"),
            "name": el.get("title"),
            "price": 0,
            "original_krw": orig,
            "original_price": orig,
            "discount": 100,
            "end_date": first_offer.get("endDate"),
            "endIso": to_kst_iso(first_offer.get("endDate")),
            "image": img,
            "url": f"https://store.epicgames.com/ko/p/{slug}" if slug else "https://store.epicgames.com/ko/free-games",
        })
    return out


def fetch_epic_deals(max_pages: int = EPIC_MAX_PAGES, page_size: int = EPIC_PAGE_SIZE):
    """에픽게임즈 할인 목록 전체 — 공식 GraphQL searchStore(onSale=true, 본편 games/edition/base)
    count/start 페이지네이션. paging.total까지 끝까지 넘긴다. 오류·차단 시 모은 것만 반환.
    """
    out, seen = [], set()
    meta = {"total": None, "pages_ok": 0, "error": None, "complete": False}
    start = 0
    for _ in range(max_pages):
        try:
            els, paging = _epic_search({
                "country": "KR", "locale": "ko", "onSale": True, "count": page_size, "start": start,
                "sortBy": "effectiveDate", "sortDir": "DESC", "category": "games/edition/base",
            }, retries=0)
        except Exception as e:
            meta["error"] = str(e)
            break
        if paging.get("total") is not None:
            meta["total"] = int(paging["total"])
        meta["pages_ok"] += 1
        for el in els:
            eid = el.get("id")
            if eid in seen:
                continue
            tp = ((el.get("price") or {}).get("totalPrice")) or {}
            orig = int(tp.get("originalPrice") or 0)
            disc_p = int(tp.get("discountPrice") or 0)
            if orig <= 0 or disc_p >= orig:
                continue
            pct = round((orig - disc_p) * 100 / orig)
            if pct <= 0:
                continue
            seen.add(eid)
            slug = _epic_slug(el)
            out.append({
                "id": f"epic-{eid}",
                "store": "epic",
                "store_name": "에픽게임즈",
                "title": el.get("title"),
                "name": el.get("title"),
                "price": disc_p,
                "original_price": orig,
                "discount": pct,
                "endIso": _epic_end(el),
                "slug": slug,
                "image": _epic_image(el),
                "url": f"https://store.epicgames.com/ko/p/{slug}" if slug else "https://store.epicgames.com/ko/",
            })
        if not els:
            meta["complete"] = True
            break
        start += len(els)
        if meta["total"] is not None and start >= meta["total"]:
            meta["complete"] = True
            break
    return out, meta


def fetch_epic_price_by_keyword(title):
    els, _ = _epic_search({"country": "KR", "locale": "ko", "keywords": title, "count": 10, "category": "games/edition/base"})
    norm = lambda s: re.sub(r"[^a-z0-9가-힣]", "", (s or "").lower())
    for el in els:
        if norm(el.get("title")) != norm(title):
            continue
        tp = ((el.get("price") or {}).get("totalPrice")) or {}
        orig = int(tp.get("originalPrice") or 0)
        disc_p = int(tp.get("discountPrice") or 0)
        pct = round((orig - disc_p) * 100 / orig) if orig else 0
        return {"price": disc_p, "original_price": orig, "discount": pct, "endIso": _epic_end(el)}
    return None


# --------------------------------------------------------------------------
# Nintendo eShop (KR)
# --------------------------------------------------------------------------
NINTENDO_PRICE_URL = "https://api.ec.nintendo.com/v1/price?country=KR&lang=ko&ids={ids}"
NINTENDO_STORE_SALE_URL = "https://store.nintendo.co.kr/digital/sale"

# 닌텐도 공식 hardwareCategory(닌텐도 한국 소프트웨어 API) → 앱 platforms 값
NINTENDO_HW_TO_PLATFORM = {
    "Nintendo Switch": "Switch",
    "Nintendo Switch 2": "Switch 2",
    "Nintendo Switch 2 Edition": "Switch 2",
}


def load_nintendo_hw():
    """nsuid → hardwareCategory 매핑(scripts/nintendo_kr_hw.json).
    www.nintendo.com/kr/api/software?sftab=all|download|package 의 hardwareCategory를 nsuid별로
    합집합한 파일이다(2026-12-31 전 페이지 수집). 파일이 없으면 빈 dict → 제목 추정으로만 분류한다."""
    for cand in (SCRIPT_DIR / "nintendo_kr_hw.json", ROOT / "scripts" / "nintendo_kr_hw.json"):
        if cand.exists():
            try:
                items = json.loads(cand.read_text(encoding="utf-8")).get("items") or {}
                return {str(k): str(v) for k, v in items.items() if v}
            except Exception:
                return {}
    return {}


def nintendo_platform_fields(nsuid, title, hw_map):
    """nsuid·제목 → (platforms, hardware_category, hardware_source).
    공식 API hardwareCategory가 있으면 그대로(nintendo_api),
    없으면 제목의 'Switch 2 Edition'/'Switch 2' 문구로만 추정(title_fallback).
    """
    hw = hw_map.get(str(nsuid))
    if hw in NINTENDO_HW_TO_PLATFORM:
        return [NINTENDO_HW_TO_PLATFORM[hw]], hw, "nintendo_api"
    t = str(title or "").lower()
    if "switch 2 edition" in t or "switch2 edition" in t:
        return ["Switch 2"], "Nintendo Switch 2 Edition", "title_fallback"
    if re.search(r"switch\s*2", t):
        return ["Switch 2"], "Nintendo Switch 2", "title_fallback"
    return ["Switch"], "Nintendo Switch", "title_fallback"


def load_nintendo_seed():
    items = []
    for cand in (SCRIPT_DIR / "nintendo_kr_ids.json", ROOT / "scripts" / "nintendo_kr_ids.json"):
        if cand.exists():
            try:
                items = json.loads(cand.read_text(encoding="utf-8")).get("items") or []
            except Exception:
                items = []
            break
    # catalog/nintendo.json(전체 카탈로그)에 있으나 시드에 없는 숫자 nsuid도 합집합으로 보강한다.
    # 2026-12-31: 카탈로그에만 있고 시드에 없던 할인 nsuid 154개가 빠지고 있었다.
    try:
        have = {str(it.get("id")) for it in items}
        added = []
        for cand in (ROOT / "catalog" / "nintendo.json", ROOT / "app-repo" / "catalog" / "nintendo.json"):
            if not cand.exists():
                continue
            for gi in (json.loads(cand.read_text(encoding="utf-8")).get("items") or []):
                ns = str(gi.get("id") or "").replace("nintendo-", "")
                if ns.isdigit() and ns not in have:
                    have.add(ns)
                    added.append({"id": ns, "name": gi.get("title")})
            break
        if added:
            items = list(items) + added
    except Exception:
        pass
    return items


def fetch_nintendo_deals():
    """한국 e숍 할인 목록.
    store.nintendo.co.kr 목록 페이지는 AWS WAF(JS 챌린지)로 차단되어 일반 HTTP에서 빈 응답(202)이 온다.
    그래서 (1) 목록 페이지를 한 번 시도해 차단 여부를 기록하고,
    (2) 브라우저로 수집해 둔 nsuid 시드(nintendo_kr_ids.json)로 공식 가격 API를 조회한다.
    """
    list_note = None
    try:
        status, body, _ = _request(NINTENDO_STORE_SALE_URL,
                                   headers={"Accept": "text/html,application/xhtml+xml,*/*"}, timeout=20)
        text = body.decode("utf-8", "replace")
        if status != 200 or "awswaf" in text.lower() or len(text) < 5000:
            raise StoreError(f"HTTP {status}, AWS WAF 봇 확인 페이지")
        # (여기까지 오는 일은 없지만) 목록 HTML에서 nsuid를 뽑을 수 있으면 시드보다 우선 사용
        found = list(dict.fromkeys(re.findall(r'store\.nintendo\.co\.kr/(\d{10,})', text)))
        if found:
            seed = [{"id": x, "name": None} for x in found]
            list_note = f"목록 HTML에서 nsuid {len(found)}개 추출"
    except StoreError as e:
        list_note = f"목록 페이지 차단(WAF): {e}"

    seed = load_nintendo_seed()
    if not seed:
        raise StoreError(list_note or "nsuid 시드 없음")
    hw_map = load_nintendo_hw()

    prices = {}
    ids = [it["id"] for it in seed]
    for i in range(0, len(ids), 50):
        d = get_json(NINTENDO_PRICE_URL.format(ids=",".join(ids[i:i + 50])))
        for p in d.get("prices") or []:
            prices[str(p.get("title_id"))] = p

    out = []
    for it in seed:
        p = prices.get(str(it["id"]))
        if not p or p.get("sales_status") in ("not_found", "sales_termination"):
            continue
        reg = int((p.get("regular_price") or {}).get("raw_value") or 0)
        dp = p.get("discount_price") or {}
        disc_val = int(dp.get("raw_value") or 0) if dp and dp.get("raw_value") is not None else None
        # 할인 중이 아닌 타이틀은 시드(4,500여 개)에 포함돼 있어도 할인 목록(deals)에는 넣지 않는다.
        if disc_val is None or reg <= 0:
            continue
        price = disc_val
        discount = round((reg - disc_val) * 100 / reg) if reg > 0 else 0
        end = to_kst_iso(dp.get("end_datetime"))
        title = it.get("name") or f"닌텐도 e숍 {it['id']}"
        platforms, hw_cat, hw_src = nintendo_platform_fields(it["id"], title, hw_map)
        out.append({
            "id": f"nintendo-{it['id']}",
            "store": "nintendo",
            "store_name": "닌텐도 e숍",
            "title": title,
            "name": it.get("name"),
            "price": price,
            "original_price": reg,
            "discount": discount,
            "endIso": end,
            "sales_status": p.get("sales_status"),
            # Switch 1 / Switch 2 / Switch 2 Edition 구분 — 공식 API hardwareCategory 우선, 없으면 제목 추정
            "platforms": platforms,
            "hardware_category": hw_cat,
            "hardware_source": hw_src,
            "image": "",
            "url": f"https://store.nintendo.co.kr/{it['id']}",
        })
    return out, list_note


# --------------------------------------------------------------------------
# PlayStation Store (KR)
# --------------------------------------------------------------------------
PS_GQL_URL = "https://web.np.playstation.com/api/graphql/v1/op"
PS_SALES_CATEGORY = "803cee19-e5a1-4d59-a463-0b6b2701bf7c"   # 스토어 '할인' 기획전 카테고리
# 2026-12-31: 기획전 카테고리(전체 194건)만으로는 할인 79건밖에 안 잡혔는데, 전체 게임 카테고리
# (PS5+PS4)를 끝까지 훑으면 실제 할인 상품이 3,366건이었다. 그래서 fetch_catalog.py와 같은 공식
# categoryGridRetrieve로 PS5 전체 + PS4 전체를 끝까지 넘겨 할인 상품(할인가<정가)을 모으고,
# 기획전 카테고리(DLC·번들 등 전체 게임 카테고리 밖의 할인)도 합집합으로 더한다.
PS_CATEGORIES = [
    ("PS5", "4cbf39e2-5749-4970-ba81-93a489e4570c"),
    ("PS4", "44d8bb20-653e-431e-8ad0-c0a365f68d2f"),
]
PS_PAGE_SIZE = 200
PS_MAX_PAGES_PER_CAT = 80   # PS5 7,049건(36페이지) + PS4 3,538건(18페이지)이면 끝
PS_SALES_MAX_PAGES = 5
PS_IMG_ROLES = ("GAMEHUB_COVER_ART", "PORTRAIT_BANNER", "FOUR_BY_THREE_BANNER", "EDITION_KEY_ART")
PS_GQL_HASH = "4ce7d410a4db2c8b635a48c1dcec375906ff63b19dadd87e073f8fd0c0481d35"
PS_HEADERS = {
    "content-type": "application/json",
    "origin": "https://store.playstation.com",
    "x-psn-store-locale-override": "ko-kr",
    "Accept": "application/json",
}


def _ps_grid(cat_id, offset, size=PS_PAGE_SIZE):
    """categoryGridRetrieve 한 페이지. 실패하면 StoreError."""
    variables = {
        "id": cat_id,
        "pageArgs": {"size": size, "offset": offset},
        "sortBy": None, "filterBy": [], "facetOptions": [],
    }
    ext = {"persistedQuery": {"version": 1, "sha256Hash": PS_GQL_HASH}}
    url = (PS_GQL_URL + "?operationName=categoryGridRetrieve&variables="
           + urllib.parse.quote(json.dumps(variables))
           + "&extensions=" + urllib.parse.quote(json.dumps(ext)))
    _, raw, _ = _request(url, headers=PS_HEADERS, timeout=40, retries=0)
    d = json.loads(raw.decode("utf-8", "replace"))
    if d.get("errors"):
        raise StoreError("GraphQL: " + str(d["errors"][0].get("message"))[:120])
    return (d.get("data") or {}).get("categoryGridRetrieve") or {}


def _ps_image(p):
    media = p.get("media") or []
    for role in PS_IMG_ROLES:
        for m in media:
            if m.get("type") == "IMAGE" and m.get("role") == role and m.get("url"):
                return m["url"]
    for m in media:
        if m.get("type") == "IMAGE" and m.get("url"):
            return m["url"]
    return ""


def _ps_deal_item(p):
    """categoryGridRetrieve 상품 → 기존 deals 항목 형식. 할인 중이 아니면 None."""
    pr = p.get("price") or {}
    base = krw(pr.get("basePrice"))
    disc_p = krw(pr.get("discountedPrice"))
    if not base or disc_p is None or disc_p >= base:
        return None
    pct = round((base - disc_p) * 100 / base)
    if pct <= 0:
        return None
    return {
        "id": f"ps-{p.get('id')}",
        "store": "playstation",
        "store_name": "플레이스테이션",
        "title": p.get("name"),
        "name": p.get("name"),
        "price": disc_p,
        "original_price": base,
        "discount": pct,
        "discount_text": pr.get("discountText"),
        "endIso": None,
        "platforms": p.get("platforms") or [],
        "image": _ps_image(p),
        "url": f"https://store.playstation.com/ko-kr/product/{p.get('id')}",
    }


def fetch_playstation_deals(max_pages_per_cat: int = PS_MAX_PAGES_PER_CAT, size: int = PS_PAGE_SIZE):
    """플레이스테이션 스토어 할인 전체 — 공식 GraphQL categoryGridRetrieve.
    PS5 전체 + PS4 전체 카테고리를 size/offset 페이지네이션(pageInfo.isLast까지)으로 끝까지
    훑어 할인 상품만 모으고, 할인 기획전 카테고리도 합친다(중복은 id로 제거).
    오류·차단 시 모은 것만 반환하고 meta에 중단 사유를 남긴다.
    """
    out, seen, visited = [], set(), set()
    meta = {"total": None, "pages_ok": 0, "error": None, "complete": False, "categories": {}}
    sources = [(label, cid, max_pages_per_cat) for label, cid in PS_CATEGORIES]
    sources.append(("SALE", PS_SALES_CATEGORY, PS_SALES_MAX_PAGES))
    for label, cid, mpages in sources:
        if meta["error"]:
            break
        offset = 0
        for _ in range(mpages):
            try:
                cat = _ps_grid(cid, offset, size)
            except Exception as e:
                meta["error"] = f"{label}: {e}"
                break
            products = cat.get("products") or []
            pi = cat.get("pageInfo") or {}
            meta["pages_ok"] += 1
            if pi.get("totalCount") is not None:
                meta["categories"][label] = int(pi["totalCount"])
            for p in products:
                pid = p.get("id")
                if not pid or pid in visited:
                    continue
                visited.add(pid)
                item = _ps_deal_item(p)
                if item is None or item["id"] in seen:
                    continue
                seen.add(item["id"])
                out.append(item)
            if pi.get("isLast") or not products:
                break
            offset += len(products)
            tc = pi.get("totalCount")
            if tc is not None and offset >= int(tc):
                break
    if meta["categories"]:
        meta["total"] = sum(v for v in meta["categories"].values() if v)
    meta["complete"] = bool(meta["error"] is None and len(meta["categories"]) == len(sources) and meta["pages_ok"] > 0)
    return out, meta


# --------------------------------------------------------------------------
# STOVE
# --------------------------------------------------------------------------
STOVE_SEARCH_URL = "https://api.onstove.com/store/v2.0/products/search"
STOVE_HEADERS = {
    "Origin": "https://store.onstove.com",
    "Referer": "https://store.onstove.com/ko/store/search?on_discount=true",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ko-KR,ko;q=0.9",
    # STOVE 스토어 웹 클라이언트가 보내는 필수 헤더. 이게 없으면 서버에서 코드 97999만 돌아온다.
    "X-Nation": "KR",
    "X-Timezone": "Asia/Seoul",
    "X-Utc-Offset": "540",
    "X-Lang": "ko",
    "X-Client-Lang": "ko-KR",
    "X-Device-Type": "PC",
}
STOVE_PAGE_SIZE = 100
STOVE_MAX_PAGES = 12


def _ms_to_kst_iso(ms):
    try:
        return to_kst_iso(datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat())
    except Exception:
        return None


def fetch_stove_deals(max_pages: int = STOVE_MAX_PAGES, page_size: int = STOVE_PAGE_SIZE):
    """STOVE 할인·무료 목록 전체(공식 검색 API, on_discount=true).
    페이지당 100개, 962건이면 10페이지. 응답은 value.contents[] + amount{KRW, discount_rate,
    original_price, sales_price, discount_period{end(ms)}}.
    """
    out = []
    page = 1
    total_pages = 1
    while page <= max_pages:
        params = {
            "q": "", "currency_code": "KRW", "page": page, "size": page_size,
            "direction": "SCORE", "on_discount": "true",
            "tag_aggregation_size": 0, "genre_aggregation_size": 0,
        }
        url = STOVE_SEARCH_URL + "?" + urllib.parse.urlencode(params)
        _, raw, _ = _request(url, headers=STOVE_HEADERS)
        d = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(d, dict) and d.get("code") not in (None, 0, 200):
            raise StoreError(f"검색 API 오류 코드 {d.get('code')}: {d.get('message')}")
        val = d.get("value") if isinstance(d, dict) else None
        if not isinstance(val, dict):
            raise StoreError("검색 API 응답 형식 미확인")
        items = val.get("contents") or []
        total_pages = int(val.get("total_pages") or 1)
        for it in items:
            amt = it.get("amount") or {}
            if amt.get("currency") not in (None, "KRW"):
                continue
            orig = krw(amt.get("original_price"))
            price = krw(amt.get("sales_price"))
            if price is None:
                price = orig
            pct = amt.get("discount_rate")
            if pct is None:
                pct = round((orig - price) * 100 / orig) if orig and price is not None else 0
            dp = amt.get("discount_period") or {}
            name = it.get("product_name") or it.get("name") or it.get("title")
            no = it.get("product_no") or it.get("id")
            out.append({
                "id": f"stove-{no}",
                "store": "stove",
                "store_name": "STOVE",
                "title": name,
                "name": name,
                "price": price,
                "original_price": orig,
                "discount": int(pct or 0),
                "endIso": _ms_to_kst_iso(dp.get("end")) if dp.get("end") else None,
                "product_type": it.get("product_type"),
                "image": it.get("title_image_rectangle") or it.get("title_image_square") or it.get("image") or "",
                "url": f"https://store.onstove.com/ko/games/{no}",
            })
        if not items or page >= total_pages:
            break
        page += 1
    return out


def fetch_stove_game(gameno):
    """STOVE 개별 게임 페이지(SSR HTML)에서 가격·할인율을 읽는다."""
    url = f"https://store.onstove.com/ko/games/{gameno}"
    text = get_text(url, headers={"Accept": "text/html,application/xhtml+xml,*/*"})
    og = ""
    m = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', text)
    if m:
        og = m.group(1)
    discount = 0
    m = re.search(r'(\d+)\s*%\s*특가', og)
    if m:
        discount = int(m.group(1))
    free = bool(re.search(r'"offers"\s*:\s*\{[^}]*"price"\s*:\s*0\b', text)) or bool(re.search(r'>\s*무료\s*<', text))
    prices = [p for p in (krw(x) for x in re.findall(r'₩\s?([\d,]+)', text)) if p]
    if free or discount >= 100:
        price = 0
    else:
        price = min(prices) if prices else None
    original = max(prices) if prices else None
    return {"price": price, "original_price": original, "discount": discount, "endIso": None}


# --------------------------------------------------------------------------
# 스토어별 수집 래퍼 (병렬 실행용 — 스토어마다 호스트가 달라 서로 기다리지 않는다)
# --------------------------------------------------------------------------
def _collect_steam():
    try:
        deals, meta = fetch_steam_deals()
        if not deals:
            raise StoreError(meta.get("error") or "검색 결과 없음")
        total = meta.get("total_count")
        detail = f"공식 스토어 검색(specials=1, cc=kr, 인기순, {STEAM_PAGE_SIZE}개×{meta['pages_ok']}페이지)"
        if total is not None:
            detail += f" · 할인 전체 {total}건 중 {len(deals)}건 수집"
            if not meta.get("complete"):
                detail += " (상한/차단으로 부분 수집)"
        if meta.get("error"):
            detail += f" · 중단 사유: {meta['error']}"
        return deals, {"ok": True, "count": len(deals), "total": total,
                       "complete": bool(meta.get("complete")), "detail": detail}
    except Exception as e:
        try:
            deals = fetch_steam_featured(15)
            return deals, {"ok": bool(deals), "count": len(deals),
                           "detail": f"검색 API 실패({e}) → featuredcategories 특가·베스트셀러 대체"}
        except Exception as e2:
            return [], {"ok": False, "count": 0, "error": f"검색 API: {e} / 대체: {e2}"}


def _collect_epic():
    free_games, epic_deals = [], []
    free_err = deals_err = None
    meta = {}
    try:
        free_games = fetch_epic_free()
    except Exception as e:
        free_err = str(e)
    try:
        epic_deals, meta = fetch_epic_deals()
    except Exception as e:
        deals_err = str(e)
    detail = "freeGamesPromotions(무료) + 공식 GraphQL searchStore(onSale, 본편 games/edition/base, 전체 페이지)"
    if meta.get("total") is not None:
        detail += f" · 할인 전체 {meta['total']}건 중 {len(epic_deals)}건 수집"
        if not meta.get("complete"):
            detail += " (상한/차단으로 부분 수집)"
    if meta.get("error"):
        detail += f" · 중단 사유: {meta['error']}"
    status = {
        "ok": free_err is None or deals_err is None,
        "count": len(free_games) + len(epic_deals),
        "free": len(free_games), "deals": len(epic_deals),
        "total": meta.get("total"), "complete": bool(meta.get("complete")),
        "detail": detail,
        "error": "; ".join(x for x in [free_err, deals_err] if x) or None,
    }
    return free_games, epic_deals, status


def _collect_nintendo():
    try:
        deals, note = fetch_nintendo_deals()
        seed_n = len(load_nintendo_seed())
        hw_cats = Counter(d.get("hardware_category") for d in deals)
        hw_srcs = Counter(d.get("hardware_source") for d in deals)
        plat = Counter((d.get("platforms") or ["?"])[0] for d in deals)
        detail = (f"공식 가격 API(api.ec.nintendo.com/v1/price?country=KR) nsuid 시드 {seed_n}개 중 할인 {len(deals)}개"
                  + (f" · {note}" if note else "")
                  + f" · 구분: Switch {plat.get('Switch', 0)} / Switch 2 {plat.get('Switch 2', 0)}"
                  + f" (Switch 2 Edition {hw_cats.get('Nintendo Switch 2 Edition', 0)})·"
                  + f" 공식 API hardwareCategory {hw_srcs.get('nintendo_api', 0)} / 제목 추정 {hw_srcs.get('title_fallback', 0)}")
        status = {
            "ok": bool(deals), "count": len(deals),
            "detail": detail,
            "hardware": {
                "official": hw_srcs.get("nintendo_api", 0),
                "title_fallback": hw_srcs.get("title_fallback", 0),
                "switch": hw_cats.get("Nintendo Switch", 0),
                "switch2": hw_cats.get("Nintendo Switch 2", 0),
                "switch2_edition": hw_cats.get("Nintendo Switch 2 Edition", 0),
            },
        }
        return deals, status
    except Exception as e:
        return [], {"ok": False, "count": 0, "error": str(e)}


def _collect_playstation():
    try:
        deals, meta = fetch_playstation_deals()
        cats = meta.get("categories") or {}
        detail = (f"공식 GraphQL categoryGridRetrieve(PS5 전체 {cats.get('PS5', '?')} + PS4 전체 {cats.get('PS4', '?')} "
                  f"+ 할인 기획전 {cats.get('SALE', '?')}, {PS_PAGE_SIZE}개×{meta.get('pages_ok', 0)}페이지) · "
                  f"카테고리 전체 {meta['total']}건 중 할인 {len(deals)}건" if meta.get("total") is not None else
                  f"공식 GraphQL categoryGridRetrieve({PS_PAGE_SIZE}개×{meta.get('pages_ok', 0)}페이지) · 할인 {len(deals)}건")
        if meta.get("total") is not None and not meta.get("complete"):
            detail += " (상한/차단으로 부분 수집)"
        if meta.get("error"):
            detail += f" · 중단 사유: {meta['error']}"
        return deals, {"ok": bool(deals), "count": len(deals), "total": meta.get("total"),
                       "complete": bool(meta.get("complete")), "detail": detail}
    except Exception as e:
        return [], {"ok": False, "count": 0, "error": str(e)}


def _collect_stove():
    try:
        deals = fetch_stove_deals()
        return deals, {"ok": bool(deals), "count": len(deals),
                       "detail": f"공식 검색 API(on_discount=true, size={STOVE_PAGE_SIZE}, 전체 페이지 수집)"}, None
    except Exception as e:
        return [], {"ok": False, "count": 0, "error": str(e)}, str(e)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="게임레이더 가격 수집기")
    parser.add_argument("--out-dir", default=None, help="출력 폴더 (기본: 저장소 루트)")
    args = parser.parse_args()
    out_dir = Path(args.out_dir).resolve() if args.out_dir else ROOT
    out_dir.mkdir(parents=True, exist_ok=True)

    now = datetime.now(KST)
    now_iso = now.isoformat(timespec="seconds")
    today = now.strftime("%Y-%m-%d")

    status = {}
    free_games, steam_deals, epic_deals, nintendo_deals, ps_deals, stove_deals = [], [], [], [], [], []

    # 5개 스토어는 호스트가 서로 달라 병렬로 수집한다(호스트별 요청 간격은 _request가 잠금으로 보장).
    # 닌텐도(약 91요청×1초)가 가장 길어 전체 벽시계 시간은 대략 그 수준에서 결정된다.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=5) as pool:
        fut_steam = pool.submit(_collect_steam)
        fut_epic = pool.submit(_collect_epic)
        fut_nintendo = pool.submit(_collect_nintendo)
        fut_ps = pool.submit(_collect_playstation)
        fut_stove = pool.submit(_collect_stove)
        steam_deals, status["steam"] = fut_steam.result()
        free_games, epic_deals, status["epic"] = fut_epic.result()
        nintendo_deals, status["nintendo"] = fut_nintendo.result()
        ps_deals, status["playstation"] = fut_ps.result()
        stove_deals, status["stove"], stove_list_error = fut_stove.result()

    stove_by_no = {}
    for it in stove_deals:
        no = str(it.get("id", "")).replace("stove-", "")
        if no:
            stove_by_no[no] = it

    # --- 오늘 날짜 가격 스냅샷 ---
    snapshots = {}
    catalog = load_app_catalog(ROOT) or load_app_catalog(out_dir)
    app_steam_ids = {}
    app_epic_slugs = {}
    app_stove_nos = {}
    stove_page_ok = stove_page_fail = 0
    for blk in catalog:
        gid, store, title = blk["id"], blk["store"], blk["title"]
        if blk.get("steam_app_id"):
            app_steam_ids[blk["steam_app_id"]] = gid
        if blk.get("epic_slug"):
            app_epic_slugs[blk["epic_slug"]] = gid
        if blk.get("stove_gameno"):
            app_stove_nos[str(blk["stove_gameno"])] = gid
        snap = None
        if store == "steam" and blk.get("steam_app_id"):
            try:
                snap = fetch_steam_price(blk["steam_app_id"])
            except Exception:
                snap = None
        elif store == "epic":
            try:
                snap = fetch_epic_price_by_keyword(title)
            except Exception:
                snap = None
            if snap is None:
                for g in free_games:
                    slug = blk.get("epic_slug") or ""
                    if slug and slug in (g.get("url") or ""):
                        snap = {"price": 0,
                                "original_price": blk["embedded_original"] or g.get("original_krw") or 0,
                                "discount": 100}
                        break
        elif store == "stove" and blk.get("stove_gameno"):
            hit = stove_by_no.get(str(blk["stove_gameno"]))
            if hit:
                snap = {"price": hit.get("price"), "original_price": hit.get("original_price"),
                        "discount": hit.get("discount"), "endIso": hit.get("endIso")}
            else:
                try:
                    snap = fetch_stove_game(blk["stove_gameno"])
                    stove_page_ok += 1
                except Exception:
                    snap = None
                    stove_page_fail += 1
        if snap is None:
            snap = embedded_snap(blk)
        if snap.get("price") is None:
            snap["price"] = 0
        if not snap.get("original_price"):
            snap["original_price"] = blk["embedded_original"] or 0
        snapshots[gid] = {
            "date": today, "price": int(snap["price"]), "discount": int(snap.get("discount") or 0),
            "original_price": int(snap.get("original_price") or 0), "name": title, "store": store,
        }

    def add_snap(gid, item, store):
        if not gid or gid in snapshots:
            return
        price = item.get("price")
        if price is None:
            return
        snapshots[gid] = {
            "date": today, "price": int(price), "discount": int(item.get("discount") or 0),
            "original_price": int(item.get("original_price") or 0),
            "name": item.get("name") or item.get("title"), "store": store,
        }

    for it in steam_deals:
        gid = app_steam_ids.get(it.get("app_id"), it.get("id"))
        add_snap(gid, it, "steam")
    for it in epic_deals:
        slug = it.get("slug") or ""
        mapped = next((aid for es, aid in app_epic_slugs.items() if es and es in slug), None)
        add_snap(mapped or it.get("id"), it, "epic")
    for it in free_games:
        slug = (it.get("url") or "").split("/p/")[-1]
        mapped = next((aid for es, aid in app_epic_slugs.items() if es and es in slug), None)
        add_snap(mapped or it.get("id"), it, "epic")
    for it in nintendo_deals:
        add_snap(it.get("id"), it, "nintendo")
    for it in ps_deals:
        add_snap(it.get("id"), it, "playstation")
    for it in stove_deals:
        no = str(it.get("id", "")).replace("stove-", "")
        add_snap(app_stove_nos.get(no, it.get("id")), it, "stove")

    if stove_list_error is not None:
        status["stove_detail"] = {"ok": stove_page_ok > 0, "app_pages_ok": stove_page_ok,
                                  "app_pages_failed": stove_page_fail,
                                  "detail": "목록 API 실패 → 앱에 등록된 STOVE 게임 개별 페이지 파싱으로 대체"
                                            if stove_page_ok else "목록 API·개별 페이지 모두 실패"}

    # --- price-history.json 갱신 ---
    history_path = out_dir / "price-history.json"
    hist = {}
    if history_path.exists():
        try:
            hist = json.loads(history_path.read_text(encoding="utf-8"))
        except Exception:
            hist = {}
    hist["starts_from"] = HISTORY_STARTS_FROM
    hist["updated_at"] = now_iso
    hist["note"] = ("2027-01-01(Asia/Seoul) 자정부터 자체 수집한 가격만 기록합니다. 과거 이력은 채우지 않습니다. "
                    "용량 절약을 위해 직전 기록과 price·discount가 달라진 날만 새 스냅샷을 추가합니다(첫 수집은 항상 추가).")
    games = hist.get("games") if isinstance(hist.get("games"), dict) else {}
    history_changed = history_unchanged = 0
    for gid, snap in snapshots.items():
        rows = list(games.get(gid) or [])
        last = rows[-1] if rows else None
        if last is None:
            # 첫 수집은 무조건 기록
            rows.append(snap)
            history_changed += 1
        elif last.get("price") != snap["price"] or last.get("discount") != snap["discount"]:
            # 직전 기록과 가격·할인율이 바뀐 날만 새 스냅샷 추가(같은 날 재실행이면 오늘 행만 교체)
            if last.get("date") == today:
                rows[-1] = snap
            else:
                rows.append(snap)
            history_changed += 1
        else:
            # 가격 그대로 → 새 이력 남기지 않음(용량 절약)
            history_unchanged += 1
        games[gid] = rows
    hist["games"] = dict(sorted(games.items()))
    history_path.write_text(json.dumps(hist, ensure_ascii=False, indent=2), encoding="utf-8")

    # --- deals.json ---
    payload = {
        "updated_at": now_iso,
        "history_starts_from": HISTORY_STARTS_FROM,
        "free_games": free_games,
        "steam_deals": steam_deals,
        "epic_deals": epic_deals,
        "nintendo_deals": nintendo_deals,
        "playstation_deals": ps_deals,
        "stove_deals": stove_deals,
        "source_status": status,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    (out_dir / "deals.json").write_text(text, encoding="utf-8")
    if (out_dir / "www").is_dir():
        (out_dir / "www" / "deals.json").write_text(text, encoding="utf-8")
    if (out_dir / "latest_deals.json").exists():
        (out_dir / "latest_deals.json").write_text(text, encoding="utf-8")

    # --- 콘솔 요약 ---
    print(f"OK date={today} updated={now_iso} history_games={len(hist['games'])} today_snapshots={len(snapshots)} history_changed={history_changed} history_unchanged={history_unchanged}")
    for store in ("steam", "epic", "nintendo", "playstation", "stove"):
        s = status.get(store) or {}
        if s.get("ok"):
            print(f"  [{store}] OK count={s.get('count')} · {s.get('detail')}")
        else:
            print(f"  [{store}] FAIL {s.get('error') or s.get('detail') or ''}")
    if "stove_detail" in status:
        print(f"  [stove 개별 페이지] ok={stove_page_ok} fail={stove_page_fail}")
    print(f"  wrote {out_dir / 'deals.json'}")
    print(f"  wrote {history_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
