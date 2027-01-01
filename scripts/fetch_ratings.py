#!/usr/bin/env python3
"""게임레이더 평점 수집기 (Steam 공식 API) — ratings.json.

deals.json(steam_deals)과 catalog/steam_top.json에서 Steam 앱 ID를 모아,
게임별로 아래 두 공식 API를 조회해 저장소 루트의 ratings.json에 증분 캐시로 쌓는다.

  Steam 리뷰 요약  https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/
                   → review_desc(영문 원문), review_ko(한글), positive_pct, total_reviews, total_positive
  Steam 상점 정보  https://store.steampowered.com/api/appdetails?appids=..&cc=kr&l=korean
                   → title, mc, mc_url (Metacritic, 없으면 null)

증분 수집: ratings.json에 이미 있고 checked_at이 --refresh-days(기본 7일) 안쪽인 게임은
건너뛴다. 그래서 매 실행마다 --limit개씩 새 게임을 채워 나가며, 여러 번 돌리면
카탈로그 전체를 조금씩 덮는다. 진행분은 50개마다 ratings.json에 저장하고,
HTTP 429가 계속되면 지금까지 모은 것을 저장한 뒤 조용히 멈춘다.

순서: 인기(steam_top 순위) → 할인 많은 deals(할인율 내림차순) → 기존 ratings.json 캐시의 나머지.

표준 라이브러리만 사용한다. deals.json·catalog/*·다른 수집기는 건드리지 않는다.

사용 예:
  python3 scripts/fetch_ratings.py                      # 기본: --limit 400 --refresh-days 7 --delay 0.25
  python3 scripts/fetch_ratings.py --limit 500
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
    if details:
        title = details.get("name") or None
        m = details.get("metacritic")
        if isinstance(m, dict):
            score = m.get("score")
            try:
                mc = int(score) if score is not None else None
            except (TypeError, ValueError):
                mc = None
            mc_url = m.get("url") or None
    elif existing:
        mc = existing.get("mc")
        mc_url = existing.get("mc_url")

    if not title:
        title = existing.get("title") or hint_title

    return {
        "title": title,
        "mc": mc,
        "mc_url": mc_url,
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
    print(f"완료: 새로 조회 {fetched}개 · 건너뜀(최신) {skipped}개 · Metacritic {mc_count}개 · "
          f"리뷰요약 {review_count}개(리뷰 0개 {noreview_count}개) · 상점정보 누락 {details_missing}개 · "
          f"429 {stats['http_429']}회 · 기타 오류 {stats['errors']}회 · {elapsed:.0f}초 · "
          f"ratings.json 총 {len(steam)}개", flush=True)
    if stopped_by:
        print(f"중단 사유: {stopped_by}", flush=True)
        return 0 if fetched else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
