Set per-territory PPP-adjusted subscription prices in App Store Connect and Google Play, using the config at $ARGUMENTS (defaults to `./pricing.json` in the current project).

This command wraps the `ppp-pricing` toolkit. Defaults to **dry-run** — nothing mutates store state until `--apply` is passed. The full canonical workflow, design notes, and pricing-model gotchas live in the toolkit's `README.md`; defer to it for anything not covered here.

## Step 1 — Locate the toolkit

Find the cloned `ppp-pricing` repo on disk. It contains `set_ppp_pricing.py`, `diff_ios_prices.py`, `diff_android_prices.py`, and `ppp_tiers.json`. Common locations to check (in order):

1. The current project root (if vendored).
2. A sibling directory next to the current project.
3. `~/code/ppp-pricing`, `~/src/ppp-pricing`, `~/dev/ppp-pricing`.
4. Ask the user where they cloned it.

Save the absolute path and refer to it as `<TOOLKIT>` for the rest of the run.

## Step 2 — Verify credentials

The script reads credentials from environment variables first, then falls back to `~/.config/ppp-pricing/credentials.json`. Confirm at least one path is set up:

- **Env vars:** `ASC_KEY_ID`, `ASC_ISSUER_ID`, `ASC_API_KEY_PATH` (iOS) and `GOOGLE_PLAY_CREDS_PATH` (Android).
- **Config file:** `~/.config/ppp-pricing/credentials.json` with keys `asc_key_id`, `asc_issuer_id`, `asc_api_key_path`, `google_play_creds_path`.

If both are missing, point the user at the toolkit's README "Setup" section and stop. Do not invent paths.

## Step 3 — Verify Python deps

```
pip install -r <TOOLKIT>/requirements.txt
```

Python 3.10+ is required.

## Step 4 — Verify `pricing.json`

Resolve the config path:
- If `$ARGUMENTS` is set, use it.
- Otherwise default to `./pricing.json` in the current project.

If the file is missing, copy `<TOOLKIT>/pricing.example.json` into the project as `pricing.json` and prompt the user to fill in `ios_bundle_id`, `android_package`, and the per-product IDs and `base_usd`.

Subscription products **must already exist** in App Store Connect and Google Play Console — this script only sets prices, it does not create products.

## Step 5 — Dry-run

Always preview before applying:

```
python <TOOLKIT>/set_ppp_pricing.py --config <pricing.json>
```

Read the per-country preview table for each product. Sanity checks:

- No accidental $0.10 or 5× prices.
- Charm rounding looks right (e.g. `$2.99`, `INR 175.00`).
- Base territories (US/GB/DE) match the `base_usd` you set.
- Low-PPP territories (IN/BR/TR/EG/PK) are visibly cheaper.

If anything looks off, stop and edit `pricing.json` or `<TOOLKIT>/ppp_tiers.json` before applying.

## Step 6 — Apply iOS first

iOS has the smaller blast radius (Apple's price points are discrete) and is what triggers Apple's commitment-band validation, which is the single most likely thing to fail. Run it first so any rejections surface before Android is touched:

```
python <TOOLKIT>/set_ppp_pricing.py --config <pricing.json> --platform ios --apply
```

A pre-apply snapshot is taken automatically (under `~/.local/share/ppp-pricing/snapshots/<bundle_id>/`). If something goes wrong, restore with:

```
python <TOOLKIT>/set_ppp_pricing.py --restore <snapshot.json>
```

### If yearly territories fail with `INVALID_PRICE_TOO_HIGH`

This almost always means the yearly subscription was created in App Store Connect with the **"Monthly with 12-Month Commitment"** pricing model. Apple silently locks the yearly price into a band tied to a derived monthly amount, and PPP-adjusted yearly targets in low-PPP markets (India, Brazil, Turkey) fall below that band.

**Fix:** in App Store Connect, switch the yearly subscription's pricing model to **"Annual upfront only"**. Apple does not allow changing the model on a live SKU — you may need a fresh product to escape. The README's "Apple's Subscription Pricing Quirks" section has the full explanation. Apple's error names are also inverted: `INVALID_PRICE_TOO_HIGH` actually means "below the floor", and `lower than the required minimum` means "above the ceiling".

The script's binary-search recovery loop handles transient rejections automatically. If errors persist after the loop converges, that's the pricing-model problem — not a script bug.

## Step 7 — Apply Android

```
python <TOOLKIT>/set_ppp_pricing.py --config <pricing.json> --platform android --apply
```

Android is one `subscriptions.patch` per product. Less drama than iOS.

## Step 8 — Sequencing weekly before yearly

The script processes products in the order they appear in `pricing.json`. Put weekly (or whatever your cheapest product is) first, then monthly, then yearly. Apple validates yearly against the weekly's territory price with a hidden ~8×–12× ratio, so the weekly needs to be set and propagated (the script sleeps 60s between products) before the yearly's ratio check runs.

If you only have one product, skip this consideration.

## Step 9 — Spot-check with the diff scripts

After each apply, surface the diff so the user can eyeball it:

```
python <TOOLKIT>/diff_ios_prices.py     --config <pricing.json> --snapshot <ios-snapshot>.json
python <TOOLKIT>/diff_android_prices.py --config <pricing.json> --snapshot <android-snapshot>.json
```

Look for:
- Big `-%` drops in low-PPP markets (expected).
- Small `+%` lifts in high-PPP markets like CH, NO, IS, DK (expected).
- Any `+200%` or `-95%` outliers (NOT expected — investigate before leaving the run).

Then have the user confirm in App Store Connect and Google Play Console for 2–3 representative markets (e.g. US, IN, BR).

## Step 10 — Done

Summarize what changed: products applied, platforms applied, snapshot paths (so the user can restore), and any territories that were skipped or required recovery.

## References

- Full workflow + design notes: `<TOOLKIT>/README.md`
- Apple pricing-model quirks: README → "Apple's Subscription Pricing Quirks"
- Google Play notes: README → "Google Play Pricing Quirks"
- Tier customization: edit `<TOOLKIT>/ppp_tiers.json`
- CLI flags: `python <TOOLKIT>/set_ppp_pricing.py --help`
