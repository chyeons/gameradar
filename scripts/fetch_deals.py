#!/usr/bin/env python3
"""Fetch live Korean-KRW free games (Epic) and Steam specials with player counts & reviews for GameRadar."""
import json
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

KST = timezone(timedelta(hours=9))
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"}


def get_json(url: str, timeout: int = 12):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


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
        img = ""
        for kimg in (el.get("keyImages") or []):
            if kimg.get("type") in ("DieselStoreFrontWide", "OfferImageWide", "Thumbnail"):
                img = kimg.get("url") or ""
                if kimg.get("type") == "DieselStoreFrontWide":
                    break
        out.append({
            "id": f"epic-{el.get('id') or slug}",
            "store": "epic",
            "store_name": "에픽게임즈",
            "title": el.get("title"),
            "original_krw": orig,
            "end_date": first_offer.get("endDate"),
            "image": img,
            "url": f"https://store.epicgames.com/ko/p/{slug}" if slug else "https://store.epicgames.com/ko/free-games",
        })
    return out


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


def fetch_steam_deals(limit: int = 15):
    url = "https://store.steampowered.com/api/featuredcategories/?cc=kr&l=korean"
    data = get_json(url)
    specials = data.get("specials", {}).get("items", [])
    top_sellers = data.get("top_sellers", {}).get("items", [])
    # Combine specials first, then discounted top sellers to get a rich KRW list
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
        img = it.get("large_capsule_image") or it.get("header_image") or f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{aid}/header.jpg"
        out.append({
            "id": f"steam-{aid}",
            "rank": rank,
            "store": "steam",
            "store_name": "스팀",
            "app_id": aid,
            "title": it.get("name"),
            "discount_percent": disc,
            "original_krw": orig,
            "sale_krw": sale,
            "players_now": players,
            "review_desc": review["desc"],
            "review_total": review["total"],
            "review_percent": review["percent"],
            "image": img,
            "url": f"https://store.steampowered.com/app/{aid}/",
        })
        rank += 1
        if len(out) >= limit:
            break
        time.sleep(0.15)
    return out


def main():
    payload = {
        "updated_at": datetime.now(KST).isoformat(timespec="seconds"),
        "free_games": fetch_epic_free(),
        "steam_deals": fetch_steam_deals(15),
    }
    out_path = Path("work/free-game-radar/latest_deals.json")
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"OK updated={payload['updated_at']} free={len(payload['free_games'])} steam_deals={len(payload['steam_deals'])}")
    for g in payload["free_games"]:
        print(f"  [FREE] {g['title']} (orig {g['original_krw']:,}원)")
    for d in payload["steam_deals"]:
        p = f"{d['players_now']:,}명" if d["players_now"] is not None else "-"
        rv = f"{d['review_desc']}({d['review_percent']}%)" if d["review_percent"] is not None else "-"
        print(f"  #{d['rank']:02d} {d['title']} -{d['discount_percent']}% {d['sale_krw']:,}원 | 동접 {p} | {rv}")


if __name__ == "__main__":
    main()
