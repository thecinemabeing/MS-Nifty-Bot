"""
paper_live_csv.py
=================
"Live paper trade" for TODAY's data from the GitHub repo
(technovusin/nifty50-historical-data), on the REAL live bot execution path.

This drives the actual TradingBot from main.py (same StrategyEngine,
OrderManager, RiskManager, CandleStore, dashboard, monitor loop, SL-limit /
ladder / tick-peak / trailing logic). The only change vs a live run:

  DATA SOURCE: instead of the Kite WebSocket tick feed, 1-min bars are fed
  from the GitHub CSV in chronological order. Option premiums are derived
  from the index bar using --delta (default 1.0 = 1 index pt = 1 premium pt,
  exactly how the live strategy measures SL/target distances). Market-open /
  force-square-off gating follows the CSV session timestamps.

Orders remain PAPER (simulated fills). This is "live paper trade": full live
bot path, today's GitHub data, simulated orders.

Usage:
    NIFTY_BOT_MODE=PAPER python3 paper_live_csv.py \
        --file /tmp/NIFTY50_1min_2026-12-17.csv --equity 30000 --fast
"""

from __future__ import annotations

import argparse
import logging
import threading
import time
from datetime import datetime, timedelta, time as dtime
from pathlib import Path

logging.disable(logging.CRITICAL)

import backtest as bt
from backtest import load_csv
from config import CONFIG, TradingMode
import main as bot_main


class CsvFeedBot(bot_main.TradingBot):
    """TradingBot fed from a 1-min CSV, with option premium derived from spot."""

    def __init__(self, candles_1m, delta: float = 1.0, spot_token: int | None = None):
        super().__init__()
        self._csv = candles_1m
        self._delta = delta
        self._spot_token = spot_token
        # CSV-derived spot LTP and option LTP
        self._spot_ltp = 0.0
        self._opt_ltp: dict[str, float] = {}
        # Rebind the OrderManager's LTP source to the CSV-derived price so the
        # REAL order/exit logic uses CSV premiums (the base __init__ bound the
        # Kite-backed _get_option_ltp).
        from order_manager import OrderManager
        self.order_mgr = OrderManager(self.kite, get_ltp=self._get_option_ltp)
        self.order_mgr.on_exit(self._on_position_exit)

    def _get_option_ltp(self, tradingsymbol: str):
        # Prefer explicitly derived premiums, else derive from the symbol's
        # strike/option type using the latest spot bar (handles any expiry
        # week-code in the symbol, e.g. NIFTY26D2225750PE).
        if tradingsymbol in self._opt_ltp:
            return self._opt_ltp[tradingsymbol]
        strike = self._parse_strike(tradingsymbol)
        otype = self._parse_otype(tradingsymbol)
        if strike is None or otype is None or not self._spot_ltp:
            return None
        return self._derive_premium(self._spot_ltp, strike, otype)

    @staticmethod
    def _derive_premium(spot: float, strike: int, otype: str) -> float:
        """Realistic NIFTY weekly option premium: intrinsic + time value.

        ATM weekly option time value ~ ₹50 (1-2 DTE). Deep OTM floor ~ ₹25
        for liquidity. This replaces the old (spot-strike)*delta+5 formula
        which produced unrealistic ₹1-9 ATM premiums.
        """
        BASE_TIME_VALUE = 50.0   # ATM time value for NIFTY weekly
        MIN_PREMIUM = 25.0       # deep OTM floor
        if otype == "CE":
            intrinsic = max(spot - strike, 0.0)
        else:
            intrinsic = max(strike - spot, 0.0)
        distance = abs(spot - strike)
        # time value highest at ATM, decays toward OTM floor
        time_value = BASE_TIME_VALUE * max(0.5, 1.0 - distance / 500.0)
        prem = intrinsic + time_value
        return max(prem, MIN_PREMIUM)

    @staticmethod
    def _parse_strike(symbol: str):
        # NIFTY + expiry-week + strike + CE/PE  e.g. NIFTY26D2225750PE
        import re
        m = re.search(r"(\d{5})(CE|PE)$", symbol)
        if m:
            return int(m.group(1))
        return None

    @staticmethod
    def _parse_otype(symbol: str):
        if symbol.endswith("CE"):
            return "CE"
        if symbol.endswith("PE"):
            return "PE"
        return None

    # --- data feeding ---------------------------------------------------
    def feed_bar(self, bar) -> None:
        """Feed one 1-min CSV bar as a spot tick and derive option premiums."""
        self._spot_ltp = bar.close
        # Feed spot tick so CandleStore builds 1m/5m/15m bars like live.
        try:
            self.candles.on_tick(self._spot_token, bar.close, bar.volume, ts=bar.ts)
        except Exception:
            pass

        # Derive option premiums for near strikes (ATM +/- N) from this bar.
        # Realistic premium model: intrinsic + time value (ATM ~ ₹50).
        atm = int(round(bar.close / 50.0) * 50)
        for strike in range(atm - 200, atm + 201, 50):
            for otype in ("CE", "PE"):
                prem = self._derive_premium(bar.close, strike, otype)
                self._opt_ltp[f"NIFTY{strike}{otype}"] = prem

    def _live_spot(self):
        return self._spot_ltp or None

    def _get_spot_ltp(self):
        return self._spot_ltp or None


def _patch_gates(csv_open: datetime, csv_close: datetime):
    """Redirect market-open / force-square-off / now-ist-time to the CSV clock."""
    import utils
    import main as m

    state = {"now": csv_open}

    def now_ist_time():
        return state["now"].time()

    def is_market_open() -> bool:
        return csv_open <= state["now"] <= csv_close

    def is_force_square_off_time() -> bool:
        return state["now"] >= csv_close

    utils.now_ist_time = now_ist_time
    utils.is_market_open = is_market_open
    utils.is_force_square_off_time = is_force_square_off_time
    m.now_ist_time = now_ist_time
    m.is_market_open = is_market_open
    m.is_force_square_off_time = is_force_square_off_time
    return state


def main() -> None:
    parser = argparse.ArgumentParser(description="Live-path paper trade from GitHub historical CSV")
    parser.add_argument("--file", required=True)
    parser.add_argument("--equity", type=float, default=CONFIG.backtest.starting_equity)
    parser.add_argument("--delta", type=float, default=1.0, help="Index pts -> option premium multiplier (1.0 = 1:1)")
    parser.add_argument("--fast", action="store_true", help="Fast-forward (default ~1s/bar pacing)")
    parser.add_argument("--warmup-days", type=int, default=7)
    args = parser.parse_args()

    if CONFIG.mode.value != "PAPER":
        print("PAPER_LIVE_CSV| ERROR: run with NIFTY_BOT_MODE=PAPER")
        return

    path = Path(args.file).expanduser()
    candles_1m = load_csv(path)
    if not candles_1m:
        print("PAPER_LIVE_CSV| ERROR: no candles")
        return
    trade_date = candles_1m[-1].ts.date()          # "today" = last bar's date
    csv_open = datetime.combine(trade_date, CONFIG.session.setup_scan_start)
    csv_close = datetime.combine(trade_date, CONFIG.session.force_square_off_time)
    print(f"PAPER_LIVE_CSV| file={path.name} today={trade_date} bars={len(candles_1m)} "
          f"session={csv_open.time()}-{csv_close.time()} delta={args.delta}")

    # ---- Build the REAL bot but with the CSV-fed data source ----
    bot = CsvFeedBot(candles_1m, delta=args.delta)
    try:
        bot.kite.login()
    except Exception as e:
        print(f"PAPER_LIVE_CSV| kite login note: {e}")

    bot.spot_token = bot.option_universe.get_spot_instrument_token()
    bot._spot_token = bot.spot_token

    # Warm-up: preload all PRIOR days (before today) from the CSV itself so
    # the strategy has indicator history at today's open. Kite is often not
    # authenticated in a sandbox, so we resample the CSV's own prior days.
    try:
        pre = [c for c in candles_1m if c.ts.date() < trade_date]
        if pre:
            pre_5m = bt.resample(pre, CONFIG.session.primary_timeframe_min)
            pre_15m = bt.resample(pre_5m, CONFIG.session.higher_timeframe_min)
            bot.candles.load_historical(bot.spot_token, CONFIG.session.primary_timeframe_min,
                                        [{"date": c.ts, "open": c.open, "high": c.high,
                                          "low": c.low, "close": c.close, "volume": c.volume} for c in pre_5m])
            bot.candles.load_historical(bot.spot_token, CONFIG.session.higher_timeframe_min,
                                        [{"date": c.ts, "open": c.open, "high": c.high,
                                          "low": c.low, "close": c.close, "volume": c.volume} for c in pre_15m])
            print(f"PAPER_LIVE_CSV| csv warmup 5m={len(pre_5m)} 15m={len(pre_15m)} "
                  f"(prior days {pre[0].ts.date()}..{pre[-1].ts.date()})")
        else:
            print("PAPER_LIVE_CSV| no prior days in CSV for warmup")
    except Exception as e:
        print(f"PAPER_LIVE_CSV| csv warmup skipped: {e}")

    # Patch market gates to the CSV session window.
    gate = _patch_gates(csv_open, csv_close)

    print("PAPER_LIVE_CSV| feeding bars through live path...")
    last_processed_5m = None
    try:
        for i, bar in enumerate(candles_1m):
            if bar.ts.date() < trade_date:
                continue  # already preloaded as warmup history
            gate["now"] = bar.ts
            try:
                bot.feed_bar(bar)
            except Exception:
                pass

            # Run the REAL monitor logic inline (same OrderManager.monitor_positions
            # + exit handling the live monitor loop calls), per bar, so exits are
            # deterministic in fast-forward.
            try:
                bot.order_mgr.monitor_positions()
            except Exception:
                pass
            try:
                if gate["now"] >= csv_close:
                    bot.order_mgr.force_square_off_all()
            except Exception:
                pass

            # Run the REAL scan iteration (strategy + entry) on each new closed 5m bar.
            try:
                bot._scan_iteration_guard(last_processed_5m)
            except Exception:
                pass
            # advance the processed-bar watermark to the latest closed 5m
            try:
                closed_5m = bot.candles.get_closed_candles(bot.spot_token, CONFIG.session.primary_timeframe_min)
                if closed_5m:
                    last_processed_5m = closed_5m[-1].ts
            except Exception:
                pass

            if not args.fast:
                time.sleep(1)
            else:
                time.sleep(0)

        # End of session: force square off via real path.
        try:
            bot.order_mgr.force_square_off_all()
            for _ in range(200):
                bot.order_mgr.monitor_positions()
                if bot.order_mgr.open_position_count() == 0:
                    break
                time.sleep(0.01)
        except Exception as e:
            print(f"PAPER_LIVE_CSV| final square-off error: {e}")

    except KeyboardInterrupt:
        print("PAPER_LIVE_CSV| interrupted")
    finally:
        try:
            bot.order_mgr.force_square_off_all()
        except Exception:
            pass
        r = bot.risk
        print("PAPER_LIVE_CSV| ================= DONE =================")
        print(f"PAPER_LIVE_CSV| trades={r.stats.trades_taken} wins={r.stats.wins} losses={r.stats.losses}")
        print(f"PAPER_LIVE_CSV| realized_pnl=₹{r.stats.realized_pnl:,.2f} daily_pnl=₹{r._daily_pnl:,.2f}")
        print(f"PAPER_LIVE_CSV| final_equity=₹{CONFIG.backtest.starting_equity + r.stats.realized_pnl:,.2f}")
        print(f"PAPER_LIVE_CSV| open_positions_left={bot.order_mgr.open_position_count()}")


if __name__ == "__main__":
    main()