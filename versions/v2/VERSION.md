# V2 (saved 2026-12-13)

Paper/live code snapshot (buy-only options, PAPER simulated orders). Based on V1 signal logic; trade management changed from continuous trailing to **Profit Ladder ON** (`enable_profit_ladder=True` in `config.py`, implemented in `order_manager.py` `_update_profit_ladder`, mirrored in `backtest.py`). This snapshot is the validated Nov 2026 / Dec 1–7 2026 version.

## Core rules
- **Signal**: NIFTY 5m/15m closed candles. EMA20/50 direction (LONG→buy ATM CE, SHORT→buy ATM PE), EMA20 not flat, pullback <= 35 pts from EMA20, VWAP crosses <= 10, body/range >= 25%, ATR >= 10.
- **ADX eligibility**: **>= 23.0** (`adx_min=23`, `adx_max=999`) — no upper band (V1 was 23–32).
- **Trades/day**: unlimited (`max_trades_per_day=9999`). One open position at a time.
- **Entry/exit (Profit Ladder, premium pts)**: initial SL **entry − 5**; first target **entry + 10**; each target touch steps target +10 and SL = new target − 5 (entry+10 touch → SL entry+15, next target entry+20, …). Ladder never exits on target — only ladder SL or force square-off **15:30 IST**. Continuous trailing is bypassed while ladder is on.
- **Session**: time gate on, `setup_scan_start=09:20`, `last_entry_time=15:14`. Uses completed/closed bars only.
- **Sizing**: margin-based, capital ₹30,000 (`configured_capital=30000`). **Opening window < 09:30: max 1 lot**.
- **Execution**: buy-only, uniform in premium space for CE and PE (BUY entry / SELL exit, `profit=ltp-entry`, P&L = exit−entry, every ladder loss capped at −5 pts). Ladder state (`ladder_next_target`, `ladder_step_count`) persisted in session state for restarts.
- **Mode**: PAPER default; LIVE blocked by config safety (`NIFTY_BOT_CONFIRM_LIVE=YES` + deployment prerequisites).

## Validation results (index-point approx, delta 0.55, 1 lot, ₹40 charges/trade — relative comparison only)
- **Nov 2026 backtest** (`backtest.py`, Ladder ON): 582 trades, 44.5% WR, net **+₹94,337.50**, PF 2.34, expectancy ₹162.09/trade, max DD 3.92%.
- **Dec 1–7 2026 backtest** (Ladder ON): 72 trades, 30.6% WR, net **+₹1,052.50**, PF 1.10, max DD 7.88%.
- **Dec 1–7 2026 paper-path replay** (`paper_replay.py` — real `OrderManager` + paper broker): 87 trades, 34.5% WR, net **+₹10,575.14**, PF 1.85, expectancy ₹121.55/trade, max DD 6.06%. Equity ₹30,000 → ₹29,728 (Dec 3) → ₹37,324 (Dec 4) → ₹40,575 (Dec 7); Dec 1–2 zero trades (replay warm-up). Paper path rides ladder winners (up to +140 pts) where `backtest.py` exits at the stepped SL on the touch bar. *Simulated; not live fills/profit guarantee.*

## LOCKED BEST (2026-12-14)
SL5 ladder (SL −5 / first target +10 / steps +10) is locked as the best version after full-November paper-replay comparison vs widened SL10 (SL −10 / first +15 / steps +15): SL5 net **+₹1,04,657** (717 trades, PF 2.21, DD 3.89%, 18/18 positive days) vs SL10 +₹93,656 (479 trades, PF 1.91, DD 6.44%). SL10 tested on Nov + Dec 7–14 data and rejected (fewer trades, deeper DD, less total profit despite higher per-trade expectancy). Do not widen ladder SL without new full-month evidence.
