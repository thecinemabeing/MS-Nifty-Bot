# NIFTY Kite Bot — v2.1 (Share Package)

**Purpose:** Copy v2.1 into your own bot repo.  
**Status:** PAPER trading only (not LIVE-ready — see blockers below).  
**Author:** Kilo (root prod, ports 8765/8766, log dir `logs_v21/`)

---

## 1. What v2.1 Is

- Root production NIFTY options bot (CE for LONG, PE for SHORT — BUY options only)
- EMA 20/50 crossover strategy with ADX, ATR, VWAP, and candle filters
- Custom rung-map trailing SL ladder applied to **both LONG and SHORT**
- LIMIT entry only (no MARKET entry fallback); SL-Limit exit with market fallback
- Kite Connect API (Zerodha) — paper token expires ~06:00 IST daily

---

## 2. Files to Copy

Copy these into your repo root (or your bot's source folder):

```
order_manager.py      # position monitor, SL trail ladder, entry/exit
config.py             # all config (single source of truth)
main.py               # signal loop, time gate, option entry filters
strategy.py           # EMA crossover + ADX + ATR + VWAP + candle filters
backtest.py           # backtest engine (must mirror order_manager.py ladder)
indicators.py         # EMA, ADX, ATR, VWAP, swing high/low
utils.py              # Signal, TradeSide, Position, PositionState, Candle
option_selector.py    # ATM CE/PE selection (BUY options only)
risk_manager.py       # daily loss cap, cooldowns, ADX band
kite_api.py           # Kite connect, order placement, token mgmt
market_data.py        # WebSocket candles, VWAP
paper_live_csv.py     # paper premium approximation
trade_execution_logger.py
trade_journal.py
dashboard.py          # port 8765
session_dashboard.py  # port 8766
telegram_control.py
telegram_suggestions.py
daily_report.py
margin_manager.py
logger.py
VERSION.md
.env                  # Kite keys + TELEGRAM only (do NOT commit secrets)
```

Also included: `versions/v2.1/` standalone reference copy (kept down by design).

---

## 3. Strategy Eligibility (strategy.py:evaluate)

All gates must pass, in order:

| # | Gate | Threshold | Reject reason |
|---|------|-----------|---------------|
| 1 | Data sufficiency | ≥50 closed 5-min candles | `INSUFFICIENT_DATA` |
| 2 | EMA ready | EMA20 & EMA50 computable | `EMA_NOT_READY` |
| 3 | ADX filter | ADX ≥ 23.0 (if `use_adx_filter=True`; currently OFF) | `ADX_LOW` |
| 4 | ATR min | ATR(14) ≥ 10.0 index points | `ATR_TOO_LOW` |
| 5 | EMA not flat | slope over 5 bars ≥ 1.5 pts | `EMA_FLAT` |
| 6 | Trend | EMA20>EMA50=LONG; EMA20<EMA50=SHORT; equal → none | `EMA_CROSSOVER_NONE` |
| 7 | Pullback | price within ±35 pts of EMA20 | `PULLBACK_TOO_FAR` |
| 8 | VWAP | ≤10 crosses in last 10 bars | `VWAP_CHOPY` |
| 9 | Candle | body/range ≥ 0.25 on last bar | `WEAK_CANDLE` |

**Main.py additional gates:**
- Entries only 09:20–15:14 IST; no bar ≥15:15
- Closed-bar only
- ADX band check via `risk.adx_band_allows(signal.adx)`

---

## 4. Side → Instrument Mapping

| Signal | Action | Instrument |
|--------|--------|------------|
| LONG | BUY | NIFTY CE (ATM, nearest weekly) |
| SHORT | BUY | NIFTY PE (ATM, nearest weekly) |

**BUY options only — never sell/write.**

---

## 5. Order Management

### Entry
- `entry_order_type = "LIMIT"` only — no MARKET entry fallback
- `entry_fill_timeout_sec = 30.0` — cancel unfilled LIMIT after 30s, retry with fresh LIMIT
- Never silently replace a timeout-cancelled entry LIMIT with MARKET
- `max_order_retries = 3`; `reject_retry_backoff_sec = 2.0`

### Exit (SL)
- `sl_order_type = "SL"` (stop-limit)
- `sl_limit_offset_points = 2.0` — limit price = trigger ± 2
- `sl_escalation_watchdog_sec = 5.0` — if SL-limit unfilled in 5s, fire MARKET exit

### Initial SL
- `use_fixed_sl_target = True`; `use_fixed_target_exit = False`
- `fixed_sl_premium_points = 2.0` — initial SL = entry − 2.0 premium pts
- No fixed target exit; winners managed by custom trailing ladder

---

## 6. Custom Trailing SL Ladder (Both LONG & SHORT)

**SHORT locks as premium falls below entry.**

| Rung (profit from entry) | Lock SL | Hold lock past rung? |
|---|---|---|
| +3 | +2 | No |
| +5 | +3.5 | No |
| +7 | +5 | No |
| +8 | +6 | No |
| +10 | +9 | No |
| >+12 | +10 | **Yes (lock at +10)** |
| +15 | +13 | **Yes (lock at +13, no further stepping)** |

Config (`config.py` → `TradeManagementConfig`):

```python
enable_custom_trailing_ladder: bool = True
custom_ladder_rungs: tuple = (
    (3.0, 2.0, False),
    (5.0, 3.5, False),
    (7.0, 5.0, False),
    (8.0, 6.0, False),
    (10.0, 9.0, False),
    (12.0, 10.0, True),
    (15.0, 13.0, False),
)

use_fixed_sl_target: bool = True
use_fixed_target_exit: bool = False
fixed_sl_premium_points: float = 2.0      # initial SL = entry - 2.0
fixed_target_premium_points: float = 3.0  # reference 1:2 RR
```

### Inverted SL limit fix
```python
trigger_price - sl_offset if long_like else trigger_price + sl_offset
long_like = self._ladder_enabled() or position.side == TradeSide.LONG
```

---

## 7. Risk Config

| Setting | Value |
|---|---|
| `max_daily_losses` | 4 (caps trade count — adjust for live) |
| `daily_loss_limit_pct_of_equity` | 5.0 |
| `daily_profit_target_pct_of_equity` | 10.0 |
| `cooldown_after_sl_sec` | 900 (15 min) |
| `same_contract_cooldown_sec` | 900 (15 min) |
| `opening_window_end` | 09:30 (max 1 lot) |

---

## 8. Capital & Sizing

| Setting | Value |
|---|---|
| `configured_capital` | 30000.0 |
| `product_type` | MIS |
| `max_exposure_pct_of_margin` | 0.90 |
| `min_margin_buffer_rupees` | 2000.0 |
| `risk_per_trade_pct_of_equity` | 5.0 |
| `max_lots_per_trade` | 27 |

---

## 9. Session / Time

| Setting | Value |
|---|---|
| `market_open` | 09:15 |
| `setup_scan_start` | 09:20 |
| `entry_cutoff_time` | 15:14 |
| `force_square_off_time` | 15:30 |
| `primary_timeframe_min` | 5 |
| `higher_timeframe_min` | 15 |

---

## 10. How to Start

```bash
export NIFTY_BOT_MODE=PAPER
export KITE_ACCESS_TOKEN=<fresh_token>
python3 main.py
# Dashboard: http://localhost:8765  |  Session dashboard: http://localhost:8766
```

Verify compile:
```bash
python3 -m py_compile order_manager.py config.py main.py strategy.py backtest.py
```

Run backtest (Nov):
```bash
export NIFTY_BOT_MODE=BACKTEST
python3 backtest.py --file NIFTY50_1min_2026-11.csv
```

Run tests:
```bash
python3 -m unittest test_order_manager.py
```

---

## 11. LIVE Trading — BLOCKERS (resolve before going LIVE)

v2.1 is **PAPER-only**. Do not flip to LIVE until cleared:

1. Static IP / Kite whitelist — not configured
2. HTTPS callback verification — not done
3. Read-only verify — not done
4. Tiny test order — not done
5. `NIFTY_BOT_CONFIRM_LIVE=YES` — required env var to unlock LIVE mode
6. Token refresh — expires ~06:00 IST daily; refresh each session
7. `max_daily_losses=4` — still caps trade count; adjust for live
8. Watchdog test failures (9 total) — test expectations vs ladder re-eval not synced
9. Git tree dirty — commit clean state before live
10. Railway deployment — inactive (404); not redeployed

---

## 12. Known Results Reference

- Dec 22 backtest: root v2.1 +₹12,848 (311 trades)
- Nov results: root v2.1 1879 trades, ₹341,987, PF 15.93
- Dec 22 paper day: +₹2,201.40 (51 trades, 24W/27L)

---

## 13. Kite API Credentials (do NOT commit to public repo)

- API key: `bsb8qvbimo9v0vaa`
- Secret: `n9itymp3wveu49afs9qo9kvdkfnk8ox4`
- Token path: `~/.nifty_bot/kite_tokens.json`

Store these in `.env` (gitignored), never in source control.

---

## 14. Version Notes

- `versions/v2.1/` — standalone copy, kept down by design (would share `logs_v21/`)
- v2.3 has no profit ladder; v3 differs materially — do not conflate
- `backtest.py` ladder logic **must** mirror `order_manager.py` custom rung map before running comparisons

---

**End of share package.** Copy the files, review the LIVE blockers, and paper-trade first before considering live deployment.
