#!/usr/bin/env python3
"""Compare current iOS subscription prices against a snapshot, showing before/after and
percentage change per (subscription, territory).

Resolves price values from the local price-point cache (the per-territory JSON files
under the shared cache directory) so it doesn't need to fetch the price-tier-to-amount
mapping from Apple again.

Usage:
    python diff_ios_prices.py --config pricing.json --snapshot <path-to-snapshot>.json
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import set_ppp_pricing as m  # type: ignore

CACHE_ROOT = m.CACHE_DIR / "ios"


def build_price_lookup(sub_name: str | None = None) -> dict[str, dict[str, tuple[float, str]]]:
    """Return {iso3: {tier_p: (customerPrice, currency)}}. The mapping is universal across
    subscriptions (tier `p` resolves to the same price regardless of which sub), so we
    use the first available cache directory."""
    out: dict[str, dict[str, tuple[float, str]]] = {}
    candidates: list[Path] = []
    if sub_name and (CACHE_ROOT / sub_name).exists():
        candidates.append(CACHE_ROOT / sub_name)
    for sub_dir in CACHE_ROOT.iterdir() if CACHE_ROOT.exists() else []:
        if sub_dir.is_dir() and sub_dir not in candidates:
            candidates.append(sub_dir)
    for sub_dir in candidates:
        for cache_file in sub_dir.glob("*.json"):
            data = json.loads(cache_file.read_text())
            iso3 = data["territory"]
            currency = data["currency"]
            if iso3 in out:
                continue  # already populated from a higher-priority cache dir
            tier_to_price: dict[str, tuple[float, str]] = {}
            for pp in data["price_points"]:
                try:
                    decoded = m._decode_pp_id(pp["id"])
                    tier_to_price[decoded["p"]] = (float(pp["attributes"]["customerPrice"]), currency)
                except Exception:
                    continue
            out[iso3] = tier_to_price
    return out


def latest_per_territory(prices: list[dict]) -> dict[str, str]:
    """Return {iso3: price_point_id} for the *active new-subscriber price*. Apple stores
    multiple subscriptionPrices entries per territory; we want only slot `p=0` (the new
    subscriber price), not `p=1` (which is a secondary/preserved slot that doesn't
    change when we POST a new price)."""
    out: dict[str, str] = {}
    for entry in prices:
        # Decode the subscriptionPrice ID — encoded JSON `{a, c, d, p}` where p is the slot index.
        sp_id = entry.get("id", "")
        try:
            decoded_sp = m._decode_pp_id(sp_id)
        except Exception:
            continue
        if str(decoded_sp.get("p", "")) != "0":
            continue
        rels = entry.get("relationships", {})
        terr = rels.get("territory", {}).get("data", {}).get("id")
        pp_id = rels.get("subscriptionPricePoint", {}).get("data", {}).get("id")
        if terr and pp_id:
            out[terr] = pp_id
    return out


def diff_one_sub(token: str, snapshot_product: dict, lookup: dict[str, dict[str, tuple[float, str]]]) -> None:
    sub_name = snapshot_product["name"]
    sub_id = snapshot_product["asc_subscription_id"]
    print(f"\n=== {sub_name}  ({snapshot_product['ios_subscription_id']}) ===")

    # OLD (from snapshot): slot p=0 only
    old_pp_ids = latest_per_territory([
        {
            "id": e["subscription_price_id"],
            "relationships": {
                "territory": {"data": {"id": e["territory"]}},
                "subscriptionPricePoint": {"data": {"id": e["price_point_id"]}},
            }
        }
        for e in snapshot_product["prices"]
    ])

    # NEW (from current ASC state)
    current = m.asc_get_current_prices(token, sub_id)
    new_pp_ids = latest_per_territory(current)

    # Resolve each side to (price, currency)
    def resolve(iso3: str, pp_id: str) -> tuple[float | None, str | None]:
        try:
            tier = m._decode_pp_id(pp_id)["p"]
        except Exception:
            return (None, None)
        if iso3 not in lookup or tier not in lookup[iso3]:
            return (None, None)
        return lookup[iso3][tier]

    rows: list[tuple[str, str, float | None, float | None, float | None]] = []
    all_iso = sorted(set(old_pp_ids) | set(new_pp_ids))
    for iso3 in all_iso:
        old_price, old_cur = resolve(iso3, old_pp_ids.get(iso3, ""))
        new_price, new_cur = resolve(iso3, new_pp_ids.get(iso3, ""))
        currency = new_cur or old_cur or "?"
        pct = None
        if old_price and new_price and old_price > 0:
            pct = (new_price - old_price) / old_price * 100
        rows.append((iso3, currency, old_price, new_price, pct))

    # Print: header + only territories we have data for + sort by territory
    print(f"{'CC':<4}{'Cur':<5}{'Before':>12}{'After':>12}{'%Δ':>8}")
    print("-" * 45)
    n_changed = 0
    for iso3, cur, old, new, pct in rows:
        if old is None and new is None:
            continue
        old_s = f"{old:.2f}" if old is not None else "-"
        new_s = f"{new:.2f}" if new is not None else "-"
        if pct is None:
            pct_s = "-"
            tag = ""
        else:
            pct_s = f"{pct:+.0f}%"
            if abs(pct) >= 1:
                n_changed += 1
                tag = "▼" if pct < 0 else "▲"
            else:
                tag = ""
        print(f"{iso3:<4}{cur:<5}{old_s:>12}{new_s:>12}{pct_s:>8} {tag}")
    print(f"\n  changed: {n_changed} of {len([r for r in rows if r[2] is not None and r[3] is not None])}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--snapshot", required=True, help="path to an iOS snapshot JSON file")
    args = parser.parse_args()

    if not m.asc_credentials_available():
        print("! App Store Connect credentials not configured (ASC_KEY_ID, ASC_ISSUER_ID, ASC_API_KEY_PATH)")
        return 1

    config = json.loads(Path(args.config).read_text())
    snapshot = json.loads(Path(args.snapshot).read_text())
    if "ios_bundle_id" not in snapshot:
        print("! snapshot is not iOS")
        return 1

    token = m.asc_jwt()
    for product in config["products"]:
        sub_name = product["name"]
        snap_product = next((p for p in snapshot["products"] if p["name"] == sub_name), None)
        if not snap_product:
            print(f"\n=== {sub_name}: no snapshot data, skipping ===")
            continue
        lookup = build_price_lookup(sub_name)
        if not lookup:
            print(f"\n=== {sub_name}: no cache at {CACHE_ROOT / sub_name}, skipping ===")
            continue
        diff_one_sub(token, snap_product, lookup)

    return 0


if __name__ == "__main__":
    sys.exit(main())
