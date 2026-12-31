#!/usr/bin/env python3
"""게임레이더 PlayStation Plus 구독 목록 수집기 (한국 공식) — psplus.json.

PlayStation 공식 PS Plus 게임 페이지(https://www.playstation.com/ko-kr/ps-plus/games/)의
한국(ko-kr) 구독 목록 4종을 모아 저장소 루트의 psplus.json에 경량 JSON으로 저장한다.

  게임 카탈로그    공식 게임 찾기 API  categoryList=plus-games-list
  클래식 카탈로그  공식 게임 찾기 API  categoryList=plus-classics-list
  월간 게임        공식 게임 찾기 API  categoryList=plus-monthly-games-list
  게임 체험판      페이지 HTML의 #trials 정적 A-Z 목록

브라우저 없이 정적 HTTP(urllib)만으로 전체 수집이 된다(2026-12-31 확인:
브라우저 표시 '게임 504개 이용 가능' = 카탈로그 356 + 클래식 신규 147 + 월간 신규 1,
체험판 링크 245개). Ubisoft+ 클래식은 공식 게임 유형 필터에 별도 태그가 있으나
63종 모두 plus-games-list에 이미 들어 있어 별도 카테고리로 나누지 않는다.

항목은 최소 필드만 담는다: id, category, title, url, image
(설명문·스크린샷·장르·연령등급 등은 넣지 않는다).

기존 deals.json·price-history.json·catalog/*·fetch_deals.py는 건드리지 않는다.
"""
import argparse
import html as html_lib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

KST = timezone(timedelta(hours=9))

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
PAGE_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Accept-Encoding": "identity",
}
API_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Accept-Encoding": "identity",
    "Referer": "https://www.playstation.com/ko-kr/ps-plus/games/",
}

PAGE_URL = "https://www.playstation.com/ko-kr/ps-plus/games/"
API_URL = "https://www.playstation.com/bin/imagic/gameslist?locale=ko-kr&categoryList={category}"

# (표시 카테고리명, API categoryList 값)
API_CATEGORIES = [
    ("게임 카탈로그", "plus-games-list"),
    ("클래식 카탈로그", "plus-classics-list"),
    ("월간 게임", "plus-monthly-games-list"),
]
TRIALS_CATEGORY = "게임 체험판"
CATEGORY_ORDER = [name for name, _ in API_CATEGORIES] + [TRIALS_CATEGORY]

# 호스트에 대한 예의: 요청 사이 최소 간격(초)
MIN_INTERVAL_SEC = 0.8
RETRIES = 2
TIMEOUT_SEC = 30

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent if SCRIPT_DIR.name == "scripts" else SCRIPT_DIR

_last_request = 0.0


class FetchError(Exception):
    pass


def _throttle():
    global _last_request
    wait = MIN_INTERVAL_SEC - (time.time() - _last_request)
    if wait > 0:
        time.sleep(wait)
    _last_request = time.time()


def http_get(url, headers, retries=RETRIES):
    """GET 요청(재시도 포함). 실패 시 FetchError."""
    last_err = None
    for attempt in range(retries + 1):
        _throttle()
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise FetchError(f"HTTP {status}")
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.read().decode(charset, errors="replace")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, FetchError) as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.0 + attempt)
    raise FetchError(f"{type(last_err).__name__}: {last_err}")


def _clean_text(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    s = html_lib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def fetch_api_category(category_name, category_key):
    """공식 게임 찾기 API(gameslist) 한 카테고리 → items 리스트."""
    raw = http_get(API_URL.format(category=category_key), API_HEADERS)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise FetchError(f"JSON 파싱 실패: {e}")
    if not isinstance(data, list):
        raise FetchError("예상과 다른 응답 형식(list 아님)")

    items = []
    seen = set()
    for bucket in data:
        if not isinstance(bucket, dict):
            continue
        for g in bucket.get("games") or []:
            product_id = (g.get("productId") or "").strip()
            concept_id = g.get("conceptId")
            title = _clean_text(g.get("name") or g.get("nameEn") or "")
            url = (g.get("conceptUrl") or "").strip()
            image = (g.get("imageUrl") or "").strip()
            if not title or not url:
                continue
            if product_id:
                item_id = f"psplus-{product_id}"
            elif concept_id is not None:
                item_id = f"psplus-concept-{concept_id}"
            else:
                continue
            if item_id in seen:
                continue
            seen.add(item_id)
            items.append({
                "id": item_id,
                "category": category_name,
                "title": title,
                "url": url,
                "image": image,
            })
    return items


def fetch_trials(page_html):
    """페이지 HTML의 #trials 섹션(게임 체험판 정적 A-Z 목록) → items 리스트."""
    m = re.search(r'id="trials"', page_html)
    if not m:
        raise FetchError("#trials 섹션을 찾지 못함")
    start = m.end()
    # 체험판 섹션 끝: 다음 섹션(<div class="section" 또는 <section) 직전까지
    ends = [p for p in (page_html.find('<div class="section"', start),
                        page_html.find("<section", start)) if p != -1]
    end = min(ends) if ends else len(page_html)
    seg = page_html[start:end]

    anchors = re.findall(
        r'<a\s+href="(https://store\.playstation\.com/ko-kr/concept/(\d+))"[^>]*'
        r'module-name="PS Plus Games List"[^>]*>(.*?)</a>',
        seg, flags=re.S,
    )
    items = []
    seen = set()
    for url, concept_id, inner in anchors:
        title = _clean_text(inner)
        if not title:
            continue
        item_id = f"psplus-trial-{concept_id}"
        if item_id in seen:
            continue
        seen.add(item_id)
        items.append({
            "id": item_id,
            "category": TRIALS_CATEGORY,
            "title": title,
            "url": url.strip(),
            "image": "",  # 체험판 정적 목록에는 이미지가 없다
        })
    return items


def build_note(counts, complete, failed):
    parts = [
        "PlayStation 공식 PS Plus 게임 페이지(ko-kr)에서 수집. "
        "게임 카탈로그·클래식 카탈로그·월간 게임은 페이지 게임 찾기 API"
        "(www.playstation.com/bin/imagic/gameslist, locale=ko-kr, categoryList=plus-games-list·plus-classics-list·plus-monthly-games-list) "
        "JSON, 게임 체험판은 같은 페이지 HTML의 #trials 정적 A-Z 목록에서 추출했다. 정적 HTTP만으로 전체 수집 가능(브라우저 불필요).",
        "공식 게임 유형 필터의 'Ubisoft+ 클래식' 태그(63종)는 모두 게임 카탈로그 목록에 이미 포함되어 있어 별도 카테고리로 나누지 않았다.",
        f"게임 카탈로그 {counts.get('게임 카탈로그', 0)}건은 페이지 필터 표시('게임 N개 이용 가능')와 같은 수로, 같은 conceptId의 PS4/PS5·에디션 상품이 별도 항목으로 들어 있다. "
        f"클래식 카탈로그는 API 원본 {counts.get('클래식 카탈로그', 0)}건이며 페이지 표시는 conceptId 병합(TimeSplitters 3종→1)으로 2건 적다. "
        "월간 게임은 현재 제공 중인 월간 타이틀만 API가 돌려준다(일부는 게임 카탈로그에도 중복 포함).",
        "게임 체험판은 페이지에 이미지가 없어 image가 빈 문자열이다. "
        "id는 API 항목 'psplus-<PS Store productId>', 체험판 'psplus-trial-<conceptId>'이며 카테고리 안에서는 고유하지만, 같은 게임이 두 카테고리에 있으면 id가 같을 수 있다(카테고리+id로 구분).",
        "complete=true는 4개 카테고리를 모두 받았다는 뜻.",
    ]
    if failed:
        parts.append("수집 실패 카테고리: " + ", ".join(f"{k}({v})" for k, v in failed.items()) + " — complete=false.")
    return " ".join(parts)


def main():
    parser = argparse.ArgumentParser(description="게임레이더 PlayStation Plus 구독 목록 수집기 (한국)")
    parser.add_argument("--out", default=None, help="출력 파일 경로 (기본: 저장소 루트 psplus.json)")
    args = parser.parse_args()

    out_path = Path(args.out).resolve() if args.out else (ROOT / "psplus.json")
    t_all = time.time()
    now_iso = datetime.now(KST).isoformat(timespec="seconds")

    items_by_category = {}
    failed = {}
    errors = []

    # 1) 게임 찾기 API 3개 카테고리
    for category_name, category_key in API_CATEGORIES:
        t0 = time.time()
        try:
            got = fetch_api_category(category_name, category_key)
            if not got:
                raise FetchError("0건")
            items_by_category[category_name] = got
            print(f"[{category_name}] OK count={len(got)} elapsed={round(time.time() - t0, 2)}s", flush=True)
        except Exception as e:
            failed[category_name] = str(e)
            errors.append(f"{category_name}: {e}")
            print(f"[{category_name}] FAIL {e}", flush=True)

    # 2) 게임 체험판 (페이지 HTML 정적 목록)
    t0 = time.time()
    try:
        page_html = http_get(PAGE_URL, PAGE_HEADERS)
        trials = fetch_trials(page_html)
        if not trials:
            raise FetchError("0건")
        items_by_category[TRIALS_CATEGORY] = trials
        print(f"[{TRIALS_CATEGORY}] OK count={len(trials)} html_bytes={len(page_html.encode('utf-8'))} "
              f"elapsed={round(time.time() - t0, 2)}s", flush=True)
    except Exception as e:
        failed[TRIALS_CATEGORY] = str(e)
        errors.append(f"{TRIALS_CATEGORY}: {e}")
        print(f"[{TRIALS_CATEGORY}] FAIL {e}", flush=True)

    items = []
    counts = {}
    for name in CATEGORY_ORDER:
        got = items_by_category.get(name) or []
        counts[name] = len(got)
        items.extend(got)
    counts["total"] = len(items)

    if not items:
        print("FAIL 수집된 항목이 없어 기존 파일을 덮어쓰지 않음: " + "; ".join(errors), flush=True)
        return 1

    complete = not failed
    payload = {
        "updated_at": now_iso,
        "source_url": PAGE_URL,
        "counts": counts,
        "complete": complete,
        "note": build_note(counts, complete, failed),
        "items": items,
    }

    # 상위 필드는 읽기 좋게, 항목은 한 줄에 하나씩(용량 절약 + diff 가독성)
    header = {k: payload[k] for k in ("updated_at", "source_url", "counts", "complete", "note")}
    head_text = json.dumps(header, ensure_ascii=False, indent=2)
    item_lines = ",\n".join("    " + json.dumps(it, ensure_ascii=False, separators=(", ", ": ")) for it in items)
    text = head_text[:-2] + ',\n  "items": [\n' + item_lines + "\n  ]\n}\n"

    # 쓰기 전에 파싱 가능 여부 검증
    json.loads(text)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(out_path)

    size = out_path.stat().st_size
    print(f"OK updated_at={now_iso} counts={json.dumps(counts, ensure_ascii=False)} complete={str(complete).lower()} "
          f"size={size}B elapsed={round(time.time() - t_all, 2)}s wrote={out_path}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
