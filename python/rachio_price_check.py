#!/usr/bin/env python3
# A python script born out of the style of my eero and edgerouter checkers.
# Mostly trying to catch the valve monitoring on sale beacuse I'm cheap!
import argparse
import os
import re
import sys
import urllib.request

CONFIG_PATH = os.path.expanduser("~/.config/rachio_valve.conf")
URL = "https://rachio.com/products/valve-monitoring"

# The page no longer prints "$29.99" in its text (the visible price label is
# filled in by JavaScript). The price is only in the embedded structured data,
# as a quoted string with no dollar sign: "price": "29.99"
# Quoted-string values only, so object-valued ("price":{"amount":...}) and
# Shopify-style integer cents ("price":2999) are not picked up.
PRICE_RE = re.compile(r'"price"\s*:\s*"(\d+(?:\.\d+)?)"')


def find_prices(raw_html):
    """Return the sorted distinct prices found in the page, as "$X.XX" strings."""
    return sorted({f"${float(p):.2f}" for p in PRICE_RE.findall(raw_html)})


def fetch_latest_price():
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }
    req = urllib.request.Request(URL, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            raw_html = response.read().decode("utf-8", errors="ignore")
    except Exception as e:
        sys.stderr.write(f"Error fetching Rachio page: {e}\n")
        sys.exit(2)

    # Fail loudly rather than guess if the page ever carries more than one price
    prices = find_prices(raw_html)
    if len(prices) != 1:
        sys.stderr.write(
            f"Error: expected exactly one price on the page, found {prices or 'none'}\n"
        )
        sys.exit(2)

    return prices[0]


def read_stored_price():
    if not os.path.exists(CONFIG_PATH):
        return None

    try:
        with open(CONFIG_PATH, "r") as f:
            for line in f:
                if line.startswith("RACHIO_VALVE_PRICE="):
                    _, val = line.strip().split("=", 1)
                    return val.strip('"').strip("'")
    except (OSError, UnicodeDecodeError) as e:
        sys.stderr.write(f"Error reading {CONFIG_PATH}: {e}\n")
        sys.exit(2)

    # Damaged (e.g. by an interrupted write), not a first run: seeding it
    # with the current price would swallow the change it missed.
    sys.stderr.write(
        f"Error: {CONFIG_PATH} has no RACHIO_VALVE_PRICE; "
        "run with --update to reset it.\n"
    )
    sys.exit(2)


def write_config(price):
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        with open(CONFIG_PATH, "w") as f:
            f.write(f'RACHIO_VALVE_PRICE="{price}"\n')
    except OSError as e:
        sys.stderr.write(f"Error writing {CONFIG_PATH}: {e}\n")
        sys.exit(2)


def main():
    parser = argparse.ArgumentParser(
        description="Check for Rachio Valve Monitoring price changes via web scraping."
    )
    parser.add_argument(
        "-u",
        "--update",
        action="store_true",
        help="Update ~/.config/rachio_valve.conf to match the current online price.",
    )
    args = parser.parse_args()

    latest_price = fetch_latest_price()

    # If --update is passed, sync config to latest price and exit 0
    if args.update:
        write_config(latest_price)
        print(f"Updated {CONFIG_PATH} to {latest_price}")
        sys.exit(0)

    stored_price = read_stored_price()

    # First run: store current price silently and exit 0
    if stored_price is None:
        write_config(latest_price)
        sys.exit(0)

    # Compare prices
    if latest_price != stored_price:
        print(f"Rachio Valve Monitoring: {latest_price} (was {stored_price})")
        sys.exit(1)

    # Matching prices: exit silently with 0
    sys.exit(0)


if __name__ == "__main__":
    main()
