#!/usr/bin/env python3
"""게임레이더 '전체 게임' 카탈로그 수집기 (한국 KRW) — 5개 스토어별 분리 JSON.

할인 중인 게임만 담는 deals.json과 별개로, 할인하지 않는 정가 게임까지 포함한
스토어별 전체 카탈로그를 catalog/ 폴더에 가벼운 JSON으로 저장한다.

  catalog/nintendo.json   닌텐도 e숍 공식 카탈로그 API 전체 + 공식 가격 API
  catalog/stove.json      STOVE 검색 API 전체(on_discount 없음)
  catalog/epic.json       Epic 공식 GraphQL searchStore 전체 본편(onSale 없음)
  catalog/playstation.json PlayStation Store 공식 GraphQL 전체(PS5+PS4 카테고리)
  catalog/steam_top.json  Steam 공식 검색 인기순(topsellers) 상위
  catalog/index.json      5개 스토어별 요약 메타데이터

각 항목은 최소 필드만 담는다: id, store, title, price(원, 무료=0, 미상=null),
original_price, discount(%), url, image, rank. 설명문·스크린샷 배열은 넣지 않는다.

요청 간격은 호스트별로 지키며(0.6~1.1초), 평범한 브라우저 User-Agent를 쓴다.
차단(403/429)이나 오류가 나면 그 스토어는 모은 것까지만 저장하고 complete=false로 정직하게 기록한다.
기존 deals.json·price-history.json·fetch_deals.py는 건드리지 않는다.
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
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path

KST = timezone(timedelta(hours=9))

# 평범한 브라우저 User-Agent
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Accept-Encoding": "identity",
}

# 호스트별 최소 요청 간격(초) — 0.4~1.2초 범위
MIN_INTERVAL = {
    "www.nintendo.com": 0.6,
    "api.ec.nintendo.com": 0.8,
    "api.onstove.com": 1.0,
    "store.epicgames.com": 0.8,
    "web.np.playstation.com": 1.0,
    "store.steampowered.com": 1.2,
}
_last_request = {}
_host_locks = {}
_host_locks_guard = threading.Lock()


def _host_lock(host):
    with _host_locks_guard:
        lk = _host_locks.get(host)
        if lk is None:
            lk = _host_locks[host] = threading.Lock()
        return lk


class StoreError(Exception):
    pass


SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent if SCRIPT_DIR.name == "scripts" else SCRIPT_DIR

STORE_FILES = {
    "nintendo": "nintendo.json",
    "stove": "stove.json",
    "epic": "epic.json",
    "playstation": "ps.json",
    "steam": "steam_top.json",
}
STORE_NAMES = {
    "nintendo": "닌텐도 e숍",
    "stove": "STOVE",
    "epic": "에픽게임즈",
    "playstation": "플레이스테이션",
    "steam": "스팀",
}


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------
def _request(url, data=None, headers=None, timeout=25, retries=1):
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
        err = None
        for attempt in range(retries + 1):
            _last_request[host] = time.monotonic()
            try:
                req = urllib.request.Request(url, data=data, headers=h)
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return r.status, r.read(), r.headers.get("Content-Type", "")
            except urllib.error.HTTPError as e:
                err = StoreError(f"HTTP {e.code}")
                if e.code in (403, 429) or attempt >= retries:
                    raise err
            except Exception as e:  # timeout, URLError, ...
                err = StoreError(f"{type(e).__name__}: {e}")
                if attempt >= retries:
                    raise err
            time.sleep(2.0)
    raise err or StoreError("request failed")


def get_json(url, headers=None, timeout=20, data=None):
    _, body, _ = _request(url, data=data, headers=headers, timeout=timeout)
    return json.loads(body.decode("utf-8", "replace"))


def krw(text):
    """'19,800원' / '₩ 19,800' / 19800 → int. 숫자가 없으면 None."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return int(text)
    digits = re.sub(r"[^\d]", "", str(text))
    return int(digits) if digits else None


def _to_int(v):
    if v is None:
        return None
    try:
        return int(float(v))
    except Exception:
        return None


def mk_item(gid, store, title, price, original_price, discount, url, image, rank):
    """카탈로그 최소 필드 항목."""
    return {
        "id": gid,
        "store": store,
        "title": (title or "").strip(),
        "price": price,
        "original_price": original_price,
        "discount": discount,
        "url": url,
        "image": image or "",
        "rank": rank,
    }


# --------------------------------------------------------------------------
# Nintendo eShop (KR) — 공식 카탈로그 API + 가격 API
# --------------------------------------------------------------------------
NINTENDO_SOFT_URL = "https://www.nintendo.com/kr/api/software?sftab=all&size=24&spage={page}"
NINTENDO_PRICE_URL = "https://api.ec.nintendo.com/v1/price?country=KR&lang=ko&ids={ids}"
NINTENDO_PRICE_BATCH = 50
NINTENDO_MAX_PAGES = 420


def _nintendo_price_fields(p):
    """가격 API 응답 1건 → (price, original_price, discount). 판매종료/미발견은 모두 None."""
    if not p:
        return None, None, None
    if p.get("sales_status") in ("not_found", "sales_termination"):
        return None, None, None
    reg = _to_int((p.get("regular_price") or {}).get("raw_value"))
    dp = p.get("discount_price") or {}
    dv = _to_int(dp.get("raw_value"))
    if reg and dv is not None and dv < reg:
        return dv, reg, round((reg - dv) * 100 / reg)
    if reg:
        return reg, reg, 0
    if dv is not None:
        return dv, None, 0
    return None, None, None


def _fetch_nintendo_prices(ids):
    prices, ok, fail = {}, 0, 0
    for i in range(0, len(ids), NINTENDO_PRICE_BATCH):
        chunk = ids[i:i + NINTENDO_PRICE_BATCH]
        try:
            d = get_json(NINTENDO_PRICE_URL.format(ids=",".join(chunk)),
                         headers={"Accept": "application/json"})
        except Exception:
            fail += 1
            continue
        for p in d.get("prices") or []:
            prices[str(p.get("title_id"))] = p
        ok += 1
    return prices, ok, fail


def _nintendo_url(nsuid_real, custom, nsuid):
    if nsuid_real:
        return f"https://store.nintendo.co.kr/{nsuid}"
    c = (custom or "").strip()
    if c.startswith("http"):
        return c
    if c.startswith("/"):
        return "https://www.nintendo.com" + c
    return ""


def fetch_nintendo_catalog():
    t0 = time.time()
    raw, seen = [], set()
    total, pages_ok, err = None, 0, None
    rows_total = 0
    reached_end = False
    page = 1
    while page <= NINTENDO_MAX_PAGES:
        try:
            d = get_json(NINTENDO_SOFT_URL.format(page=page), headers={"Accept": "application/json"})
        except Exception as e:
            err = str(e)
            break
        if isinstance(d, dict) and d.get("code") not in (None, 0):
            err = f"API code {d.get('code')}: {d.get('message')}"
            break
        if total is None:
            total = _to_int(d.get("total"))
        its = d.get("items") or []
        pages_ok += 1
        rows_total += len(its)
        for it in its:
            sysid = ((it.get("sys") or {}).get("id")) or ""
            key = sysid or f"{it.get('nsuid')}|{it.get('title')}"
            if key in seen:
                continue
            seen.add(key)
            raw.append(it)
        if not its:
            reached_end = True
            break
        if total is not None and rows_total >= total:
            reached_end = True
            break
        page += 1
    if pages_ok >= NINTENDO_MAX_PAGES:
        reached_end = True
    complete_list = bool(reached_end and not err)
    dup_rows = rows_total - len(raw)

    # 가격 API: 실제 nsuid(14자리)가 있는 항목 전부 + 저장소 시드(scripts/nintendo_kr_ids.json)에만 있는 항목
    real_ids = []
    for it in raw:
        ns = str(it.get("nsuid") or "")
        if ns.isdigit() and len(ns) >= 10 and ns not in real_ids:
            real_ids.append(ns)
    seed = []
    for cand in (SCRIPT_DIR / "nintendo_kr_ids.json", ROOT / "scripts" / "nintendo_kr_ids.json",
                 ROOT / "nintendo_kr_ids.json"):
        if cand.exists():
            try:
                seed = json.loads(cand.read_text(encoding="utf-8")).get("items") or []
            except Exception:
                seed = []
            break
    real_set = set(real_ids)
    seed_extra = [s for s in seed if str(s.get("id")) and str(s.get("id")) not in real_set]
    price_ids = real_ids + [str(s.get("id")) for s in seed_extra if str(s.get("id")).isdigit()]

    prices, batches_ok, batches_fail = _fetch_nintendo_prices(price_ids)

    items, seen_item = [], set()
    no_price = 0
    for it in raw:
        ns = str(it.get("nsuid") or "")
        real = ns.isdigit() and len(ns) >= 10
        p = prices.get(ns) if real else None
        price, orig, disc = _nintendo_price_fields(p)
        if price is None:
            no_price += 1
        sysid = ((it.get("sys") or {}).get("id")) or ""
        gid = f"nintendo-{ns}" if real else f"nintendo-{sysid or (ns + '-' + str(len(items)))}"
        if gid in seen_item:
            continue
        seen_item.add(gid)
        img = (it.get("imageHero") or {}).get("url") or ""
        items.append(mk_item(gid, "nintendo", it.get("title"), price, orig, disc,
                             _nintendo_url(real, it.get("pageLinkCustom"), ns), img, len(items) + 1))

    extra_added = 0
    for s in seed_extra:
        sid = str(s.get("id") or "")
        if not sid.isdigit():
            continue
        p = prices.get(sid)
        price, orig, disc = _nintendo_price_fields(p)
        if price is None:
            continue
        gid = f"nintendo-{sid}"
        if gid in seen_item:
            continue
        seen_item.add(gid)
        extra_added += 1
        items.append(mk_item(gid, "nintendo", s.get("name") or f"닌텐도 e숍 {sid}", price, orig, disc,
                             f"https://store.nintendo.co.kr/{sid}", "", len(items) + 1))

    complete = complete_list and batches_fail == 0
    note = (f"공식 카탈로그 API(www.nintendo.com/kr/api/software?sftab=all, 24개×{pages_ok}페이지) "
            f"보고 {total}행 · 받은 행 {rows_total}개 중 페이지 경계 중복 {dup_rows}행 제거 → 고유 {len(raw)}개 "
            f"+ 시드(scripts/nintendo_kr_ids.json) 전용 보충 {extra_added}개 = {len(items)}개. "
            f"가격은 공식 가격 API(api.ec.nintendo.com/v1/price, 50개씩 {batches_ok}배치 성공/{batches_fail}실패). "
            f"가격 미상 {no_price}건(미출시·패키지 전용·판매종료 등)은 price=null.")
    if err:
        note += f" 중단 사유: {err}"
    meta = {"count": len(items), "total_reported": total, "complete": bool(complete),
            "note": note, "pages_ok": pages_ok, "error": err, "elapsed_sec": round(time.time() - t0, 1),
            "price_batches_ok": batches_ok, "price_batches_failed": batches_fail,
            "no_price": no_price, "seed_added": extra_added}
    return items, meta


# --------------------------------------------------------------------------
# STOVE — 공식 검색 API 전체(할인 필터 없음)
# --------------------------------------------------------------------------
STOVE_SEARCH_URL = "https://api.onstove.com/store/v2.0/products/search"
STOVE_HEADERS = {
    "Origin": "https://store.onstove.com",
    "Referer": "https://store.onstove.com/ko/store/search",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ko-KR,ko;q=0.9",
    # STOVE 스토어 웹 클라이언트가 보내는 필수 헤더(없으면 코드 97999)
    "X-Nation": "KR",
    "X-Timezone": "Asia/Seoul",
    "X-Utc-Offset": "540",
    "X-Lang": "ko",
    "X-Client-Lang": "ko-KR",
    "X-Device-Type": "PC",
}
STOVE_PAGE_SIZE = 100
STOVE_MAX_PAGES = 200


def fetch_stove_catalog():
    t0 = time.time()
    items, seen = [], set()
    total, total_pages, pages_ok, err = None, None, 0, None
    page = 1
    no_price = 0
    dup = skipped = 0
    while page <= STOVE_MAX_PAGES:
        params = {
            "q": "", "currency_code": "KRW", "page": page, "size": STOVE_PAGE_SIZE,
            "direction": "SCORE", "tag_aggregation_size": 0, "genre_aggregation_size": 0,
        }
        url = STOVE_SEARCH_URL + "?" + urllib.parse.urlencode(params)
        try:
            d = get_json(url, headers=STOVE_HEADERS, timeout=25)
        except Exception as e:
            err = str(e)
            break
        if isinstance(d, dict) and d.get("code") not in (None, 0, 200):
            err = f"검색 API 오류 코드 {d.get('code')}: {d.get('message')}"
            break
        val = d.get("value") if isinstance(d, dict) else None
        if not isinstance(val, dict):
            err = "검색 API 응답 형식 미확인"
            break
        cs = val.get("contents") or []
        total = _to_int(val.get("total_elements")) or total
        total_pages = _to_int(val.get("total_pages")) or total_pages
        pages_ok += 1
        for it in cs:
            amount = it.get("amount") or {}
            prod_no, game_no = it.get("product_no"), it.get("game_no")
            no = prod_no if prod_no not in (None, "") else game_no
            if no in (None, ""):
                skipped += 1
                continue
            gid = f"stove-{no}"
            if gid in seen:
                dup += 1
                continue
            seen.add(gid)
            title = it.get("product_name") or it.get("name") or it.get("title")
            img = (it.get("title_image_rectangle") or it.get("title_image_square")
                   or it.get("thumbnail") or it.get("gnb_image") or "")
            if amount:
                orig = krw(amount.get("original_price"))
                price = krw(amount.get("sales_price"))
                if price is None:
                    price = orig
                rate = amount.get("discount_rate")
                rate = _to_int(rate)
                if rate is None:
                    rate = round((orig - price) * 100 / orig) if orig and price is not None and orig > price else 0
                disc = int(rate or 0)
                if disc <= 0 or orig is None or orig < price:
                    orig = price
                    disc = 0
            else:
                # STOVE 플랫폼 게임(PC 스토어 판매 상품 아님, 가격 항목 없음) → 가격 미상
                price, orig, disc = None, None, None
                no_price += 1
            items.append(mk_item(gid, "stove", title, price, orig, disc,
                                 f"https://store.onstove.com/ko/games/{no}", img, len(items) + 1))
        if not cs or (total_pages is not None and page >= total_pages):
            break
        page += 1
    complete = bool(err is None and total_pages is not None and page >= total_pages)
    note = (f"STOVE 공식 검색 API(api.onstove.com/store/v2.0/products/search, on_discount 없이 전체, "
            f"100개×{pages_ok}페이지) 보고 {total}건 · 수집 {len(items)}건"
            + (f"(중복 {dup}건·식별자 없음 {skipped}건 제외)" if (dup or skipped) else "") + ". "
            f"가격 항목이 없는 STOVE 플랫폼 무료 게임 {no_price}건은 price=null.")
    if err:
        note += f" 중단 사유: {err}"
    meta = {"count": len(items), "total_reported": total, "complete": complete,
            "note": note, "pages_ok": pages_ok, "error": err, "elapsed_sec": round(time.time() - t0, 1),
            "no_price": no_price}
    return items, meta


# --------------------------------------------------------------------------
# Epic Games — 공식 GraphQL searchStore 전체 본편(onSale 없음)
# --------------------------------------------------------------------------
EPIC_GQL_URL = "https://store.epicgames.com/graphql"
EPIC_GQL_HEADERS = {
    "Content-Type": "application/json",
    "Origin": "https://store.epicgames.com",
    "Referer": "https://store.epicgames.com/ko/",
}
EPIC_PAGE_SIZE = 40
EPIC_GQL_QUERY = """query searchStoreQuery($country: String!, $locale: String, $keywords: String, $onSale: Boolean, $count: Int, $start: Int, $sortBy: String, $sortDir: String, $category: String) {
  Catalog { searchStore(country:$country, locale:$locale, keywords:$keywords, onSale:$onSale, count:$count, start:$start, sortBy:$sortBy, sortDir:$sortDir, category:$category) {
    paging { count total }
    elements { id title productSlug urlSlug offerType effectiveDate catalogNs { mappings { pageSlug pageType } } price(country:$country) { totalPrice { originalPrice discountPrice discount currencyCode } } keyImages { type url } }
  } }
}"""
# catalogNs{mappings}를 빼고 조회하는 대체 질의 — 매핑 정보가 404로 깨지는 항목이 포함된 페이지용
EPIC_GQL_QUERY_SIMPLE = """query searchStoreQuery($country: String!, $locale: String, $keywords: String, $onSale: Boolean, $count: Int, $start: Int, $sortBy: String, $sortDir: String, $category: String) {
  Catalog { searchStore(country:$country, locale:$locale, keywords:$keywords, onSale:$onSale, count:$count, start:$start, sortBy:$sortBy, sortDir:$sortDir, category:$category) {
    paging { count total }
    elements { id title productSlug urlSlug offerType effectiveDate price(country:$country) { totalPrice { originalPrice discountPrice discount currencyCode } } keyImages { type url } }
  } }
}"""


def _epic_search(variables, retries=1, simple=False):
    body = json.dumps({"query": EPIC_GQL_QUERY_SIMPLE if simple else EPIC_GQL_QUERY,
                       "variables": variables}).encode("utf-8")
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


def _epic_image(el):
    imgs = el.get("keyImages") or []
    for want in ("DieselStoreFrontWide", "OfferImageWide", "Thumbnail"):
        for ki in imgs:
            if ki.get("type") == want and ki.get("url"):
                return ki["url"]
    return imgs[0].get("url") if imgs else ""


def fetch_epic_catalog(max_pages=400):
    t0 = time.time()
    items, seen = [], set()
    total, pages_ok, err, start = None, 0, None, 0
    no_price = 0
    non_krw = 0
    dup = 0
    fallback_pages = 0
    for _ in range(max_pages):
        # 주의: onSale: False를 넘기면 '할인 안 하는 게임만'으로 걸러져 할인 중인 게임이 빠진다.
        # 필터를 아예 걸지 않으려면 onSale 변수를 빼거나 null로 넘긴다.
        variables = {
            "country": "KR", "locale": "ko", "count": EPIC_PAGE_SIZE,
            "start": start, "sortBy": "effectiveDate", "sortDir": "DESC",
            "category": "games/edition/base",
        }
        try:
            els, paging = _epic_search(variables, retries=0)
        except Exception as e:
            # 매핑(catalogNs) 404로 페이지가 통째로 실패하면 매핑 없이 재조회(URL은 urlSlug 기준)
            if "mappings" in str(e) or "CatalogNamespace" in str(e):
                try:
                    els, paging = _epic_search(variables, retries=0, simple=True)
                    fallback_pages += 1
                except Exception as e2:
                    err = f"{e} / 대체 질의도 실패: {e2}"
                    break
            else:
                err = str(e)
                break
        if paging.get("total") is not None:
            total = _to_int(paging.get("total"))
        pages_ok += 1
        for el in els:
            eid = el.get("id")
            if not eid:
                continue
            if eid in seen:
                dup += 1
                continue
            seen.add(eid)
            tp = ((el.get("price") or {}).get("totalPrice")) or {}
            cur_code = tp.get("currencyCode")
            if cur_code not in (None, "KRW"):
                non_krw += 1
                continue
            orig = _to_int(tp.get("originalPrice"))
            cur = _to_int(tp.get("discountPrice"))
            if cur is None and orig is None:
                price, orig_p, disc = None, None, None
                no_price += 1
            elif cur is None:
                price, orig_p, disc = orig, orig, 0
            elif orig is not None and orig > cur:
                price, orig_p, disc = cur, orig, round((orig - cur) * 100 / orig)
            else:
                price, orig_p, disc = cur, (orig if orig and orig > 0 else None), 0
            slug = _epic_slug(el)
            items.append(mk_item(f"epic-{eid}", "epic", el.get("title"), price, orig_p, disc,
                                 f"https://store.epicgames.com/ko/p/{slug}" if slug else "https://store.epicgames.com/ko/",
                                 _epic_image(el), len(items) + 1))
        if not els:
            break
        start += len(els)
        if total is not None and start >= total:
            break
    complete = bool(err is None and total is not None and start >= total)
    note = (f"Epic 공식 GraphQL searchStore(onSale 필터 없음 = 전체, games/edition/base 본편, locale=ko, country=KR, "
            f"40개×{pages_ok}페이지) 보고 {total}건 · 수집 {len(items)}건. 할인 중인 게임은 할인가·할인율 포함, 무료 게임은 price=0.")
    if dup:
        note += f" 중복 {dup}건 제외."
    if fallback_pages:
        note += (f" 이 중 {fallback_pages}페이지는 스토어 매핑 정보 404 오류로 매핑 없이 재조회"
                 f"(해당 페이지 URL은 urlSlug 기준이라 일부 덜 친절한 주소일 수 있음).")
    if non_krw:
        note += f" KRW 외 통화 {non_krw}건 제외."
    if err:
        note += f" 중단 사유: {err}"
    meta = {"count": len(items), "total_reported": total, "complete": complete,
            "note": note, "pages_ok": pages_ok, "error": err, "elapsed_sec": round(time.time() - t0, 1),
            "no_price": no_price}
    return items, meta


# --------------------------------------------------------------------------
# PlayStation Store (KR) — 공식 GraphQL categoryGridRetrieve
# --------------------------------------------------------------------------
PS_GQL_URL = "https://web.np.playstation.com/api/graphql/v1/op"
PS_GQL_HASH = "4ce7d410a4db2c8b635a48c1dcec375906ff63b19dadd87e073f8fd0c0481d35"
PS_HEADERS = {
    "content-type": "application/json",
    "origin": "https://store.playstation.com",
    "x-psn-store-locale-override": "ko-kr",
    "Accept": "application/json",
}
PS_ALL_CONCEPTS_ID = "28c9c2b2-cecc-415c-9a08-482a605cb104"   # 카탈로그 '전체 게임'(개념 단위, 가격 필드 없음)
PS_CATEGORIES = [
    ("PS5", "4cbf39e2-5749-4970-ba81-93a489e4570c"),
    ("PS4", "44d8bb20-653e-431e-8ad0-c0a365f68d2f"),
]
PS_PAGE_SIZE = 200
PS_MAX_PAGES_PER_CAT = 80
PS_IMG_ROLES = ("GAMEHUB_COVER_ART", "PORTRAIT_BANNER", "FOUR_BY_THREE_BANNER", "EDITION_KEY_ART")


def _ps_grid(cat_id, offset, size=PS_PAGE_SIZE):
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


def fetch_playstation_catalog():
    t0 = time.time()
    items, seen = [], set()
    totals, pages_ok, err, no_price = {}, 0, None, 0
    dup = 0
    for label, cid in PS_CATEGORIES:
        offset = 0
        for _ in range(PS_MAX_PAGES_PER_CAT):
            try:
                cat = _ps_grid(cid, offset)
            except Exception as e:
                err = f"{label}: {e}"
                break
            products = cat.get("products") or []
            pi = cat.get("pageInfo") or {}
            if pi.get("totalCount") is not None:
                totals[label] = _to_int(pi.get("totalCount"))
            pages_ok += 1
            for p in products:
                pid = p.get("id")
                if not pid:
                    continue
                if pid in seen:
                    dup += 1
                    continue
                seen.add(pid)
                pr = p.get("price") or {}
                base = krw(pr.get("basePrice"))
                disc_p = krw(pr.get("discountedPrice"))
                if base is None and disc_p is None:
                    price, orig_p, disc = None, None, None
                    no_price += 1
                else:
                    price = disc_p if disc_p is not None else base
                    if base is not None and disc_p is not None and disc_p < base:
                        orig_p, disc = base, round((base - disc_p) * 100 / base)
                    else:
                        orig_p, disc = base if base is not None else price, 0
                items.append(mk_item(f"ps-{pid}", "playstation", p.get("name"), price, orig_p, disc,
                                     f"https://store.playstation.com/ko-kr/product/{pid}",
                                     _ps_image(p), len(items) + 1))
            if pi.get("isLast") or not products:
                break
            offset += len(products)
            if pi.get("totalCount") is not None and offset >= int(pi["totalCount"]):
                break
        if err and err.startswith(label + ":"):
            break

    all_concepts = None
    try:
        ac = _ps_grid(PS_ALL_CONCEPTS_ID, 0, 1)
        all_concepts = _to_int((ac.get("pageInfo") or {}).get("totalCount"))
    except Exception:
        all_concepts = None

    total_sum = sum(v for v in totals.values() if v) if totals else None
    complete = bool(err is None and len(totals) == len(PS_CATEGORIES))
    note = (f"PlayStation Store 공식 GraphQL categoryGridRetrieve — PS5 전체({totals.get('PS5')}) + "
            f"PS4 전체({totals.get('PS4')}) 두 카테고리 합집합(중복 제거 {dup}건), {PS_PAGE_SIZE}개×{pages_ok}페이지 · 수집 {len(items)}건. "
            f"참고: 스토어 '전체 게임' 개념 카테고리는 {all_concepts}개(개념 단위라 가격 필드 없음). "
            f"가격 미상 {no_price}건은 price=null.")
    if err:
        note += f" 중단 사유: {err}"
    meta = {"count": len(items), "total_reported": total_sum, "complete": complete,
            "note": note, "pages_ok": pages_ok, "error": err, "elapsed_sec": round(time.time() - t0, 1),
            "categories": totals, "all_games_concepts": all_concepts, "no_price": no_price}
    return items, meta


# --------------------------------------------------------------------------
# Steam — 공식 검색 인기순(topsellers, 할인 필터 없음)
# --------------------------------------------------------------------------
STEAM_SEARCH_URL = "https://store.steampowered.com/search/results/"
STEAM_CATALOG_PAGE_SIZE = 100
STEAM_CATALOG_MAX = 10000
# 진행 저장 파일(429로 중단된 뒤 다음 실행에서 이어받기용). main()이 out-dir 기준으로 지정한다.
STEAM_PARTIAL_PATH = None


def parse_steam_catalog_html(html_text):
    """검색 결과 HTML에서 인기순 게임 행(할인 여부 무관)을 파싱한다."""
    items = []
    chunks = re.split(r'(?=<a href="https?://store\.steampowered\.com/app/\d+/)', html_text)
    for seg in chunks[1:]:
        head = seg[:3000]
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
        m_blk = re.search(r'<div class="discount_block[^"]*"([^>]*)>', seg)
        attrs = m_blk.group(1) if m_blk else ""
        m_disc = re.search(r'data-discount="(\d+)"', attrs)
        disc = int(m_disc.group(1)) if m_disc else 0
        m_pf = re.search(r'data-price-final="(\d+)"', attrs)
        pf = int(m_pf.group(1)) // 100 if m_pf else None  # 원화 가격은 ×100 단위
        m_final = re.search(r'<div class="discount_final_price[^"]*"[^>]*>([^<]*)<', seg)
        final_txt = m_final.group(1).strip() if m_final else ""
        free = "무료" in final_txt
        m_orig = re.search(r'discount_original_price[^>]*>\s*([^<]+)<', seg)
        orig = krw(m_orig.group(1)) if m_orig else None
        if free and pf in (None, 0):
            price, orig_p, disc = 0, None, 0
        else:
            price = pf if pf is not None else (krw(final_txt) if final_txt else None)
            if price is None:
                continue
            if disc > 0:
                orig_p = orig if (orig and orig > price) else (round(price * 100 / (100 - disc)) if disc < 100 else price)
            else:
                orig_p = price
        m_rel = re.search(r'search_released[^>]*>\s*([^<]*)<', seg)
        released = m_rel.group(1).strip() if m_rel else None
        m_img = re.search(r'<div class="search_capsule"><img src="([^"]+)"', seg)
        img = html_lib.unescape(m_img.group(1)) if m_img else \
            f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{aid}/header.jpg"
        items.append({"app_id": aid, "title": title, "price": price, "original_price": orig_p,
                      "discount": disc, "image": img, "released": released})
    return items


def fetch_steam_catalog(max_items=STEAM_CATALOG_MAX, page_size=STEAM_CATALOG_PAGE_SIZE):
    t0 = time.time()
    items, seen = [], set()
    total, pages_ok, err, cooled = None, 0, None, False
    start = 0
    skipped = 0
    dup = 0
    resumed_from = None
    resumed_start = None
    prev_pages = 0
    partial_path = Path(STEAM_PARTIAL_PATH) if STEAM_PARTIAL_PATH else None
    if partial_path and partial_path.exists():
        try:
            pd = json.loads(partial_path.read_text(encoding="utf-8"))
            if time.time() - float(pd.get("saved_ts") or 0) < 6 * 3600 and pd.get("items"):
                items = pd["items"]
                seen = set()
                for it in items:
                    try:
                        seen.add(int(str(it["id"]).split("-", 1)[1]))
                    except Exception:
                        pass
                start = int(pd.get("start") or 0)
                total = pd.get("total")
                resumed_from = len(items)
                resumed_start = start
                prev_pages = int(pd.get("pages_done") or 0)
        except Exception:
            items, seen, start, total = [], set(), 0, None

    def _save_partial(next_start):
        if not partial_path:
            return
        try:
            partial_path.parent.mkdir(parents=True, exist_ok=True)
            partial_path.write_text(json.dumps({"saved_ts": time.time(), "start": next_start,
                                                "total": total, "items": items,
                                                "pages_done": prev_pages + pages_ok},
                                               ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        except Exception:
            pass

    max_pages = (max_items + page_size - 1) // page_size
    for _ in range(max_pages):
        if total is not None and start >= total:
            break
        qs = urllib.parse.urlencode({
            "category1": 998, "cc": "kr", "l": "korean", "filter": "topsellers",
            "start": start, "count": page_size, "infinite": 1,
        })
        d = None
        for attempt in range(2):
            try:
                _, raw, _ = _request(STEAM_SEARCH_URL + "?" + qs,
                                     headers={"Accept": "application/json,text/html,*/*"}, retries=0)
                d = json.loads(raw.decode("utf-8", "replace"))
                break
            except Exception as e:
                if "429" in str(e) and attempt == 0 and not cooled:
                    cooled = True  # 요청 한도 초과 → 30초 쿨다운 1회 뒤 같은 페이지 재시도
                    time.sleep(30)
                    continue
                err = str(e)
                break
        if d is None:
            break
        if total is None:
            total = _to_int(d.get("total_count"))
        rows = parse_steam_catalog_html(d.get("results_html") or "")
        pages_ok += 1
        if not rows:
            skipped += 1
        for it in rows:
            if it["app_id"] in seen:
                dup += 1
                continue
            seen.add(it["app_id"])
            items.append(mk_item(f"steam-{it['app_id']}", "steam", it["title"], it["price"],
                                 it["original_price"], it["discount"],
                                 f"https://store.steampowered.com/app/{it['app_id']}/",
                                 it["image"], len(items) + 1))
            if len(items) >= max_items:
                break
        start += page_size
        _save_partial(start)
        if len(items) >= max_items:
            break
        if total is not None and start >= total:
            break
    complete = bool(err is None and total is not None and (start >= total or len(items) >= max_items))
    if complete and partial_path and partial_path.exists():
        try:
            partial_path.unlink()
        except Exception:
            pass
    note = (f"Steam 공식 검색(store.steampowered.com/search/results, category1=998 games, cc=kr, filter=topsellers, "
            f"specials 필터 없음, 100개×{prev_pages + pages_ok}페이지) 인기순 상위 — topsellers 전체 보고 {total}건 중 {len(items)}건 수집"
            + (f"(상한 {max_items:,}건)" if len(items) >= max_items else " (전체)" if complete else "")
            + ". 그 밖의 10만+ 게임은 앱에서 Steam 공식 검색 API 실시간 조회로 커버 예정.")
    if dup:
        note += f" 실행 중 목록 순위가 바뀌어 생긴 페이지 경계 중복 {dup}건 제외."
    if resumed_from is not None:
        note += f" 직전 실행에서 {resumed_from}건을 이어받아 start={resumed_start}부터 재개."
    if cooled:
        note += " HTTP 429 1회 발생 → 30초 쿨다운 후 재시도."
    if err:
        note += f" 중단 사유: {err}"
    meta = {"count": len(items), "total_reported": total, "complete": complete,
            "note": note, "pages_ok": pages_ok, "error": err, "elapsed_sec": round(time.time() - t0, 1)}
    return items, meta


# --------------------------------------------------------------------------
# 수집기 등록·저장
# --------------------------------------------------------------------------
COLLECTORS = {
    "nintendo": fetch_nintendo_catalog,
    "stove": fetch_stove_catalog,
    "epic": fetch_epic_catalog,
    "playstation": fetch_playstation_catalog,
    "steam": fetch_steam_catalog,
}


def _write_store(out_dir, store, items, meta, now_iso):
    cat_dir = out_dir / "catalog"
    cat_dir.mkdir(parents=True, exist_ok=True)
    fname = STORE_FILES[store]
    payload = {
        "store": store,
        "store_name": STORE_NAMES[store],
        "updated_at": now_iso,
        "count": len(items),
        "total_reported": meta.get("total_reported"),
        "complete": bool(meta.get("complete")),
        "note": meta.get("note") or "",
        "items": items,
    }
    path = cat_dir / fname
    path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    entry = {
        "count": len(items),
        "total_reported": meta.get("total_reported"),
        "updated_at": now_iso,
        "file": f"catalog/{fname}",
        "size_bytes": path.stat().st_size,
        "complete": bool(meta.get("complete")),
        "note": meta.get("note") or "",
    }
    return entry


def main():
    parser = argparse.ArgumentParser(description="게임레이더 전체 게임 카탈로그 수집기")
    parser.add_argument("--out-dir", default=None, help="출력 폴더 (기본: 저장소 루트, catalog/ 하위에 저장)")
    parser.add_argument("--only", default=None, help="쉼표로 구분한 스토어만 수집 (nintendo,stove,epic,playstation,steam)")
    args = parser.parse_args()
    out_dir = Path(args.out_dir).resolve() if args.out_dir else ROOT
    out_dir.mkdir(parents=True, exist_ok=True)

    stores = list(COLLECTORS)
    if args.only:
        stores = [s.strip() for s in args.only.split(",") if s.strip() in COLLECTORS]

    global STEAM_PARTIAL_PATH
    STEAM_PARTIAL_PATH = str(out_dir / "catalog" / ".steam_partial.json")

    t_all = time.time()
    now_iso = datetime.now(KST).isoformat(timespec="seconds")
    index_path = out_dir / "catalog" / "index.json"
    index = {"updated_at": now_iso, "stores": {}}
    if index_path.exists():
        try:
            old = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(old.get("stores"), dict):
                index["stores"] = old["stores"]
        except Exception:
            pass

    def run(store):
        try:
            items, meta = COLLECTORS[store]()
        except Exception as e:
            items, meta = [], {"count": 0, "total_reported": None, "complete": False,
                               "note": f"수집 실패: {e}", "error": str(e)}
        return store, items, meta

    with ThreadPoolExecutor(max_workers=len(stores)) as pool:
        futs = {pool.submit(run, s): s for s in stores}
        for fut in as_completed(futs):
            store, items, meta = fut.result()
            entry = _write_store(out_dir, store, items, meta, now_iso)
            index["stores"][store] = entry
            print(f"[{store}] {'OK' if not meta.get('error') else 'PARTIAL'} count={entry['count']} "
                  f"total_reported={entry['total_reported']} complete={entry['complete']} "
                  f"size={entry['size_bytes']}B elapsed={meta.get('elapsed_sec')}s"
                  + (f" error={meta.get('error')}" if meta.get("error") else ""), flush=True)

    order = ["nintendo", "stove", "epic", "playstation", "steam"]
    ordered = {k: index["stores"][k] for k in order if k in index["stores"]}
    for k in index["stores"]:
        if k not in ordered:
            ordered[k] = index["stores"][k]
    total_count = sum(e.get("count") or 0 for e in ordered.values())
    total_size = sum(e.get("size_bytes") or 0 for e in ordered.values())
    out_index = {
        "updated_at": now_iso,
        "note": ("게임레이더 '전체 게임' 탭용 스토어별 전체 카탈로그(할인 중인 게임 포함 정가 게임 전체). "
                 "항목 필드: id, store, title, price(원, 무료=0, 미상=null), original_price, discount(%), url, image, rank. "
                 "file 경로는 저장소 루트 기준. complete=false는 상한·차단으로 부분 수집했다는 뜻."),
        "total_count": total_count,
        "total_size_bytes": total_size,
        "stores": ordered,
    }
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(json.dumps(out_index, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"OK stores={len(ordered)} total_count={total_count} total_size={total_size}B "
          f"elapsed={round(time.time() - t_all, 1)}s wrote={index_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
