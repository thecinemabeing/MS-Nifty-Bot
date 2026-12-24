"""
paper_replay.py
===============
Replays historical 1-min NIFTY spot data through the REAL paper execution
path (StrategyEngine + OrderManager + AngelOne paper broker) so the live
ladder/trailing logic can be validated bar-by-bar against backtest.py.

Index levels are fed as the option "premium" LTP (1 index point = 1 premium
point, exactly how backtest.py measures distances); rupee P&L is then scaled
by --delta and charged commission per trade, matching backtest.py.

Run:
    NIFTY_BOT_MODE=PAPER python3 paper_replay.py \
        --file ~/.nifty_bot/backtest_data/NIFTY50_1min_2026-12-01to07.csv
"""

from __future__ import annotations

import argparse
import csv
import logging
import time
from pathlib import Path

logging.disable(logging.CRITICAL)

from config import CONFIG
from angelone_api import AngelOneAPI
from order_manager import OrderManager
from risk_manager import RiskManager
from strategy import StrategyEngine
from backtest import load_csv, resample, compute_vwap_series
from utils import OptionContract, TradeSide


def main() -> None:
    parser = argparse.ArgumentParser(description="Paper-execution replay of historical NIFTY data")
    parser.add_argument("--file", required=True)
    parser.add_argument("--equity", type=float, default=CONFIG.backtest.starting_equity)
    parser.add_argument("--delta", type=float, default=0.55)
    parser.add_argument("--lot-size", type=int, default=65)
    args = parser.parse_args()

    if CONFIG.mode.value != "PAPER":
        print("REPLAY| ERROR: run with NIFTY_BOT_MODE=PAPER")
        return

    path = Path(args.file).expanduser()
    candles = load_csv(path)
    candles_15m = resample(candles, CONFIG.session.higher_timeframe_min)
    vwap_series = compute_vwap_series(candles)

    kite = AngelOneAPI()
    kite.set_paper_equity(args.equity)

    ltp_box = {"v": 0.0}
    ts_box = {"v": None}
    om = OrderManager(kite, lambda _s: ltp_box["v"] or None)

    risk = RiskManager(starting_equity=args.equity)
    exits: list[dict] = []

    def on_exit(symbol, result) -> None:
        points = result.pnl / args.lot_size if args.lot_size else 0.0
        rupees = points * args.delta * args.lot_size - CONFIG.backtest.commission_per_lot
        risk.record_trade_result(rupees)
        exits.append({
            "exit_time": ts_box["v"],
            "symbol": symbol,
            "option_type": result.option_type or "",
            "exit_price": round(result.exit_price, 2),
            "points": round(points, 2),
            "rupees": round(rupees, 2),
            "reason": result.reason,
        })

    om.on_exit(on_exit)
    engine = StrategyEngine()

    def flush_open() -> None:
        if om.open_position_count() == 0:
            return
        om.force_square_off_all()
        for _ in range(100):
            om.monitor_positions()
            if om.open_position_count() == 0:
                return
            time.sleep(0.05)

    ladder = bool(getattr(CONFIG.trade_mgmt, "enable_profit_ladder", False))
    last_date = None
    last_15m_bucket = None
    visible_15m: list = []

    for i in range(len(candles)):
        bar = candles[i]
        ltp_box["v"] = bar.close
        ts_box["v"] = bar.ts
        cur_time = bar.ts.time()
        cur_date = bar.ts.date()

        if last_date is not None and cur_date != last_date:
            flush_open()
            risk.reset_daily_counters()
        last_date = cur_date

        bucket = bar.ts.replace(
            minute=(bar.ts.minute // CONFIG.session.higher_timeframe_min) * CONFIG.session.higher_timeframe_min,
            second=0, microsecond=0)
        if bucket != last_15m_bucket:
            visible_15m = [c for c in candles_15m if c.ts < bucket]
            last_15m_bucket = bucket

        om.monitor_positions()

        if cur_time >= CONFIG.session.force_square_off_time:
            flush_open()
            continue

        if om.open_position_count() > 0:
            continue
        if not (CONFIG.session.setup_scan_start <= cur_time <= CONFIG.session.last_entry_time):
            continue
        allowed, _ = risk.can_take_new_trade()
        if not allowed:
            continue
        window_5m = candles[: i + 1]
        if len(window_5m) < 60 or len(visible_15m) < 60:
            continue

        signal = engine.evaluate(window_5m, visible_15m, vwap_series[: i + 1], symbol="NIFTY")
        if signal.side == TradeSide.NONE:
            continue

        strike = int(round(signal.entry_price / 50.0) * 50)
        otype = "CE" if signal.side == TradeSide.LONG else "PE"
        contract = OptionContract(
            tradingsymbol=f"NIFTY{strike}{otype}",
            strike=strike,
            option_type=otype,
            expiry="2026-12-09",
            instrument_token=999001,
            lot_size=args.lot_size,
        )
        slip = CONFIG.backtest.slippage_points
        premium = bar.close + slip if signal.side == TradeSide.LONG else bar.close - slip
        if ladder:
            sl_distance = CONFIG.trade_mgmt.ladder_sl_below_target_premium_points
            target_distance = CONFIG.trade_mgmt.ladder_first_target_premium_points
        else:
            sl_distance = abs(signal.entry_price - signal.stop_loss)
            target_distance = abs(signal.target - signal.entry_price)

        om.enter_position(
            contract=contract,
            side=TradeSide.LONG,
            quantity=args.lot_size,
            entry_price=premium,
            stop_loss=max(premium - sl_distance, 0.05),
            target=premium + target_distance,
            initial_sl=sl_distance,
            entry_adx=signal.adx,
        )
        om.monitor_positions()

    flush_open()

    wins = [e for e in exits if e["rupees"] > 0]
    losses = [e for e in exits if e["rupees"] <= 0]
    gross_profit = sum(e["rupees"] for e in wins)
    gross_loss = abs(sum(e["rupees"] for e in losses))
    total = sum(e["rupees"] for e in exits)
    equity = args.equity
    peak = equity
    max_dd = 0.0
    for e in exits:
        equity += e["rupees"]
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak * 100 if peak else 0.0)

    print(f"REPLAY| file={path.name} ladder={ladder} delta={args.delta} lot={args.lot_size}")
    print(f"REPLAY| trades={len(exits)} wins={len(wins)} losses={len(losses)} "
          f"win_rate={round(len(wins) / len(exits) * 100, 2) if exits else 0}%")
    print(f"REPLAY| total_pnl=₹{total:,.2f} gross_profit=₹{gross_profit:,.2f} gross_loss=₹{gross_loss:,.2f} "
          f"profit_factor={round(gross_profit / gross_loss, 2) if gross_loss else 0}")
    print(f"REPLAY| avg_win=₹{round(gross_profit / len(wins), 2) if wins else 0} "
          f"avg_loss=₹{round(-gross_loss / len(losses), 2) if losses else 0} "
          f"expectancy=₹{round(total / len(exits), 2) if exits else 0} max_drawdown={round(max_dd, 2)}%")
    print(f"REPLAY| final_equity=₹{args.equity + total:,.2f} open_positions_left={om.open_position_count()}")

    out_path = CONFIG.backtest.results_dir / f"paper_replay_{path.stem}_results.csv"
    with open(out_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["exit_time", "symbol", "option_type", "exit_price", "points_pnl", "rupee_pnl", "reason"])
        for e in exits:
            writer.writerow([e["exit_time"], e["symbol"], e["option_type"], e["exit_price"],
                             e["points"], e["rupees"], e["reason"]])
    print(f"REPLAY| trade log written to {out_path}")


if __name__ == "__main__":
    main()
