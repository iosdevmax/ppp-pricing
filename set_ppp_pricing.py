#!/usr/bin/env python3
"""
Set per-territory subscription prices in App Store Connect and Google Play
using a curated PPP-style tier table.

Dry-run by default. Pass --apply to actually write changes.

Usage:
    python set_ppp_pricing.py --config pricing.json
    python set_ppp_pricing.py --config pricing.json --platform ios --apply
    python set_ppp_pricing.py --config pricing.json --platform android --apply

Config file (pricing.json):
{
  "ios_bundle_id": "com.example.app",
  "android_package": "com.example.app",
  "products": [
    {
      "name": "weekly",
      "ios_subscription_id": "com.example.app.weekly",
      "android_product_id": "weekly_subscription",
      "android_base_plan_id": "weekly",
      "base_usd": 5.99
    }
  ]
}

Credentials are read from environment variables, with a fallback to
`~/.config/ppp-pricing/credentials.json`:

    ASC_KEY_ID            - App Store Connect API key ID (e.g. "ABCD123456")
    ASC_ISSUER_ID         - App Store Connect issuer UUID
    ASC_API_KEY_PATH      - Path to the .p8 private key file
    GOOGLE_PLAY_CREDS_PATH - Path to the Google Play service-account JSON

The fallback file (if env vars not set) should look like:
    {
      "asc_key_id": "ABCD123456",
      "asc_issuer_id": "57246542-...",
      "asc_api_key_path": "/path/to/AuthKey_ABCD123456.p8",
      "google_play_creds_path": "/path/to/play-service-account.json"
    }
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------- Paths & credential resolution ----------

PPP_TIERS_FILE = Path(__file__).parent / "ppp_tiers.json"

# Cache (price-point lookups, universal across apps) lives in XDG cache.
# Snapshots (per-app pre-apply state) live in XDG data dir, scoped by bundle id.
CACHE_DIR = Path(
    os.environ.get("PPP_CACHE_DIR")
    or (Path.home() / ".cache" / "ppp-pricing")
)
SNAPSHOTS_ROOT = Path(
    os.environ.get("PPP_SNAPSHOTS_DIR")
    or (Path.home() / ".local" / "share" / "ppp-pricing" / "snapshots")
)

CREDS_FALLBACK_PATH = Path.home() / ".config" / "ppp-pricing" / "credentials.json"


def _load_creds_fallback() -> dict:
    if CREDS_FALLBACK_PATH.exists():
        try:
            return json.loads(CREDS_FALLBACK_PATH.read_text())
        except Exception:
            return {}
    return {}


_creds_cache: dict | None = None


def _creds() -> dict:
    global _creds_cache
    if _creds_cache is None:
        _creds_cache = _load_creds_fallback()
    return _creds_cache


def asc_key_id() -> str:
    val = os.environ.get("ASC_KEY_ID") or _creds().get("asc_key_id")
    if not val:
        raise RuntimeError(
            "ASC_KEY_ID not set (env var or credentials fallback). "
            f"See README or place a credentials file at {CREDS_FALLBACK_PATH}."
        )
    return val


def asc_issuer_id() -> str:
    val = os.environ.get("ASC_ISSUER_ID") or _creds().get("asc_issuer_id")
    if not val:
        raise RuntimeError("ASC_ISSUER_ID not set (env var or credentials fallback).")
    return val


def asc_key_path() -> Path:
    val = os.environ.get("ASC_API_KEY_PATH") or _creds().get("asc_api_key_path")
    if not val:
        raise RuntimeError("ASC_API_KEY_PATH not set (env var or credentials fallback).")
    return Path(val).expanduser()


def google_play_creds_path() -> Path:
    val = os.environ.get("GOOGLE_PLAY_CREDS_PATH") or _creds().get("google_play_creds_path")
    if not val:
        raise RuntimeError("GOOGLE_PLAY_CREDS_PATH not set (env var or credentials fallback).")
    return Path(val).expanduser()


def asc_credentials_available() -> bool:
    try:
        return asc_key_path().exists() and bool(asc_key_id()) and bool(asc_issuer_id())
    except RuntimeError:
        return False


def google_credentials_available() -> bool:
    try:
        return google_play_creds_path().exists()
    except RuntimeError:
        return False


# ---------- PPP table ----------

def load_ppp_table() -> tuple[dict[str, float], float]:
    """Returns (country_to_coefficient, default_coefficient)."""
    data = json.loads(PPP_TIERS_FILE.read_text())
    mapping: dict[str, float] = {}
    for coef_str, tier in data["tiers"].items():
        coef = float(coef_str)
        for country in tier["countries"]:
            mapping[country.upper()] = coef
    return mapping, float(data["_default_coefficient"])


# ---------- App Store Connect ----------

def asc_jwt() -> str:
    import jwt  # type: ignore
    key = asc_key_path().read_text()
    now = int(time.time())
    payload = {
        "iss": asc_issuer_id(),
        "iat": now,
        "exp": now + 60 * 15,
        "aud": "appstoreconnect-v1",
    }
    return jwt.encode(payload, key, algorithm="ES256", headers={"kid": asc_key_id()})


def asc_get(path: str, token: str, params: dict[str, Any] | None = None) -> dict:
    import requests  # type: ignore
    url = f"https://api.appstoreconnect.apple.com{path}"
    backoff = 2.0
    for attempt in range(6):
        r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, params=params, timeout=30)
        if r.status_code == 429 or r.status_code >= 500:
            print(f"  [retry] GET {path} -> {r.status_code}, sleeping {backoff}s (attempt {attempt+1}/6)", flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"ASC GET {path} -> {r.status_code}: {r.text[:500]}")
        return r.json()
    raise RuntimeError(f"ASC GET {path} -> retries exhausted")


def asc_post(path: str, token: str, body: dict) -> dict:
    import requests  # type: ignore
    url = f"https://api.appstoreconnect.apple.com{path}"
    backoff = 2.0
    for attempt in range(6):
        r = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=30,
        )
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"ASC POST {path} -> {r.status_code}: {r.text[:500]}")
        return r.json() if r.text else {}
    raise RuntimeError(f"ASC POST {path} -> retries exhausted")


def asc_find_subscription_id(token: str, bundle_id: str, product_id: str) -> str | None:
    """Find a subscription's ASC internal ID from its product_id (e.g. com.example.app.weekly)."""
    apps = asc_get("/v1/apps", token, params={"filter[bundleId]": bundle_id})
    if not apps["data"]:
        raise RuntimeError(f"No app found with bundle id {bundle_id}")
    app_id = apps["data"][0]["id"]

    groups = asc_get(f"/v1/apps/{app_id}/subscriptionGroups", token, params={"limit": 200})
    for group in groups["data"]:
        gid = group["id"]
        subs = asc_get(
            f"/v1/subscriptionGroups/{gid}/subscriptions",
            token,
            params={"limit": 200},
        )
        for sub in subs["data"]:
            if sub["attributes"]["productId"] == product_id:
                return sub["id"]
    return None


def _decode_pp_id(pp_id: str) -> dict:
    """Decode an ASC price point ID — base64-encoded JSON `{s, t, p}` (subscription, territory, tier)."""
    import base64
    pad = "=" * (-len(pp_id) % 4)
    return json.loads(base64.b64decode(pp_id + pad).decode())


def _encode_pp_id(payload: dict) -> str:
    """Re-encode a `{s, t, p}` payload as a base64 ASC price point ID (no padding)."""
    import base64
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.b64encode(raw).rstrip(b"=").decode()


def asc_derive_pricepoints_for_sub(
    source: dict[str, list[dict]],
    new_subscription_id: str,
) -> dict[str, list[dict]]:
    """Generate a {territory: [pps]} cache for a different subscription by substituting
    the `s` (subscription ID) field in each price point ID. Apple's price values per
    (territory, tier) are identical across subscriptions in the same group — only the
    embedded subscription ID differs — so this avoids paying for redundant fetches."""
    out: dict[str, list[dict]] = {}
    for territory, pps in source.items():
        new_pps: list[dict] = []
        for pp in pps:
            try:
                payload = _decode_pp_id(pp["id"])
                payload["s"] = new_subscription_id
                new_pps.append({**pp, "id": _encode_pp_id(payload)})
            except Exception:
                continue
        out[territory] = new_pps
    return out


def asc_derive_pricepoints_for_territory(
    source_pps: list[dict],
    new_territory_iso3: str,
) -> list[dict]:
    """Generate a list of price points for a new territory by substituting the `t` field
    in each ID. Apple's price values are identical across territories sharing a currency
    (e.g., AT and DE both use EUR with the same price tiers) — verified empirically that
    Apple accepts derived IDs for POSTs."""
    out: list[dict] = []
    for pp in source_pps:
        try:
            payload = _decode_pp_id(pp["id"])
            payload["t"] = new_territory_iso3
            out.append({**pp, "id": _encode_pp_id(payload)})
        except Exception:
            continue
    return out


def asc_fetch_territory_pricepoints(
    token: str,
    subscription_id: str,
    territory_iso3: str,
    target_local: float | None = None,
) -> tuple[list[dict], str | None]:
    """Fetch all price points for one territory with smart pagination — stops once we've
    bracketed `target_local`. Returns (price_points, currency_code)."""
    out: list[dict] = []
    currency: str | None = None
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {
            "filter[territory]": territory_iso3,
            "limit": 200,
            "include": "territory",
        }
        if cursor:
            params["cursor"] = cursor
        resp = asc_get(f"/v1/subscriptions/{subscription_id}/pricePoints", token, params=params)
        if currency is None:
            for inc in resp.get("included", []):
                if inc.get("type") == "territories" and inc.get("id") == territory_iso3:
                    currency = inc.get("attributes", {}).get("currency")
                    break
        page_data = resp.get("data", [])
        out.extend(page_data)
        if target_local is not None and page_data:
            max_price = 0.0
            for p in page_data:
                try:
                    max_price = max(max_price, float(p["attributes"]["customerPrice"]))
                except (KeyError, TypeError, ValueError):
                    pass
            if max_price >= target_local * 1.5:
                break
        next_link = resp.get("links", {}).get("next")
        if not next_link or "cursor=" not in next_link:
            break
        cursor = next_link.split("cursor=")[1].split("&")[0]
    return out, currency


def asc_fetch_all_price_points(
    token: str,
    subscription_id: str,
) -> tuple[dict[str, list[dict]], dict[str, str]]:
    """Fetch ALL price points for a subscription across ALL territories in one paginated
    sweep. Returns ({territory_iso3: [price_points]}, {territory_iso3: currency_code}).

    This is the canonical API call to make ONCE per subscription, replacing per-territory
    fetches that hammer Apple's `pricePoints` endpoint with hundreds of small queries."""
    pp_by_territory: dict[str, list[dict]] = {}
    currency_by_territory: dict[str, str] = {}
    cursor: str | None = None
    page = 0
    while True:
        page += 1
        params: dict[str, Any] = {"limit": 200, "include": "territory"}
        if cursor:
            params["cursor"] = cursor
        t0 = time.time()
        resp = asc_get(f"/v1/subscriptions/{subscription_id}/pricePoints", token, params=params)
        elapsed = time.time() - t0
        n_data = len(resp.get("data", []))
        for pp in resp.get("data", []):
            terr = pp.get("relationships", {}).get("territory", {}).get("data", {}).get("id")
            if terr:
                pp_by_territory.setdefault(terr, []).append(pp)
        for inc in resp.get("included", []):
            if inc.get("type") == "territories":
                tid = inc.get("id")
                cur = inc.get("attributes", {}).get("currency")
                if tid and cur:
                    currency_by_territory[tid] = cur
        print(f"  page {page}: {n_data} entries in {elapsed:.1f}s (running total: {sum(len(v) for v in pp_by_territory.values())} pps across {len(pp_by_territory)} territories)", flush=True)
        next_link = resp.get("links", {}).get("next")
        if not next_link or "cursor=" not in next_link:
            break
        cursor = next_link.split("cursor=")[1].split("&")[0]
    return pp_by_territory, currency_by_territory


def asc_list_territory_price_points(
    token: str,
    subscription_id: str,
    territory_code: str,
    target_local: float | None = None,
) -> tuple[list[dict], str | None]:
    """Per-territory price-point fetch with smart pagination. Apple sorts ascending and
    a single territory can have 200-800+ price points. If `target_local` is given, stop
    paginating once the page's max price exceeds 1.5× target (gives enough headroom to
    bracket the closest match without fetching all pages). Returns (price_points, currency)."""
    out: list[dict] = []
    currency: str | None = None
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {
            "filter[territory]": territory_code,
            "limit": 200,
            "include": "territory",
        }
        if cursor:
            params["cursor"] = cursor
        resp = asc_get(f"/v1/subscriptions/{subscription_id}/pricePoints", token, params=params)
        if currency is None:
            for inc in resp.get("included", []):
                if inc.get("type") == "territories" and inc.get("id") == territory_code:
                    currency = inc.get("attributes", {}).get("currency")
                    break
        page_data = resp.get("data", [])
        out.extend(page_data)

        if target_local is not None and page_data:
            max_price = 0.0
            for p in page_data:
                try:
                    max_price = max(max_price, float(p["attributes"]["customerPrice"]))
                except (KeyError, TypeError, ValueError):
                    pass
            if max_price >= target_local * 1.5:
                break

        next_link = resp.get("links", {}).get("next")
        if not next_link or "cursor=" not in next_link:
            break
        cursor = next_link.split("cursor=")[1].split("&")[0]
    return out, currency


def asc_pick_closest_price_point(price_points: list[dict], currency: str, target_usd: float) -> dict | None:
    """Pick a price point whose USD-equivalent is at-or-just-below target_usd. Falls back
    to the nearest above-target if no points are <= target. Biasing under-target gives users
    a slight discount AND lowers Apple's auto-derived yearly floor (8x weekly rule), giving
    yearly subscriptions more room for PPP discounting."""
    if not price_points or not currency:
        return None
    fx = USD_TO_LOCAL.get(currency, 1.0 if currency == "USD" else None)
    if fx is None:
        return None

    def usd_value(p: dict) -> float:
        try:
            local = float(p["attributes"]["customerPrice"])
            return local / fx
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return 0.0

    under = [p for p in price_points if usd_value(p) <= target_usd]
    if under:
        return max(under, key=usd_value)
    return min(price_points, key=lambda p: usd_value(p) - target_usd)


def asc_get_current_prices(token: str, subscription_id: str) -> list[dict]:
    """Fetch the current scheduled subscriptionPrices for a subscription (one per territory)."""
    out: list[dict] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 200, "include": "subscriptionPricePoint,territory"}
        if cursor:
            params["cursor"] = cursor
        resp = asc_get(f"/v1/subscriptions/{subscription_id}/prices", token, params=params)
        out.extend(resp["data"])
        next_link = resp.get("links", {}).get("next")
        if not next_link or "cursor=" not in next_link:
            break
        cursor = next_link.split("cursor=")[1].split("&")[0]
    return out


def asc_set_price(token: str, subscription_id: str, price_point_id: str, territory_code: str) -> None:
    body = {
        "data": {
            "type": "subscriptionPrices",
            "relationships": {
                "subscription": {"data": {"id": subscription_id, "type": "subscriptions"}},
                "subscriptionPricePoint": {"data": {"id": price_point_id, "type": "subscriptionPricePoints"}},
                "territory": {"data": {"id": territory_code, "type": "territories"}},
            },
        }
    }
    asc_post("/v1/subscriptionPrices", token, body)


# Apple uses 3-letter ISO codes; our PPP table uses 2-letter. Map 2 -> 3.
ISO2_TO_ISO3 = {
    "AR": "ARG", "EG": "EGY", "PK": "PAK", "BD": "BGD", "NG": "NGA", "KE": "KEN",
    "LK": "LKA", "NP": "NPL", "MM": "MMR", "GH": "GHA", "ET": "ETH", "TZ": "TZA",
    "UG": "UGA", "BO": "BOL", "VE": "VEN",
    "IN": "IND", "VN": "VNM", "PH": "PHL", "ID": "IDN", "UA": "UKR", "MA": "MAR",
    "DZ": "DZA", "TN": "TUN", "JO": "JOR", "LB": "LBN", "IQ": "IRQ", "AM": "ARM",
    "GE": "GEO", "AZ": "AZE", "UZ": "UZB", "KZ": "KAZ", "MN": "MNG",
    "BR": "BRA", "TR": "TUR", "TH": "THA", "MY": "MYS", "CO": "COL", "PE": "PER",
    "EC": "ECU", "DO": "DOM", "PY": "PRY", "RO": "ROU", "BG": "BGR", "RS": "SRB",
    "MK": "MKD", "BA": "BIH", "AL": "ALB", "MD": "MDA",
    "MX": "MEX", "ZA": "ZAF", "CL": "CHL", "UY": "URY", "CR": "CRI", "PA": "PAN",
    "PL": "POL", "HU": "HUN", "HR": "HRV", "GR": "GRC", "PT": "PRT", "CZ": "CZE",
    "SK": "SVK", "LT": "LTU", "LV": "LVA", "EE": "EST", "SI": "SVN", "MT": "MLT",
    "CY": "CYP",
    "KR": "KOR", "JP": "JPN", "TW": "TWN", "ES": "ESP", "IT": "ITA", "IL": "ISR",
    "SA": "SAU", "AE": "ARE", "QA": "QAT", "KW": "KWT", "BH": "BHR", "OM": "OMN",
    "US": "USA", "CA": "CAN", "GB": "GBR", "AU": "AUS", "NZ": "NZL", "FR": "FRA",
    "DE": "DEU", "NL": "NLD", "BE": "BEL", "AT": "AUT", "IE": "IRL", "SG": "SGP",
    "HK": "HKG",
    "CH": "CHE", "NO": "NOR", "DK": "DNK", "SE": "SWE", "FI": "FIN", "IS": "ISL",
    "LU": "LUX",
}


# ---------- Google Play ----------

def google_service():
    from google.oauth2 import service_account  # type: ignore
    from googleapiclient.discovery import build  # type: ignore
    creds = service_account.Credentials.from_service_account_file(
        str(google_play_creds_path()),
        scopes=["https://www.googleapis.com/auth/androidpublisher"],
    )
    return build("androidpublisher", "v3", credentials=creds, cache_discovery=False)


def gp_get_subscription(service, package_name: str, product_id: str) -> dict | None:
    try:
        return (
            service.monetization()
            .subscriptions()
            .get(packageName=package_name, productId=product_id)
            .execute()
        )
    except Exception as e:
        if "404" in str(e):
            return None
        raise


def gp_price_to_money(amount: float, currency: str) -> dict:
    """Convert a float price to Google's Money proto (units + nanos)."""
    units = int(amount)
    nanos = int(round((amount - units) * 1_000_000_000))
    return {"currencyCode": currency, "units": str(units), "nanos": nanos}


def gp_money_to_float(money: dict) -> float:
    """Inverse of gp_price_to_money."""
    units = int(money.get("units", "0"))
    nanos = money.get("nanos", 0) or 0
    return units + nanos / 1_000_000_000


def gp_convert_region_prices(service, package_name: str, base_usd: float) -> tuple[dict[str, tuple[str, float, bool]], str]:
    """Use Google's `convertRegionPrices` to get the canonical (currency, amount, is_integer_only)
    for each region given a base USD price. `is_integer_only` is True when Google's canonical
    response uses zero nanos (XOF, XAF, JPY, KRW, etc.). Returns (mapping, regionVersion)."""
    body = {"price": gp_price_to_money(base_usd, "USD")}
    resp = service.monetization().convertRegionPrices(packageName=package_name, body=body).execute()
    out: dict[str, tuple[str, float, bool]] = {}
    for region, entry in resp.get("convertedRegionPrices", {}).items():
        price = entry.get("price", {})
        currency = price.get("currencyCode")
        if currency:
            amount = gp_money_to_float(price)
            is_integer = (price.get("nanos", 0) or 0) == 0 and int(price.get("units", "0")) > 0
            out[region] = (currency, amount, is_integer)
    region_version = resp.get("regionVersion", {}).get("version", "2022/02")
    return out, region_version


def gp_set_regional_prices(
    service,
    package_name: str,
    product_id: str,
    base_plan_id: str,
    base_usd: float,
    coefficient_by_region: dict[str, float],
    default_coefficient: float,
) -> tuple[int, str]:
    """Patch regional prices using Google's canonical conversion + our PPP coefficients.

    Calls `convertRegionPrices` to get the canonical (currency, amount) per region for
    `base_usd`, then scales each region by its PPP coefficient and charm-rounds.

    Returns (updated_count, region_version_used).
    """
    sub = gp_get_subscription(service, package_name, product_id)
    if not sub:
        raise RuntimeError(f"Google Play subscription {product_id} not found")
    base_plans = sub.get("basePlans", [])
    target = next((bp for bp in base_plans if bp.get("basePlanId") == base_plan_id), None)
    if not target:
        raise RuntimeError(f"Base plan {base_plan_id} not found on {product_id}")

    canonical, region_version = gp_convert_region_prices(service, package_name, base_usd)

    new_configs: list[dict] = []
    for region, (currency, canonical_amount, is_integer_only) in canonical.items():
        coef = coefficient_by_region.get(region, default_coefficient)
        scaled = canonical_amount * coef
        if is_integer_only:
            # Match Google's canonical precision — last-digit "9" charm if big enough.
            rounded = float(int(scaled))
            if rounded >= 100:
                rounded = float(int(scaled / 10) * 10 - 1)
        else:
            rounded = charm_round(scaled, currency)
        new_configs.append({
            "regionCode": region,
            "newSubscriberAvailability": True,
            "price": gp_price_to_money(rounded, currency),
        })

    target["regionalConfigs"] = new_configs
    service.monetization().subscriptions().patch(
        packageName=package_name,
        productId=product_id,
        updateMask="basePlans",
        regionsVersion_version=region_version,
        body=sub,
    ).execute()
    return len(new_configs), region_version


def gp_take_snapshot(config: dict, output_path: Path) -> None:
    """Capture each base plan's current regionalConfigs to a JSON file."""
    print(f"\n[snapshot] capturing current Android regional configs…")
    service = google_service()
    package = config["android_package"]
    snapshot: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "android_package": package,
        "products": [],
    }
    for product in config["products"]:
        product_id = product["android_product_id"]
        base_plan_id = product["android_base_plan_id"]
        sub = gp_get_subscription(service, package, product_id)
        if not sub:
            print(f"  ! {product_id}: not found, skipping")
            continue
        target = next((bp for bp in sub.get("basePlans", []) if bp.get("basePlanId") == base_plan_id), None)
        if not target:
            print(f"  ! {product_id}: base plan {base_plan_id} not found, skipping")
            continue
        regional = target.get("regionalConfigs", [])
        snapshot["products"].append({
            "name": product["name"],
            "android_product_id": product_id,
            "android_base_plan_id": base_plan_id,
            "regional_configs": regional,
        })
        print(f"  {product_id}/{base_plan_id}: captured {len(regional)} regional configs")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(snapshot, indent=2))
    print(f"  saved -> {output_path}")


def gp_restore_from_snapshot(snapshot_path: Path) -> None:
    """Restore each base plan's regionalConfigs from a snapshot file (patches back)."""
    print(f"\n[restore] restoring Android regional configs from {snapshot_path}…")
    snapshot = json.loads(snapshot_path.read_text())
    service = google_service()
    package = snapshot["android_package"]
    for product in snapshot["products"]:
        product_id = product["android_product_id"]
        base_plan_id = product["android_base_plan_id"]
        sub = gp_get_subscription(service, package, product_id)
        if not sub:
            print(f"  ! {product_id}: not found, skipping")
            continue
        target = next((bp for bp in sub.get("basePlans", []) if bp.get("basePlanId") == base_plan_id), None)
        if not target:
            print(f"  ! {product_id}: base plan {base_plan_id} not found, skipping")
            continue
        target["regionalConfigs"] = product["regional_configs"]
        # Probe a region version from convertRegionPrices to ensure compatibility.
        _, region_version = gp_convert_region_prices(service, package, 1.0)
        service.monetization().subscriptions().patch(
            packageName=package,
            productId=product_id,
            updateMask="basePlans",
            regionsVersion_version=region_version,
            body=sub,
        ).execute()
        print(f"  restored {product_id}/{base_plan_id} ({len(product['regional_configs'])} configs)")


# ---------- Currency rules (for Google Play, since it accepts arbitrary amounts) ----------

# Country -> currency code. Trimmed list — extend as needed.
COUNTRY_CURRENCY = {
    "US": "USD", "CA": "CAD", "GB": "GBP", "AU": "AUD", "NZ": "NZD",
    "FR": "EUR", "DE": "EUR", "NL": "EUR", "BE": "EUR", "AT": "EUR", "IE": "EUR",
    "ES": "EUR", "IT": "EUR", "PT": "EUR", "GR": "EUR", "FI": "EUR", "LU": "EUR",
    "MT": "EUR", "CY": "EUR", "EE": "EUR", "LV": "EUR", "LT": "EUR", "SK": "EUR",
    "SI": "EUR", "HR": "EUR",
    "CH": "CHF", "NO": "NOK", "DK": "DKK", "SE": "SEK", "IS": "ISK",
    "PL": "PLN", "CZ": "CZK", "HU": "HUF", "RO": "RON", "BG": "BGN", "RS": "RSD",
    "MK": "MKD", "BA": "BAM", "AL": "ALL", "MD": "MDL", "UA": "UAH",
    "JP": "JPY", "KR": "KRW", "TW": "TWD", "HK": "HKD", "SG": "SGD",
    "IN": "INR", "ID": "IDR", "TH": "THB", "MY": "MYR", "PH": "PHP", "VN": "VND",
    "BR": "BRL", "MX": "MXN", "AR": "ARS", "CL": "CLP", "CO": "COP", "PE": "PEN",
    "UY": "UYU", "EC": "USD", "DO": "DOP", "PY": "PYG", "BO": "BOB", "VE": "USD",
    "CR": "CRC", "PA": "USD",
    "ZA": "ZAR", "EG": "EGP", "MA": "MAD", "DZ": "DZD", "TN": "TND", "NG": "NGN",
    "KE": "KES", "GH": "GHS", "ET": "ETB", "TZ": "TZS", "UG": "UGX",
    "TR": "TRY", "IL": "ILS", "SA": "SAR", "AE": "AED", "QA": "QAR", "KW": "KWD",
    "BH": "BHD", "OM": "OMR", "JO": "JOD", "LB": "LBP", "IQ": "IQD",
    "PK": "PKR", "BD": "BDT", "LK": "LKR", "NP": "NPR", "MM": "MMK", "MN": "MNT",
    "AM": "AMD", "GE": "GEL", "AZ": "AZN", "UZ": "UZS", "KZ": "KZT",
}

# FX rates (USD -> local). Used only for the dry-run preview table — Android apply uses
# Google's convertRegionPrices (which has live FX), iOS apply uses Apple's price points.
# `fetch_live_fx_rates()` updates this dict from a free public API at script startup.
USD_TO_LOCAL = {
    "USD": 1.0, "CAD": 1.36, "GBP": 0.78, "AUD": 1.52, "NZD": 1.65, "EUR": 0.92,
    "CHF": 0.88, "NOK": 10.7, "DKK": 6.85, "SEK": 10.6, "ISK": 138.0,
    "PLN": 4.0, "CZK": 23.0, "HUF": 360.0, "RON": 4.6, "BGN": 1.8, "RSD": 108.0,
    "MKD": 56.0, "BAM": 1.8, "ALL": 92.0, "MDL": 17.6, "UAH": 39.0,
    "JPY": 152.0, "KRW": 1340.0, "TWD": 31.5, "HKD": 7.8, "SGD": 1.34,
    "INR": 84.0, "IDR": 15800.0, "THB": 35.0, "MYR": 4.65, "PHP": 56.0, "VND": 25000.0,
    "BRL": 5.05, "MXN": 17.5, "ARS": 980.0, "CLP": 935.0, "COP": 3950.0, "PEN": 3.75,
    "UYU": 39.5, "DOP": 59.0, "PYG": 7400.0, "BOB": 6.91,
    "CRC": 510.0,
    "ZAR": 18.6, "EGP": 48.5, "MAD": 9.95, "DZD": 134.0, "TND": 3.13, "NGN": 1580.0,
    "KES": 129.0, "GHS": 15.6, "ETB": 117.0, "TZS": 2700.0, "UGX": 3700.0,
    "TRY": 34.0, "ILS": 3.78, "SAR": 3.75, "AED": 3.67, "QAR": 3.64, "KWD": 0.31,
    "BHD": 0.38, "OMR": 0.385, "JOD": 0.71, "LBP": 89500.0, "IQD": 1310.0,
    "PKR": 278.0, "BDT": 119.0, "LKR": 297.0, "NPR": 134.0, "MMK": 2100.0, "MNT": 3400.0,
    "AMD": 387.0, "GEL": 2.72, "AZN": 1.7, "UZS": 12700.0, "KZT": 480.0,
}


def fetch_live_fx_rates() -> dict[str, float]:
    """Fetch live USD-to-X rates from a free public API. Returns {} on failure
    (caller falls back to hardcoded rates)."""
    import requests  # type: ignore
    try:
        r = requests.get("https://open.er-api.com/v6/latest/USD", timeout=10)
        r.raise_for_status()
        data = r.json()
        if data.get("result") == "success":
            return {k: float(v) for k, v in data.get("rates", {}).items()}
    except Exception as e:
        print(f"  ! live FX fetch failed: {e}")
    return {}


def charm_round(amount: float, currency: str) -> float:
    """Round to a 'charm' price appropriate for the currency."""
    if currency in {"JPY", "KRW", "VND", "IDR", "CLP", "PYG", "UGX", "MMK", "LBP", "IQD", "UZS", "MNT", "ISK", "HUF", "COP", "TZS"}:
        # No-decimal currencies. Round to nearest 9-ending integer.
        if amount < 100:
            return float(int(amount))
        if amount < 1000:
            return float(int(amount / 10) * 10 - 1)
        return float(int(amount / 100) * 100 - 1)
    # Decimal currencies — X.99 charm.
    return float(int(amount)) + 0.99 if amount >= 1 else round(amount, 2)


# ---------- Pricing computation ----------

def compute_target_prices(base_usd: float) -> list[dict]:
    """Returns list of {iso2, iso3, currency, target_usd, local_amount, coefficient}."""
    coef_map, default_coef = load_ppp_table()
    rows: list[dict] = []
    # Build the union of countries we know about.
    iso2_set = set(coef_map.keys()) | set(COUNTRY_CURRENCY.keys()) | set(ISO2_TO_ISO3.keys())
    for iso2 in sorted(iso2_set):
        coef = coef_map.get(iso2, default_coef)
        target_usd = round(base_usd * coef, 2)
        currency = COUNTRY_CURRENCY.get(iso2)
        iso3 = ISO2_TO_ISO3.get(iso2)
        local_amount = None
        if currency and currency in USD_TO_LOCAL:
            raw = target_usd * USD_TO_LOCAL[currency]
            local_amount = charm_round(raw, currency)
        rows.append({
            "iso2": iso2,
            "iso3": iso3,
            "currency": currency,
            "coefficient": coef,
            "target_usd": target_usd,
            "local_amount": local_amount,
        })
    return rows


# ---------- Output ----------

def print_diff_table(product_name: str, base_usd: float, rows: list[dict]) -> None:
    print()
    print(f"=== {product_name}  (base ${base_usd:.2f}) ===")
    print(f"{'CC':<4}{'Coef':>7}  {'USD':>8}  {'Local':>16}")
    for r in rows:
        local = f"{r['currency']} {r['local_amount']}" if r["local_amount"] is not None else "-"
        print(f"{r['iso2']:<4}{r['coefficient']:>7.2f}  ${r['target_usd']:>6.2f}  {local:>16}")


# ---------- Snapshot / Restore (iOS only) ----------

def take_ios_snapshot(config: dict, output_path: Path) -> None:
    """Capture all current ASC subscription prices to a JSON file before applying changes."""
    print(f"\n[snapshot] capturing current iOS prices…")
    token = asc_jwt()
    bundle_id = config["ios_bundle_id"]
    snapshot: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "ios_bundle_id": bundle_id,
        "products": [],
    }
    for product in config["products"]:
        product_id = product["ios_subscription_id"]
        sub_id = asc_find_subscription_id(token, bundle_id, product_id)
        if not sub_id:
            print(f"  ! {product_id}: not found in ASC, skipping")
            continue
        prices = asc_get_current_prices(token, sub_id)
        territory_prices: list[dict] = []
        for p in prices:
            rels = p.get("relationships", {})
            territory = rels.get("territory", {}).get("data", {}).get("id")
            price_point = rels.get("subscriptionPricePoint", {}).get("data", {}).get("id")
            if territory and price_point:
                territory_prices.append({
                    "territory": territory,
                    "price_point_id": price_point,
                    "subscription_price_id": p["id"],
                })
        snapshot["products"].append({
            "name": product["name"],
            "ios_subscription_id": product_id,
            "asc_subscription_id": sub_id,
            "prices": territory_prices,
        })
        print(f"  {product_id}: captured {len(territory_prices)} territory prices")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(snapshot, indent=2))
    print(f"  saved -> {output_path}")


def restore_ios_from_snapshot(snapshot_path: Path) -> None:
    """Re-apply the prices captured in a snapshot file (overwrites current prices)."""
    print(f"\n[restore] restoring iOS prices from {snapshot_path}…")
    snapshot = json.loads(snapshot_path.read_text())
    token = asc_jwt()
    for product in snapshot["products"]:
        sub_id = product["asc_subscription_id"]
        product_id = product["ios_subscription_id"]
        print(f"[restore] {product_id} ({len(product['prices'])} prices)")
        for entry in product["prices"]:
            try:
                asc_set_price(token, sub_id, entry["price_point_id"], entry["territory"])
                print(f"  restored {entry['territory']}")
            except Exception as e:
                print(f"  ! {entry['territory']}: {e}")


# ---------- Apply ----------

def apply_ios(config: dict, rows_by_product: dict[str, list[dict]]) -> None:
    """Per-territory apply, processed product-by-product in config order. Apple validates
    yearly prices against the (set or default) weekly price using an ~8x-12x ratio, so we
    process the cheapest product first, sleep for backend propagation, then process the
    next product. Concurrency=3 to avoid 429 rate limits; with 429 retry/backoff."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    print("\n[ios] minting JWT…")
    token = asc_jwt()
    bundle_id = config["ios_bundle_id"]

    # Resolve sub IDs upfront
    sub_id_by_name: dict[str, str] = {}
    for product in config["products"]:
        product_id = product["ios_subscription_id"]
        sub_id = asc_find_subscription_id(token, bundle_id, product_id)
        if not sub_id:
            print(f"  ! {product_id}: not found in ASC, skipping")
            continue
        sub_id_by_name[product["name"]] = sub_id

    # Build price-point cache, currency-by-currency. Apple's price values per (territory,
    # tier) are identical across territories sharing a currency, so we fetch ONE territory
    # per currency and derive the rest by substituting the `t` field in each price point
    # ID. Across subscriptions, we further substitute the `s` field. Disk cache is
    # per-territory so partial progress survives interruption.
    pps_cache: dict[str, dict[str, list[dict]]] = {}
    currency_cache: dict[str, dict[str, str]] = {}
    cache_dir = CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)

    # Determine which (sub, territory) pairs we actually need.
    needed_iso3 = sorted({r["iso3"] for rows in rows_by_product.values() for r in rows if r.get("iso3")})
    print(f"[ios] need price points for {len(needed_iso3)} territories across {len(sub_id_by_name)} subs")

    # Helper: load/save per-territory cache file
    def _terr_cache_path(name: str, iso3: str) -> Path:
        d = cache_dir / "ios" / name
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{iso3}.json"

    def _save_terr_cache(name: str, iso3: str, currency: str, pps: list[dict]) -> None:
        _terr_cache_path(name, iso3).write_text(json.dumps({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "territory": iso3,
            "currency": currency,
            "price_points": pps,
        }, indent=2))

    def _load_terr_cache(name: str, iso3: str) -> tuple[list[dict], str] | None:
        p = _terr_cache_path(name, iso3)
        if not p.exists():
            return None
        d = json.loads(p.read_text())
        return d["price_points"], d["currency"]

    # Process each subscription
    products_in_order = [p for p in config["products"] if p["name"] in sub_id_by_name]
    first_sub_pps: dict[str, list[dict]] | None = None  # {iso3: [pps]} from first sub, for s-substitution
    first_sub_cur: dict[str, str] | None = None
    for product in products_in_order:
        name = product["name"]
        sid = sub_id_by_name[name]
        sub_pps: dict[str, list[dict]] = {}
        sub_cur: dict[str, str] = {}

        # Pass 1: load cached territories
        cached_count = 0
        for iso3 in needed_iso3:
            loaded = _load_terr_cache(name, iso3)
            if loaded:
                sub_pps[iso3], sub_cur[iso3] = loaded
                cached_count += 1
        if cached_count:
            print(f"[ios] {name}: loaded {cached_count}/{len(needed_iso3)} territories from disk cache")

        # Pass 2: for missing territories, derive from first sub if possible (skips fetching).
        if first_sub_pps is not None:
            derived = 0
            for iso3 in needed_iso3:
                if iso3 in sub_pps or iso3 not in first_sub_pps:
                    continue
                src_pps = first_sub_pps[iso3]
                derived_pps = asc_derive_pricepoints_for_sub({iso3: src_pps}, sid)[iso3]
                cur = first_sub_cur.get(iso3) if first_sub_cur else None
                if cur:
                    sub_pps[iso3] = derived_pps
                    sub_cur[iso3] = cur
                    _save_terr_cache(name, iso3, cur, derived_pps)
                    derived += 1
            if derived:
                print(f"[ios] {name}: derived {derived} territories from first sub (no fetch)")

        # Pass 3: for still-missing territories, group by currency. Fetch one rep per
        # currency, derive sister territories. This is the only path that hits the API.
        missing = [iso3 for iso3 in needed_iso3 if iso3 not in sub_pps]
        if missing:
            base_usd = product["base_usd"]
            currencies_seen: dict[str, str] = {}  # currency -> first iso3 we fetched for it
            for iso3 in missing:
                if iso3 in sub_pps:
                    continue
                # Probe currency cheaply with limit=1
                probe = asc_get(
                    f"/v1/subscriptions/{sid}/pricePoints",
                    token,
                    params={"filter[territory]": iso3, "limit": 1, "include": "territory"},
                )
                this_currency: str | None = None
                for inc in probe.get("included", []):
                    if inc.get("type") == "territories" and inc.get("id") == iso3:
                        this_currency = inc.get("attributes", {}).get("currency")
                        break
                if not this_currency:
                    print(f"  ! {iso3}: no currency, skipping")
                    continue
                if this_currency in currencies_seen:
                    src_iso = currencies_seen[this_currency]
                    derived_pps = asc_derive_pricepoints_for_territory(sub_pps[src_iso], iso3)
                    sub_pps[iso3] = derived_pps
                    sub_cur[iso3] = this_currency
                    _save_terr_cache(name, iso3, this_currency, derived_pps)
                    print(f"  {iso3} ({this_currency}): derived from {src_iso}")
                else:
                    target_local = base_usd * USD_TO_LOCAL.get(this_currency, 1.0)
                    pps, _ = asc_fetch_territory_pricepoints(token, sid, iso3, target_local=target_local)
                    sub_pps[iso3] = pps
                    sub_cur[iso3] = this_currency
                    currencies_seen[this_currency] = iso3
                    _save_terr_cache(name, iso3, this_currency, pps)
                    print(f"  {iso3} ({this_currency}): fetched {len(pps)} price points")

        pps_cache[sid] = sub_pps
        currency_cache[sid] = sub_cur
        n_total = sum(len(v) for v in sub_pps.values())
        print(f"[ios] {name}: cache ready ({len(sub_pps)} territories, {n_total} price points)")
        if first_sub_pps is None:
            first_sub_pps = sub_pps
            first_sub_cur = sub_cur

    def process(item: tuple[str, str, dict]) -> tuple[str, str, str, str]:
        name, sid, r = item
        iso3 = r["iso3"]
        target_usd = r["target_usd"]
        try:
            pps = pps_cache.get(sid, {}).get(iso3, [])
            currency = currency_cache.get(sid, {}).get(iso3)
            if not pps or not currency or currency not in USD_TO_LOCAL:
                return ("no_pp", name, iso3, "")

            fx = USD_TO_LOCAL[currency]
            # Rank by USD-equivalent ascending; precompute usd_values for the bracket loop.
            ranked = sorted(
                pps,
                key=lambda p: float(p["attributes"]["customerPrice"]) / fx,
            )
            usd_values = [float(p["attributes"]["customerPrice"]) / fx for p in ranked]
            n = len(ranked)

            # Binary-search bracket using cached data only — no API calls per attempt other than POST.
            lo = -1
            hi = n
            under = [i for i, v in enumerate(usd_values) if v <= target_usd]
            idx = max(under) if under else min(range(n), key=lambda i: usd_values[i] - target_usd)
            tried_first = False

            for attempt in range(30):
                pp = ranked[idx]
                try:
                    asc_set_price(token, sid, pp["id"], iso3)
                    note = f"${usd_values[idx]:.2f}" if not tried_first else f"walked->${usd_values[idx]:.2f}"
                    return ("ok", name, iso3, note)
                except RuntimeError as e:
                    msg = str(e)
                    tried_first = True
                    if "TOO_HIGH" in msg or "exceeds the allowed commitment" in msg:
                        lo = idx
                    elif "lower than the required minimum" in msg or "TOO_LOW" in msg:
                        hi = idx
                    else:
                        return ("error", name, iso3, msg[:160])
                if hi - lo <= 1:
                    return ("out_of_range", name, iso3, f"band empty around ${usd_values[idx]:.2f}")
                idx = (lo + hi) // 2
            return ("out_of_range", name, iso3, "exhausted 30 attempts")
        except Exception as e:
            return ("error", name, iso3, str(e)[:200])

    total_completed = 0
    total_failed = 0
    products_in_order = [p for p in config["products"] if p["name"] in sub_id_by_name]
    for pi, product in enumerate(products_in_order):
        name = product["name"]
        sid = sub_id_by_name[name]
        product_work = [(name, sid, r) for r in rows_by_product[name] if r.get("iso3")]
        print(f"\n[ios] {name}: {len(product_work)} territories (concurrency=3)")
        completed = 0
        failed = 0
        with ThreadPoolExecutor(max_workers=3) as ex:
            futures = [ex.submit(process, w) for w in product_work]
            for fut in as_completed(futures):
                status, _, iso3, info = fut.result()
                completed += 1
                if status == "ok":
                    if completed % 25 == 0 or completed == len(product_work):
                        print(f"  [{completed}/{len(product_work)}]")
                else:
                    failed += 1
                    print(f"  ! {name}/{iso3}: {status} {info}")
        print(f"[ios] {name}: {completed - failed}/{len(product_work)} succeeded")
        total_completed += completed
        total_failed += failed
        # Sleep between products so Apple's backend propagates the new prices before the
        # next product's yearly-vs-weekly ratio validation kicks in.
        if pi < len(products_in_order) - 1:
            print(f"[ios] sleeping 60s for backend propagation before next product…")
            time.sleep(60)

    print(f"\n[ios] total: {total_completed - total_failed}/{total_completed} succeeded, {total_failed} failed")


def apply_android(config: dict, rows_by_product: dict[str, list[dict]]) -> None:
    print("\n[android] authenticating…")
    service = google_service()
    package = config["android_package"]
    coef_map, default_coef = load_ppp_table()
    for product in config["products"]:
        product_id = product["android_product_id"]
        base_plan_id = product["android_base_plan_id"]
        base_usd = product["base_usd"]
        print(f"[android] {product['name']} -> {product_id} / {base_plan_id}")
        try:
            count, region_version = gp_set_regional_prices(
                service, package, product_id, base_plan_id,
                base_usd=base_usd,
                coefficient_by_region=coef_map,
                default_coefficient=default_coef,
            )
            print(f"  patched {count} regions (regionVersion {region_version})")
        except Exception as e:
            print(f"  ! failed: {e}")


# ---------- Main ----------

def _snapshot_dir_for(bundle_or_package: str) -> Path:
    """Per-app snapshot directory, scoped under SNAPSHOTS_ROOT by bundle/package id."""
    return SNAPSHOTS_ROOT / bundle_or_package


def main() -> int:
    sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", help="path to pricing.json")
    parser.add_argument("--platform", choices=["ios", "android", "both"], default="both")
    parser.add_argument("--apply", action="store_true", help="actually push changes (default: dry-run)")
    parser.add_argument("--no-snapshot", action="store_true", help="skip pre-apply snapshot")
    parser.add_argument("--no-live-fx", action="store_true", help="skip live FX fetch, use hardcoded table")
    parser.add_argument("--products", help="comma-separated product names to limit the run (matches `name` in pricing.json)")
    parser.add_argument("--restore", help="restore prices from a snapshot JSON file (skips price calc)")
    args = parser.parse_args()

    if not args.no_live_fx:
        live = fetch_live_fx_rates()
        if live:
            USD_TO_LOCAL.update(live)
            print(f"[fx] loaded {len(live)} live USD->X rates from open.er-api.com")

    if args.restore:
        snap_path = Path(args.restore)
        snap = json.loads(snap_path.read_text())
        if "ios_bundle_id" in snap:
            if not asc_credentials_available():
                print("! App Store Connect credentials not configured (ASC_KEY_ID, ASC_ISSUER_ID, ASC_API_KEY_PATH)")
                return 1
            restore_ios_from_snapshot(snap_path)
        elif "android_package" in snap:
            if not google_credentials_available():
                print("! Google Play credentials not configured (GOOGLE_PLAY_CREDS_PATH)")
                return 1
            gp_restore_from_snapshot(snap_path)
        else:
            print("! unrecognized snapshot format")
            return 1
        return 0

    if not args.config:
        print("! --config is required (unless using --restore)")
        return 1

    config_path = Path(args.config)
    config = json.loads(config_path.read_text())

    if args.products:
        wanted = {n.strip() for n in args.products.split(",") if n.strip()}
        config["products"] = [p for p in config["products"] if p["name"] in wanted]
        if not config["products"]:
            print(f"! no products matched --products {args.products}")
            return 1
        print(f"[filter] limited to: {[p['name'] for p in config['products']]}")

    rows_by_product: dict[str, list[dict]] = {}
    for product in config["products"]:
        rows = compute_target_prices(product["base_usd"])
        rows_by_product[product["name"]] = rows
        print_diff_table(product["name"], product["base_usd"], rows)

    if not args.apply:
        print("\n(dry-run — pass --apply to push changes)")
        return 0

    if args.platform in ("ios", "both"):
        if not asc_credentials_available():
            print("! App Store Connect credentials not configured. Set ASC_KEY_ID, ASC_ISSUER_ID, "
                  f"ASC_API_KEY_PATH (or fill {CREDS_FALLBACK_PATH}).")
            return 1
        if not args.no_snapshot:
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            snap_path = _snapshot_dir_for(config["ios_bundle_id"]) / f"ios_{ts}.json"
            take_ios_snapshot(config, snap_path)
        apply_ios(config, rows_by_product)

    if args.platform in ("android", "both"):
        if not google_credentials_available():
            print("! Google Play credentials not configured. Set GOOGLE_PLAY_CREDS_PATH "
                  f"(or fill {CREDS_FALLBACK_PATH}).")
            return 1
        if not args.no_snapshot:
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            snap_path = _snapshot_dir_for(config["android_package"]) / f"android_{ts}.json"
            gp_take_snapshot(config, snap_path)
        apply_android(config, rows_by_product)

    return 0


if __name__ == "__main__":
    sys.exit(main())
