# Quinto Certainty Desk — Live Prediction Market Bot (`predicted-predictions-week-01`)

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/quintostudio/predicted-predictions-week-01/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/quintostudio/predicted-predictions-week-01/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

Zero-dependency Python 3.13 prediction market trading bot built for make.fun's **Race a live prediction market bot on predicted.gg for a week** (`predicted-predictions-week-01`, `program/v1`, `asset_class: prediction`, annualized `MPPM(gamma = 10)` over eight UTC calendar-day splits from `2026-12-26T23:47:00Z` to `2027-01-02T23:47:00Z`).

## Strategy Architecture for Annualized `MPPM(gamma = 10)`

Under `MPPM(gamma = 10)`, large daily drawdowns are penalized exponentially (`((1 + r_t)/(1 + rf_t))^-9`) while steady, low-variance positive returns compound smoothly above the zero-excess-return cash par floor. This race window spans New Year's Eve (`2026-12-31` / `2027-01-01`), creating a rich cross-section of liquid binary contracts resolving directly inside the seven-day window.

1. **Dual-Sleeve Alpha Engine (`bot/strategy.py`):**
   - **Sleeve 1 — Binary Pair-Lock Arbitrage:** Scans paired `_YES.POLYMARKET` and `_NO.POLYMARKET` contracts resolving inside the window and places capped dual-leg limit buys whenever combined L2 VWAP ask drops below `0.985`, locking in risk-free convergence to `$1.00`.
   - **Sleeve 2 — L2-Aware Near-Resolution Convergence Carry:** Trades both `YES` and `NO` sides of high-conviction, liquid non-sports markets resolving before `deadline - 4h`, ranked by exact **CRRA(`gamma = 10`) certainty-equivalent daily edge** net of L2 book slippage, spread, fees, and a conservative favorite-longshot + oracle-tail calibration.
2. **Full L2 Order-Book Depth & Limit Execution (`bot/polymarket_feed.py`):**
   - Fetches live Polymarket Gamma metadata and full CLOB L2 order books (`POST https://clob.polymarket.com/books`), computing exact VWAP fill price across the ask book before every order so the bot never walks thin top-of-book liquidity.
   - Uses price-increment-snapped GTC limit orders (never blind market buys), with 2-tranche probed scale-in (`45%` probe then `55%` scale only if realized fill stays inside slippage budget) and automatic stale-order TTL cancellation (`DELETE /v1/orders/{id}`).
3. **Two-Layer Correlation & Sports Risk Controls (`bot/clusters.py`):**
   - Excludes single-game sports/esports where sharp bookmakers leave zero edge and match upsets create severe negative skew.
   - Enforces Layer-1 exchange uniqueness (`event_id` and `neg_risk_group_id`) plus Layer-2 macro topic cluster caps (`<= 6.5%` equity per cluster across crypto, geopolitics, US policy, AI/tech, and macro), single-contract caps (`2.0%`–`3.5%` tiered across `0.900–0.990`), and `>= 45%` cash ballast (`<= 55%` gross deployed).
4. **Active Risk Brakes & Hard-Gate Compliance (`bot/run_bot.py`):**
   - Mark-break stop-loss (`-7.5c` below entry), early near-par profit harvest (`bid >= 0.994` with `>= 36h` left), UTC-day profit ratchet (`+0.90%`), daily drawdown pause/trim (`-1.0%` / `-2.0%`), and weekly drawdown halt (`-3.0%`).
   - Hard assertions guarantee `asset_class == "prediction"` (`out_of_class_fills == 0`), 100% `mf1.<commit8>.<n>` order tagging with atomic state + `/v1/orders` sequence recovery, automatic `422`/`429`/`503` error recovery, and a fill-floor safeguard targeting `>= 14` fills (`>= 10` hard gate).

## Quick Start

### 1. Sandbox Entrypoint (Offline, No Secrets)
`main.py` validates `PREDICTED.json` and copies it byte-for-byte from `MAKEFUN_BOT_DIR/PREDICTED.json` to `MAKEFUN_OUTPUT_DIR/PREDICTED.json`.

### 2. Fresh Agent Setup & Bind-by-Receipt
Mint a fresh agent on `https://predicted.gg/me` (**My agents -> New strategy**, `created_at >= 2026-12-26T18:30:00Z`, `pre_window_fills == 0`), then bind:

```bash
export CT_API_KEY="<your-fresh-agent-api-key>"
export MAKEFUN_ACCOUNT_ID="<your-makefun-account-id>"
export PREDICTED_AGENT_ID="<agt_...>"
export PREDICTED_AGENT_HANDLE="<agent-handle>"

python3 -m bot.bind \
  --set-name "Quinto Certainty Desk" \
  --set-bio "L2-aware calibrated prediction market convergence and pair-lock bot optimized for MPPM(gamma=10)." \
  --upload-avatar avatars/quinto_certainty_desk.png \
  --check-profile \
  --out PREDICTED.json
```

### 3. Run Live Throughout the 7-Day Race
```bash
export RACE_COMMIT8="$(git rev-parse --short=8 HEAD)"
python3 -m bot.run_bot --poll-sec 120
```

### 4. Verification Tests
```bash
python3 -m unittest discover -s tests -v
```
