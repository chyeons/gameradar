#!/usr/bin/env python3
"""게임레이더 평점 수집기 (Steam 공식 API) — ratings.json.

deals.json(steam_deals)과 catalog/steam_top.json에서 Steam 앱 ID를 모아,
게임별로 아래 두 공식 API를 조회해 저장소 루트의 ratings.json에 증분 캐시로 쌓는다.

  Steam 리뷰 요약  https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/
                   → review_desc(영문 원문), review_ko(한글), positive_pct, total_reviews, total_positive
  Steam 상점 정보  https://store.steampowered.com/api/appdetails?appids=..&cc=kr&l=korean
                   → title, mc, mc_url (Metacritic, 없으면 null)

  Metacritic 페이지 https://www.metacritic.com/game/{slug}/
                   → 직접 조회로 mc(Steam이 안 준 경우만), us(/10), us_count 보충

증분 수집: ratings.json에 이미 있고 checked_at이 --refresh-days(기본 7일) 안쪽인 게임은
건너뛴다. 그래서 매 실행마다 --limit개씩 새 게임을 채워 나가며, 여러 번 돌리면
카탈로그 전체를 조금씩 덮는다. 진행분은 50개마다 ratings.json에 저장하고,
HTTP 429가 계속되면 지금까지 모은 것을 저장한 뒤 조용히 멈춘다.

Metacritic 직접 조회는 Steam 조회가 끝난 뒤 따로 한 번 더 돈다(--limit 0이어도 실행).
mc_checked_at이 없거나 30일을 넘긴 게임을 Steam 리뷰 수 많은 순으로 골라,
--mc-limit(기본 30)개 페이지까지만 --mc-delay(기본 1.2초) 간격으로 조용히 받아 온다.
403/429/차단/타임아웃이 오면 그 자리에서 멈추고 지금까지 모은 것을 저장한 뒤 exit 0.

순서: 인기(steam_top 순위) → 할인 많은 deals(할인율 내림차순) → 기존 ratings.json 캐시의 나머지.

표준 라이브러리만 사용한다. deals.json·catalog/*·다른 수집기는 건드리지 않는다.

사용 예:
  python3 scripts/fetch_ratings.py                      # 기본: --limit 400 --refresh-days 7 --delay 0.25
  python3 scripts/fetch_ratings.py --limit 500
  python3 scripts/fetch_ratings.py --limit 0 --mc-limit 15 --mc-delay 1.2   # Metacritic만 보충
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

KST = timezone(timedelta(hours=9))

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent if SCRIPT_DIR.name == "scripts" else SCRIPT_DIR
RATINGS_PATH = ROOT / "ratings.json"
DEALS_PATH = ROOT / "deals.json"
STEAM_TOP_PATH = ROOT / "catalog" / "steam_top.json"

REVIEW_URL = "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/"
APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"

HEADERS = {
    # 사람이 쓰는 브라우저와 같은 일반 UA. 서비스 이름(Pickle)은 넣지 않는다.
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
    "Accept-Encoding": "identity",
}

REVIEW_KO = {
    "Overwhelmingly Positive": "압도적 긍정",
    "Very Positive": "매우 긍정",
    "Positive": "긍정적",
    "Mostly Positive": "대체로 긍정",
    "Mixed": "복합적",
    "Mostly Negative": "대체로 부정",
    "Negative": "부정적",
    "Very Negative": "매우 부정",
    "Overwhelmingly Negative": "압도적 부정",
    "No user reviews": "리뷰 없음",
}

APP_RE = re.compile(r"/app/(\d+)")
TIMEOUT_SEC = 25
MAX_429_RETRIES = 4          # 429를 이만큼 넘게 받으면 저장하고 멈춘다
CHECKPOINT_EVERY = 50

# Metacritic 직접 조회(보충) 설정
MC_BASE = "https://www.metacritic.com"
MC_STALE_DAYS = 30           # 마지막 직접 확인이 이보다 오래되면 다시 본다
MC_MAX_ATTEMPTS_PER_GAME = 2 # 게임 하나에 시도할 URL 수 상한(mc_url → 제목 slug)
MC_CHECKPOINT_EVERY = 10
MC_HEADERS = {
    # 평범한 브라우저 UA. 서비스 이름(Pickle)은 넣지 않는다.
    "User-Agent": HEADERS["User-Agent"],
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8"),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "identity",
    "Upgrade-Insecure-Requests": "1",
}


class RateLimitStop(Exception):
    """HTTP 429가 계속돼 이번 실행을 여기서 멈춘다(진행분은 저장)."""

def now_kst_iso():
    return datetime.now(KST).replace(microsecond=0).isoformat()


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def appid_of(item):
    """deals/catalog 항목에서 Steam 숫자 앱 ID를 꺼낸다."""
    if not isinstance(item, dict):
        return None
    if item.get("app_id") not in (None, ""):
        try:
            return int(str(item["app_id"]).strip())
        except (TypeError, ValueError):
            pass
    for key in ("id", "url"):
        val = item.get(key)
        if not val:
            continue
        m = APP_RE.search(str(val))
        if m:
            return int(m.group(1))
        m = re.fullmatch(r"steam-(\d+)", str(val))
        if m:
            return int(m.group(1))
    return None


def build_candidates(existing_steam):
    """조회 순서가 정해진 고유 앱 ID 목록 [(appid, 제목힌트)]."""
    ordered = []
    seen = set()

    def add(appid, title):
        if appid is None or appid in seen:
            return
        seen.add(appid)
        ordered.append((appid, title))

    # 1) 인기: Steam 판매순위(steam_top) rank 오름차순
    top = load_json(STEAM_TOP_PATH, {})
    items = top.get("items", []) if isinstance(top, dict) else top
    items = [it for it in items if isinstance(it, dict)]
    items.sort(key=lambda it: (it.get("rank") is None, it.get("rank") or 0))
    for it in items:
        add(appid_of(it), it.get("title") or it.get("name"))

    # 2) 할인 많은 deals: 할인율 내림차순, 같으면 rank 순
    deals = load_json(DEALS_PATH, {})
    steam_deals = deals.get("steam_deals", []) if isinstance(deals, dict) else []
    steam_deals = [it for it in steam_deals if isinstance(it, dict)]
    steam_deals.sort(key=lambda it: (-(it.get("discount_percent") or it.get("discount") or 0),
                                     it.get("rank") is None, it.get("rank") or 0))
    for it in steam_deals:
        add(appid_of(it), it.get("title") or it.get("name"))

    # 3) 기존 캐시의 나머지(갱신 대상)
    for key, entry in (existing_steam or {}).items():
        try:
            add(int(key), entry.get("title") if isinstance(entry, dict) else None)
        except (TypeError, ValueError):
            continue
    return ordered


def build_top_rank_map():
    """steam_top.json의 appid → rank(작을수록 인기) 사전."""
    ranks = {}
    top = load_json(STEAM_TOP_PATH, {})
    items = top.get("items", []) if isinstance(top, dict) else top
    if not isinstance(items, list):
        return ranks
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        appid = appid_of(it)
        if appid is None or appid in ranks:
            continue
        r = it.get("rank")
        try:
            ranks[appid] = int(r) if r is not None else i + 1
        except (TypeError, ValueError):
            ranks[appid] = i + 1
    return ranks


def clean_mc_url(url):
    """mc_url에서 ?ftag=... 꼬리와 /game/pc/ 리다이렉트를 걷어낸다."""
    if not url:
        return None
    try:
        p = urllib.parse.urlsplit(str(url).strip())
    except ValueError:
        return None
    host = (p.netloc or "").lower()
    if not host or "metacritic.com" not in host:
        return None
    path = p.path or "/"
    path = re.sub(r"^/game/pc/", "/game/", path)
    if not path.endswith("/"):
        path += "/"
    return urllib.parse.urlunsplit(("https", host, path, "", ""))


def slugify_title(text):
    """제목을 Metacritic 주소용 slug로 바꾼다(영문·숫자만 남김)."""
    if not text:
        return ""
    t = str(text).lower().replace("\u2019", "'").replace("\u2018", "'")
    t = re.sub(r"[\u2122\u00ae\u00a9]", "", t)
    t = t.replace("'", "")
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    return t


def slug_candidates(title):
    """'Palworld / 팰월드'처럼 현지어가 붙은 제목까지 고려한 slug 후보(최대 2개)."""
    out = []
    seen = set()
    if not title:
        return out
    raw = str(title)
    parts = [raw]
    for sep in (" / ", " | "):
        if sep in raw:
            parts.extend(p.strip() for p in raw.split(sep))
    for t in parts:
        s = slugify_title(t)
        if s and len(s) >= 2 and s not in seen:
            seen.add(s)
            out.append(s)
    return out[:2]


def metacritic_url_candidates(entry):
    """이 게임에 시도할 Metacritic 페이지 URL 목록(mc_url 먼저, 다음 제목 slug)."""
    urls = []
    seen = set()
    primary = clean_mc_url(entry.get("mc_url"))
    if primary:
        seen.add(primary)
        urls.append(primary)
    for slug in slug_candidates(entry.get("title")):
        u = MC_BASE + "/game/" + slug + "/"
        if u not in seen:
            seen.add(u)
            urls.append(u)
    return urls[:MC_MAX_ATTEMPTS_PER_GAME]


def _decode_nuxt(arr, idx, memo=None, depth=0):
    """Nuxt __NUXT_DATA__의 참조 번호 배열을 실제 값으로 풀어 준다."""
    if memo is None:
        memo = {}
    if depth > 80 or isinstance(idx, bool) or not isinstance(idx, int) or idx < 0 or idx >= len(arr):
        return idx
    if idx in memo:
        return memo[idx]
    v = arr[idx]
    if isinstance(v, list):
        if v and isinstance(v[0], str) and v[0] in (
                "Reactive", "ShallowReactive", "Ref", "ShallowRef", "EmptyRef", "NuxtError"):
            res = _decode_nuxt(arr, v[1], memo, depth + 1) if len(v) > 1 else None
            memo[idx] = res
            return res
        res = []
        memo[idx] = res
        for x in v:
            res.append(_decode_nuxt(arr, x, memo, depth + 1))
        return res
    if isinstance(v, dict):
        res = {}
        memo[idx] = res
        for k, x in v.items():
            res[k] = _decode_nuxt(arr, x, memo, depth + 1)
        return res
    memo[idx] = v
    return v


def _walk_nuxt_scores(root, out):
    """Nuxt 페이지 데이터에서 점수 요약 컴포넌트를 찾아 out에 채운다."""
    stack = [root]
    seen_obj = set()
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            if id(o) in seen_obj:
                continue
            seen_obj.add(id(o))
            meta = o.get("meta")
            data = o.get("data")
            if isinstance(meta, dict):
                cname = meta.get("componentName")
                if cname == "user-score-summary":
                    it = data.get("item") if isinstance(data, dict) else None
                    if isinstance(it, dict):
                        sc = it.get("score")
                        try:
                            sc = float(sc) if sc is not None else None
                        except (TypeError, ValueError):
                            sc = None
                        rc = it.get("reviewCount")
                        try:
                            rc = int(rc) if rc is not None else None
                        except (TypeError, ValueError):
                            rc = None
                        # 리뷰 수 0이면 Metacritic이 score 0을 돌려준다 → 점수 없음으로 본다
                        if sc is not None and 0 <= sc <= 10 and (rc is None or rc > 0):
                            out["us"] = round(sc, 1)
                            out["us_count"] = rc
                            out["us_known"] = True
                        elif rc == 0:
                            out["us"] = None
                            out["us_count"] = 0
                            out["us_known"] = True
                        else:
                            out["us_known"] = False
                    else:
                        # 사용자 점수 칸이 서버 타임아웃 등으로 비어 있음 → 다음 실행에 재시도
                        out["us_known"] = False
                elif cname == "product" and isinstance(data, dict):
                    it = data.get("item")
                    if isinstance(it, dict):
                        if out.get("title") is None and it.get("title"):
                            out["title"] = it.get("title")
                        cs = it.get("criticScoreSummary")
                        if isinstance(cs, dict) and out.get("mc") is None:
                            sc = cs.get("score")
                            try:
                                v = int(sc) if sc is not None else None
                            except (TypeError, ValueError):
                                v = None
                            if v is not None and 0 <= v <= 100:
                                out["mc"] = v
            for v in o.values():
                stack.append(v)
        elif isinstance(o, list):
            stack.extend(o)


def parse_metacritic_html(html):
    """Metacritic 게임 페이지 HTML에서 mc(0~100)·us(/10)·us_count를 꺼낸다.

    has_page_data는 이 페이지가 평범한 게임 페이지(JSON-LD 또는 Nuxt 데이터)인지
    알려 준다. False면 차단·챌린지 페이지로 본다.
    """
    out = {"mc": None, "us": None, "us_count": None, "us_known": True,
           "title": None, "has_page_data": False}
    ld_found = False
    for m in re.finditer(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                         html, re.S | re.I):
        try:
            obj = json.loads(m.group(1).strip())
        except ValueError:
            continue
        objs = obj if isinstance(obj, list) else [obj]
        for o in objs:
            if not isinstance(o, dict):
                continue
            types = o.get("@type")
            types = types if isinstance(types, list) else [types]
            if "VideoGame" not in types:
                continue
            ld_found = True
            if out["title"] is None and o.get("name"):
                out["title"] = o.get("name")
            ar = o.get("aggregateRating")
            if isinstance(ar, dict) and out["mc"] is None:
                name = str(ar.get("name") or "").lower()
                if "meta" in name or "critic" in name or not name:
                    try:
                        val = float(ar.get("ratingValue"))
                    except (TypeError, ValueError):
                        val = None
                    if val is not None:
                        v = int(round(val))
                        if 0 <= v <= 100:
                            out["mc"] = v
    nuxt = re.search(r'<script[^>]*id=["\']__NUXT_DATA__["\'][^>]*>(.*?)</script>', html, re.S | re.I)
    nuxt_found = False
    if nuxt:
        try:
            arr = json.loads(nuxt.group(1))
        except ValueError:
            arr = None
        if isinstance(arr, list):
            nuxt_found = True
            try:
                _walk_nuxt_scores(_decode_nuxt(arr, 0), out)
            except Exception:
                pass
    out["has_page_data"] = ld_found or nuxt_found
    return out


def fetch_metacritic_page(url):
    """(status, 최종 URL, HTML). 네트워크 오류·타임아웃은 status=0."""
    req = urllib.request.Request(url, headers=MC_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
            raw = r.read()
            charset = r.headers.get_content_charset() or "utf-8"
            return r.status, r.geturl(), raw.decode(charset, "replace")
    except urllib.error.HTTPError as e:
        return e.code, url, ""
    except Exception:
        return 0, url, ""


def normalize_entry(entry):
    """오래된 항목에도 새 필드(us, us_count, mc_checked_at, mc_source)를 맞춰 둔다."""
    if not isinstance(entry, dict):
        return
    if "us" not in entry:
        entry["us"] = None
    if "us_count" not in entry:
        entry["us_count"] = None
    if "mc_checked_at" not in entry:
        entry["mc_checked_at"] = None
    src = entry.get("mc_source")
    if src not in ("metacritic_page", "steam_api"):
        entry["mc_source"] = "steam_api" if entry.get("mc") is not None else None
    if entry.get("mc") is None:
        entry["mc_source"] = None


def metacritic_pass(steam, ratings, out_path, mc_limit, mc_delay, today):
    """Steam이 끝난 뒤 Metacritic 페이지로 mc/us/us_count를 조용히 보충한다.

    반환 통계: fetches(페이지 요청 수), checked(게임 수), mc_filled, us_filled,
    not_found(404), partial(사용자 점수 칸 로딩 실패로 다음에 재시도), errors,
    blocked(중단 사유 또는 None).
    """
    stats = {"fetches": 0, "checked": 0, "mc_filled": 0, "us_filled": 0,
             "not_found": 0, "partial": 0, "errors": 0, "blocked": None}
    if mc_limit <= 0:
        return stats

    rank_map = build_top_rank_map()
    targets = []
    for key, entry in steam.items():
        if not isinstance(entry, dict):
            continue
        checked = entry.get("mc_checked_at")
        if checked:
            try:
                d = datetime.strptime(str(checked)[:10], "%Y-%m-%d").date()
                if (today - d).days <= MC_STALE_DAYS:
                    continue
            except ValueError:
                pass
        try:
            appid = int(key)
        except (TypeError, ValueError):
            appid = 0
        reviews = 0
        try:
            reviews = int(entry.get("total_reviews") or 0)
        except (TypeError, ValueError):
            reviews = 0
        targets.append((reviews, rank_map.get(appid, 999999), appid, key, entry))
    # 리뷰 수 많은(인기 있는) 게임부터
    targets.sort(key=lambda t: (-t[0], t[1], t[2]))
    print(f"Metacritic 직접 조회: 대상 {len(targets)}개 · 이번 한도 {mc_limit}개 페이지 · "
          f"간격 {mc_delay}초 · {MC_STALE_DAYS}일 지나면 재조회", flush=True)

    remaining = mc_limit
    for reviews, rank, appid, key, entry in targets:
        if remaining <= 0:
            break
        urls = metacritic_url_candidates(entry)
        if not urls:
            continue  # 영문 slug가 없는 한글 제목 등은 건너뛴다(요청 낭비 방지)
        got_page = False
        page = None
        final_url = None
        tried = 0
        for url in urls:
            if remaining <= 0:
                break
            remaining -= 1
            tried += 1
            stats["fetches"] += 1
            status, furl, html = fetch_metacritic_page(url)
            if status == 404:
                stats["not_found"] += 1
                if mc_delay > 0:
                    time.sleep(mc_delay)
                continue
            if status == 200:
                low = html.lower()
                if "__nuxt_data__" not in low and "application/ld+json" not in low:
                    stats["blocked"] = f"challenge(HTTP 200, 게임 페이지 아님) {url}"
                    break
                parsed = parse_metacritic_html(html)
                if not parsed.get("has_page_data"):
                    stats["blocked"] = f"challenge(점수 페이지 데이터 없음) {url}"
                    break
                page = parsed
                final_url = furl or url
                got_page = True
                if mc_delay > 0:
                    time.sleep(mc_delay)
                break
            # 403/429/5xx/네트워크 오류 → 조용히 멈춘다
            stats["errors"] += 1
            stats["blocked"] = (f"HTTP {status}" if status else "timeout/network") + f" {url}"
            if mc_delay > 0:
                time.sleep(mc_delay)
            break
        if stats["blocked"]:
            break
        if got_page and page is not None:
            if entry.get("mc") is None and page.get("mc") is not None:
                entry["mc"] = int(page["mc"])
                entry["mc_source"] = "metacritic_page"
                entry["mc_url"] = final_url
                stats["mc_filled"] += 1
            elif entry.get("mc") is not None:
                if entry.get("mc_source") not in ("metacritic_page", "steam_api"):
                    entry["mc_source"] = "steam_api"
                if not entry.get("mc_url"):
                    entry["mc_url"] = final_url
            else:
                entry["mc_source"] = None
            if page.get("us_known", True):
                entry["us"] = page.get("us")
                entry["us_count"] = page.get("us_count")
                if entry["us"] is not None:
                    stats["us_filled"] += 1
                entry["mc_checked_at"] = today.isoformat()
                stats["checked"] += 1
                if stats["checked"] % MC_CHECKPOINT_EVERY == 0:
                    save_ratings(ratings, out_path)
                    print(f"  … Metacritic {stats['checked']}개 확인 (페이지 {stats['fetches']}회 · "
                          f"mc 채움 {stats['mc_filled']} · us 채움 {stats['us_filled']}) 저장", flush=True)
            else:
                # 페이지의 사용자 점수 칸이 비어(서버 타임아웃 등) 왔으면 mc_checked_at을 남기지 않는다
                stats["partial"] += 1
        elif tried >= len(urls):
            # 모든 후보 URL이 404 → Metacritic에 없는 게임으로 보고 오늘 확인 처리
            entry["mc_checked_at"] = today.isoformat()
            stats["checked"] += 1
    return stats


def _http_get(url):
    """(status, body_bytes). 네트워크 오류는 status=0."""
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception:
        return 0, b""


def fetch_json(url, label, stats):
    """JSON을 꺼낸다. 429는 지수 백오프로 재시도, 계속되면 RateLimitStop.

    그 밖의 일시 오류는 몇 번 재시도 후 None을 돌려준다.
    """
    n429 = 0
    other = 0
    while True:
        status, body = _http_get(url)
        if status == 200:
            try:
                return json.loads(body.decode("utf-8", "replace"))
            except ValueError:
                status = 0  # 깨진 응답 → 일시 오류로 취급
        if status == 429:
            stats["http_429"] += 1
            n429 += 1
            if n429 > MAX_429_RETRIES:
                raise RateLimitStop(f"{label}: HTTP 429가 {n429}번 계속됨")
            wait = min(60, 10 * (2 ** (n429 - 1)))
            print(f"  [429] {label} → {wait}초 쉬고 다시 시도 ({n429}/{MAX_429_RETRIES})", flush=True)
            time.sleep(wait)
            continue
        other += 1
        if other > 2:
            stats["errors"] += 1
            print(f"  [오류] {label}: status={status or 'network'}", flush=True)
            return None
        time.sleep(1.5 * other)


def fetch_reviews(appid, stats):
    payload = json.dumps({"appid": int(appid), "languages": ["all"], "num_per_page": 1},
                         separators=(",", ":"))
    url = REVIEW_URL + "?" + urllib.parse.urlencode({"input_json": payload})
    data = fetch_json(url, f"reviews {appid}", stats)
    if not isinstance(data, dict):
        return None
    summary = (data.get("response") or {}).get("query_summary")
    if not isinstance(summary, dict):
        return None
    return summary


def fetch_appdetails(appid, stats):
    url = APPDETAILS_URL + "?" + urllib.parse.urlencode(
        {"appids": int(appid), "cc": "kr", "l": "korean"})
    data = fetch_json(url, f"appdetails {appid}", stats)
    if not isinstance(data, dict):
        return None
    entry = data.get(str(appid))
    if not isinstance(entry, dict) or not entry.get("success"):
        return {}  # 성공 응답이지만 상점 정보 없음(성인 등급 차단 등)
    d = entry.get("data")
    return d if isinstance(d, dict) else {}


def build_entry(appid, hint_title, summary, details, existing):
    existing = existing if isinstance(existing, dict) else {}

    desc = None
    ko = None
    total_reviews = 0
    total_positive = 0
    pct = None
    if summary is not None:
        desc = (summary.get("review_score_desc") or "").strip() or None
        total_reviews = int(summary.get("total_reviews") or 0)
        total_positive = int(summary.get("total_positive") or 0)
        if desc is None and total_reviews == 0:
            desc = "No user reviews"
        if desc:
            ko = REVIEW_KO.get(desc)
            if ko is None:
                # 리뷰가 아주 적으면 Steam이 "2 user reviews" 같은 문구를 준다
                m = re.match(r"^(\d+)\s+user reviews?$", desc)
                if m:
                    ko = f"사용자 리뷰 {m.group(1)}개"
        if total_reviews > 0:
            pct = int(round(total_positive * 100.0 / total_reviews))

    mc = None
    mc_url = None
    title = None
    mc_from_details = False
    if details:
        title = details.get("name") or None
        m = details.get("metacritic")
        if isinstance(m, dict):
            score = m.get("score")
            try:
                mc = int(score) if score is not None else None
            except (TypeError, ValueError):
                mc = None
            if mc is not None:
                mc_from_details = True
            mc_url = m.get("url") or None
    elif existing:
        mc = existing.get("mc")
        mc_url = existing.get("mc_url")

    if not title:
        title = existing.get("title") or hint_title

    # mc_source: Steam이 준 값은 steam_api, Steam이 비워 둔 자리를 페이지로 채웠으면 metacritic_page.
    # Steam이 다시 조회돼도 페이지에서 채운 mc는 계속 유지한다.
    if mc_from_details:
        mc_source = "steam_api"
    elif existing.get("mc_source") == "metacritic_page" and existing.get("mc") is not None:
        mc = existing.get("mc")
        mc_url = existing.get("mc_url") or mc_url
        mc_source = "metacritic_page"
    elif mc is not None:
        mc_source = "steam_api"
    else:
        mc_source = None

    us = existing.get("us")
    if isinstance(us, bool) or not isinstance(us, (int, float)):
        us = None
    us_count = existing.get("us_count")
    if isinstance(us_count, bool) or not isinstance(us_count, int):
        us_count = None
    mc_checked_at = existing.get("mc_checked_at") or None

    return {
        "title": title,
        "mc": mc,
        "mc_url": mc_url,
        "us": us,
        "us_count": us_count,
        "mc_checked_at": mc_checked_at,
        "mc_source": mc_source,
        "review_desc": desc,
        "review_ko": ko,
        "positive_pct": pct,
        "total_reviews": total_reviews,
        "total_positive": total_positive,
        "checked_at": datetime.now(KST).date().isoformat(),
    }


def is_fresh(entry, today, refresh_days):
    if not isinstance(entry, dict):
        return False
    checked = entry.get("checked_at")
    if not checked:
        return False
    try:
        d = datetime.strptime(str(checked)[:10], "%Y-%m-%d").date()
    except ValueError:
        return False
    return (today - d).days < refresh_days


def save_ratings(ratings, path):
    ratings["updated_at"] = now_kst_iso()
    ratings["source"] = "steam_official_api"
    ratings["total_games"] = len(ratings.get("steam", {}))
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ratings, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description="Steam 평점(Metacritic·리뷰 요약) 증분 수집기 → ratings.json")
    ap.add_argument("--limit", type=int, default=400, help="이번 실행에서 새로 조회할 최대 게임 수 (기본 400)")
    ap.add_argument("--refresh-days", type=int, default=7, help="이 일수 안에 확인한 게임은 건너뜀 (기본 7)")
    ap.add_argument("--delay", type=float, default=0.25, help="요청 사이 대기 초 (기본 0.25)")
    ap.add_argument("--mc-limit", type=int, default=30,
                    help="이번 실행에서 직접 받아 올 Metacritic 페이지 최대 수 (기본 30, 0이면 생략)")
    ap.add_argument("--mc-delay", type=float, default=1.2,
                    help="Metacritic 페이지 요청 사이 대기 초 (기본 1.2)")
    ap.add_argument("--out", default=str(RATINGS_PATH), help="출력 JSON 경로 (기본 저장소 루트 ratings.json)")
    args = ap.parse_args()

    out_path = Path(args.out)
    ratings = load_json(out_path, {})
    if not isinstance(ratings, dict):
        ratings = {}
    ratings.setdefault("updated_at", None)
    ratings["source"] = "steam_official_api"
    steam = ratings.get("steam")
    if not isinstance(steam, dict):
        steam = {}
    ratings["steam"] = steam
    ratings["total_games"] = len(steam)
    for _entry in steam.values():
        normalize_entry(_entry)

    candidates = build_candidates(steam)
    today = datetime.now(KST).date()
    stats = {"errors": 0, "http_429": 0}
    fetched = skipped = mc_count = review_count = noreview_count = details_missing = 0
    stopped_by = None
    started = time.time()
    print(f"후보 {len(candidates)}개 · 이번 한도 {args.limit}개 · 갱신주기 {args.refresh_days}일 · "
          f"기존 캐시 {len(steam)}개", flush=True)

    try:
        for appid, hint in candidates:
            if fetched >= args.limit:
                break
            existing = steam.get(str(appid))
            if is_fresh(existing, today, args.refresh_days):
                skipped += 1
                continue

            summary = fetch_reviews(appid, stats)
            time.sleep(args.delay)
            details = fetch_appdetails(appid, stats)
            time.sleep(args.delay)

            if summary is None and details is None:
                # 둘 다 실패한 게임은 checked_at을 남기지 않고 넘긴다(다음 실행에 재시도)
                continue
            if details is None:
                details_missing += 1

            entry = build_entry(appid, hint, summary, details, existing)
            steam[str(appid)] = entry
            fetched += 1
            if entry.get("mc") is not None:
                mc_count += 1
            if summary is not None and entry.get("total_reviews", 0) > 0:
                review_count += 1
            elif summary is not None:
                noreview_count += 1

            if fetched % CHECKPOINT_EVERY == 0:
                save_ratings(ratings, out_path)
                print(f"  … {fetched}개 조회 (Metacritic {mc_count} · 리뷰요약 {review_count} · "
                      f"429 {stats['http_429']} · 오류 {stats['errors']}) 저장", flush=True)
    except RateLimitStop as e:
        stopped_by = str(e)
        print(f"  [중단] {e} — 지금까지 모은 {fetched}개를 저장합니다.", flush=True)
    except KeyboardInterrupt:
        stopped_by = "KeyboardInterrupt"
        print("  [중단] 사용자 중지 — 지금까지 모은 것을 저장합니다.", flush=True)

    save_ratings(ratings, out_path)
    elapsed = time.time() - started
    print(f"Steam 완료: 새로 조회 {fetched}개 · 건너뜀(최신) {skipped}개 · Metacritic {mc_count}개 · "
          f"리뷰요약 {review_count}개(리뷰 0개 {noreview_count}개) · 상점정보 누락 {details_missing}개 · "
          f"429 {stats['http_429']}회 · 기타 오류 {stats['errors']}회 · {elapsed:.0f}초 · "
          f"ratings.json 총 {len(steam)}개", flush=True)

    # Steam 조회와 별개로 Metacritic 페이지에서 us/us_count와 빠진 mc를 조용히 보충한다.
    # 여기서 403/429/챌린지/타임아웃이 나도 저장만 하고 exit 0으로 끝나 워크플로가 실패하지 않는다.
    mc_stats = {"fetches": 0, "checked": 0, "mc_filled": 0, "us_filled": 0,
                "not_found": 0, "partial": 0, "errors": 0, "blocked": None}
    if stopped_by != "KeyboardInterrupt":
        try:
            mc_stats = metacritic_pass(steam, ratings, out_path, args.mc_limit, args.mc_delay, today)
        except KeyboardInterrupt:
            print("  [중단] Metacritic 보충 중 사용자 중지 — 지금까지 모은 것을 저장합니다.", flush=True)
        save_ratings(ratings, out_path)
        print(f"Metacritic 보충: 페이지 {mc_stats['fetches']}회 요청 · 확인 {mc_stats['checked']}개 · "
              f"mc 새로 채움 {mc_stats['mc_filled']}개 · us 채움 {mc_stats['us_filled']}개 · "
              f"404 {mc_stats['not_found']}회 · 재시도 대기 {mc_stats['partial']}개 · "
              f"오류 {mc_stats['errors']}회", flush=True)
        if mc_stats.get("blocked"):
            print(f"Metacritic 중단: {mc_stats['blocked']} — 지금까지 저장하고 정상 종료", flush=True)
    if stopped_by:
        print(f"중단 사유: {stopped_by}", flush=True)
        return 0 if fetched else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
