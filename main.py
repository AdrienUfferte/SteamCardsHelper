import html
import json
import logging
import re
import urllib.parse
from collections import Counter

from steam_auth import login_with_cookies

MARKET_LISTINGS_BASE = "https://steamcommunity.com/market/listings"
STEAMCOMMUNITY_BASE = "https://steamcommunity.com"


def resolve_steam_id(session):
    response = session.get(f"{STEAMCOMMUNITY_BASE}/my/")
    response.raise_for_status()

    url_match = re.search(r"/profiles/(\d+)", response.url)
    if url_match:
        return url_match.group(1)

    html_match = re.search(r'g_steamID\s*=\s*"(\d+)"', response.text)
    if html_match:
        return html_match.group(1)

    raise RuntimeError("Unable to resolve SteamID from https://steamcommunity.com/my/")


def fetch_badges(session, steam_id):
    response = session.get(
        f"{STEAMCOMMUNITY_BASE}/profiles/{steam_id}/badges/",
        params={"l": "english"},
    )
    response.raise_for_status()

    rows = re.split(r'<div class="badge_row[^"]*">', response.text)
    badges = []
    seen = set()

    for row in rows[1:]:
        link_match = re.search(r"/gamecards/(\d+)([^\"']*)", row)
        if not link_match:
            continue

        appid = int(link_match.group(1))
        if appid in seen:
            continue

        border_match = re.search(r"border=([01])", link_match.group(2))
        if border_match and border_match.group(1) == "1":
            continue

        level_match = re.search(r"Level\s+(\d+)", row)
        if not level_match:
            continue

        name_match = re.search(r'class="badge_title"[^>]*>\s*([^<]+)', row)
        badge_name = html.unescape(name_match.group(1)).strip() if name_match else f"appid {appid}"

        badges.append(
            {
                "appid": appid,
                "level": int(level_match.group(1)),
                "name": badge_name,
            }
        )
        seen.add(appid)

    return badges


def fetch_game_card_hashes(session, steam_id, appid):
    response = session.get(
        f"{STEAMCOMMUNITY_BASE}/profiles/{steam_id}/gamecards/{appid}/",
        params={"l": "english"},
    )
    response.raise_for_status()

    hashes = []
    seen = set()
    pattern = rf"/market/listings/{appid}/([^\"'?#]+)"
    for match in re.findall(pattern, response.text):
        decoded = urllib.parse.unquote(match)
        if decoded in seen:
            continue
        hashes.append({"hash_name": decoded, "hash_name_encoded": match})
        seen.add(decoded)

    return hashes


def is_trading_card(description):
    item_type = (description.get("type") or "").lower()
    if "trading card" in item_type:
        return True

    for tag in description.get("tags", []):
        if tag.get("category") == "item_class" and "card" in (tag.get("name") or "").lower():
            return True

    return False


def fetch_inventory_card_counts(session, steam_id):
    counts = Counter()
    start_assetid = None

    while True:
        params = {"l": "english", "count": 5000}
        if start_assetid:
            params["start_assetid"] = start_assetid

        response = session.get(f"{STEAMCOMMUNITY_BASE}/inventory/{steam_id}/753/6", params=params)
        response.raise_for_status()
        data = response.json()

        descriptions = data.get("descriptions", [])
        desc_map = {
            (desc.get("classid"), desc.get("instanceid", "0")): desc for desc in descriptions
        }

        for asset in data.get("assets", []):
            key = (asset.get("classid"), asset.get("instanceid", "0"))
            description = desc_map.get(key)
            if not description or not is_trading_card(description):
                continue

            hash_name = description.get("market_hash_name") or description.get("market_name")
            if not hash_name:
                continue

            counts[hash_name] += int(asset.get("amount", 1))

        if not data.get("more"):
            break
        start_assetid = data.get("last_assetid")
        if not start_assetid:
            break

    return counts


def normalize_hash_name(value):
    if not value:
        return value
    return urllib.parse.unquote(value).strip()


def parse_buy_orders_from_data(data):
    orders = Counter()
    buy_orders = (
        data.get("buy_orders")
        or data.get("buyorders")
        or data.get("buy_order")
        or data.get("buy_order_list")
    )

    if not buy_orders:
        return orders

    entries = buy_orders.values() if isinstance(buy_orders, dict) else buy_orders

    for entry in entries:
        if not isinstance(entry, dict):
            continue

        quantity = None
        for key in ("quantity", "quantity_remaining", "qty"):
            if key in entry:
                try:
                    quantity = int(entry[key])
                except (TypeError, ValueError):
                    quantity = None
                break

        hash_name = entry.get("market_hash_name") or entry.get("hash_name")
        if not hash_name:
            for key in ("item_description", "description", "asset_description"):
                nested = entry.get(key)
                if isinstance(nested, dict):
                    hash_name = nested.get("market_hash_name") or nested.get("market_name")
                    if hash_name:
                        break

        if hash_name and quantity:
            orders[normalize_hash_name(hash_name)] += quantity

    return orders


def parse_buy_orders_from_html(page_text):
    match = re.search(r"var g_rgBuyOrders = (\{.*?\});", page_text, re.S)
    if not match:
        return Counter()

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return Counter()

    return parse_buy_orders_from_data({"buy_orders": data})


def fetch_market_buy_orders(session):
    orders = Counter()
    start = 0
    page_size = 100

    while True:
        response = session.get(
            f"{STEAMCOMMUNITY_BASE}/market/mylistings",
            params={"start": start, "count": page_size, "norender": 1},
        )
        response.raise_for_status()

        data = None
        try:
            data = response.json()
        except json.JSONDecodeError:
            break

        orders.update(parse_buy_orders_from_data(data))

        total = data.get("total_count")
        if total is None:
            break

        start += page_size
        if start >= total:
            break

    if not orders:
        response = session.get(f"{STEAMCOMMUNITY_BASE}/market/mylistings")
        response.raise_for_status()
        orders.update(parse_buy_orders_from_html(response.text))

    return orders


def build_buy_list(badges, session, steam_id, inventory_counts, buy_orders):
    items = []
    for badge in badges:
        if badge["level"] >= 5:
            continue

        cards = fetch_game_card_hashes(session, steam_id, badge["appid"])
        if not cards:
            continue

        sets_needed = 5 - badge["level"]

        for card in cards:
            hash_name = card["hash_name"]
            have_count = inventory_counts.get(hash_name, 0)
            order_count = buy_orders.get(hash_name, 0)
            needed = sets_needed - have_count - order_count

            if needed > 0:
                encoded = urllib.parse.quote(hash_name, safe="")
                items.append(
                    {
                        "hash_name": hash_name,
                        "quantity": needed,
                        "url": f"{MARKET_LISTINGS_BASE}/{badge['appid']}/{encoded}",
                        "badge_name": badge["name"],
                    }
                )

    return items


def write_buy_list(items, output_path="buy.txt"):
    with open(output_path, "w", encoding="utf-8") as f:
        for item in items:
            f.write(f"{item['quantity']}x {item['hash_name']}\n")
            f.write(f"{item['url']}\n")
            f.write("\n")


def main():
    session = login_with_cookies()
    steam_id = resolve_steam_id(session)

    logging.info("Fetching badges...")
    badges = fetch_badges(session, steam_id)

    logging.info("Fetching market buy orders...")
    buy_orders = fetch_market_buy_orders(session)

    logging.info("Fetching inventory card counts...")
    inventory_counts = fetch_inventory_card_counts(session, steam_id)

    logging.info("Building buy list...")
    items = build_buy_list(badges, session, steam_id, inventory_counts, buy_orders)
    write_buy_list(items)
    logging.info("Wrote buy list to buy.txt (%s items).", len(items))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    main()
