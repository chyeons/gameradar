#!/usr/bin/env python3
"""Fetch live Korean-KRW free games (Epic) and top Steam specials for GameRadar."""
import json
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

KST = timezone(timedelta(hours=9))
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"}


def get_json(url: str):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=15) as r:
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
        out.append({
            "store": "epic",
            "title": el.get("title"),
            "original_krw": orig,
            "end_date": first_offer.get("endDate"),
            "url": f"https://store.epicgames.com/ko/p/{slug}" if slug else "https://store.epicgames.com/ko/free-games",
        })
    return out


def fetch_steam_deals(limit: int = 10):
    url = "https://store.steampowered.com/api/featuredcategories/?cc=kr&l=korean"
    data = get_json(url)
    items = data.get("specials", {}).get("items", [])
    seen = set()
    out = []
    for it in items:
        aid = it.get("id")
        if aid in seen or it.get("discount_percent", 0) < 20:
            continue
        seen.add(aid)
        out.append({
            "store": "steam",
            "app_id": aid,
            "title": it.get("name"),
            "discount_percent": it.get("discount_percent"),
            "original_krw": (it.get("original_price") or 0) // 100,
            "sale_krw": (it.get("final_price") or 0) // 100,
            "url": f"https://store.steampowered.com/app/{aid}/",
        })
        if len(out) >= limit:
            break
    return out


def main():
    payload = {
        "updated_at": datetime.now(KST).isoformat(timespec="seconds"),
        "free_games": fetch_epic_free(),
        "steam_deals": fetch_steam_deals(10),
    }
    out_path = Path("work/free-game-radar/latest_deals.json")
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"OK updated={payload['updated_at']} free={len(payload['free_games'])} steam_deals={len(payload['steam_deals'])}")
    for g in payload["free_games"]:
        print(f"  [FREE] {g['title']} (orig {g['original_krw']:,}원)")
    for d in payload["steam_deals"][:5]:
        print(f"  [DEAL] {d['title']} -{d['discount_percent']}% ({d['original_krw']:,} -> {d['sale_krw']:,}원)")


if __name__ == "__main__":
    main()
