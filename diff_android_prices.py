#!/usr/bin/env python3
"""Compare current Google Play subscription prices against a snapshot, showing
before/after and percentage change per (subscription, region).

Usage:
    python diff_android_prices.py --config pricing.json --snapshot <path-to-snapshot>.json
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import set_ppp_pricing as m  # type: ignore


def regional_to_map(regional_configs: list[dict]) -> dict[str, tuple[float, str]]:
    """Convert a regionalConfigs list to {regionCode: (price, currencyCode)}."""
    out: dict[str, tuple[float, str]] = {}
    for cfg in regional_configs:
        region = cfg.get("regionCode")
        price = cfg.get("price") or {}
        currency = price.get("currencyCode")
        if region and currency:
            out[region] = (m.gp_money_to_float(price), currency)
    return out


def diff_one_sub(service, package: str, product: dict, snap_product: dict) -> None:
    name = product["name"]
    base_plan_id = product["android_base_plan_id"]
    print(f"\n=== {name}  ({product['android_product_id']} / {base_plan_id}) ===")

    sub = m.gp_get_subscription(service, package, product["android_product_id"])
    if not sub:
        print(f"  ! subscription not found in Play Console")
        return
    target = next((bp for bp in sub.get("basePlans", []) if bp.get("basePlanId") == base_plan_id), None)
    if not target:
        print(f"  ! base plan {base_plan_id} not found")
        return

    old_prices = regional_to_map(snap_product.get("regional_configs", []))
    new_prices = regional_to_map(target.get("regionalConfigs", []))

    all_regions = sorted(set(old_prices) | set(new_prices))
    print(f"{'CC':<4}{'Cur':<5}{'Before':>12}{'After':>12}{'%Δ':>8}")
    print("-" * 45)
    n_changed = 0
    for region in all_regions:
        old = old_prices.get(region)
        new = new_prices.get(region)
        currency = (new or old)[1] if (new or old) else "?"
        old_p = old[0] if old else None
        new_p = new[0] if new else None
        old_s = f"{old_p:.2f}" if old_p is not None else "-"
        new_s = f"{new_p:.2f}" if new_p is not None else "-"
        if old_p and new_p and old_p > 0:
            pct = (new_p - old_p) / old_p * 100
            pct_s = f"{pct:+.0f}%"
            tag = ""
            if abs(pct) >= 1:
                n_changed += 1
                tag = "▼" if pct < 0 else "▲"
        else:
            pct_s = "-"
            tag = "new" if new_p else ("gone" if old_p else "")
        print(f"{region:<4}{currency:<5}{old_s:>12}{new_s:>12}{pct_s:>8} {tag}")
    print(f"\n  changed: {n_changed} of {len([r for r in all_regions if r in old_prices and r in new_prices])}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--snapshot", required=True, help="path to an Android snapshot JSON file")
    args = parser.parse_args()

    if not m.google_credentials_available():
        print("! Google Play credentials not configured (GOOGLE_PLAY_CREDS_PATH)")
        return 1

    config = json.loads(Path(args.config).read_text())
    snapshot = json.loads(Path(args.snapshot).read_text())
    if "android_package" not in snapshot:
        print("! snapshot is not Android")
        return 1

    service = m.google_service()
    package = snapshot["android_package"]
    for product in config["products"]:
        snap_product = next((p for p in snapshot["products"] if p["name"] == product["name"]), None)
        if not snap_product:
            print(f"\n=== {product['name']}: no snapshot data, skipping ===")
            continue
        diff_one_sub(service, package, product, snap_product)
    return 0


if __name__ == "__main__":
    sys.exit(main())
