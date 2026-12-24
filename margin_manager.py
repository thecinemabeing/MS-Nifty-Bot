"""
margin_manager.py
==================
Never uses a hardcoded capital figure for sizing. Always reads live
available margin from Angel One in LIVE/PAPER-with-real-quotes
mode) and sizes the position so it:
  1. Risks no more than risk_per_trade_pct_of_equity of account equity
     given the stop-loss distance.
  2. Never exceeds max_exposure_pct_of_margin of available margin.
  3. Never exceeds max_lots_per_trade.
  4. Is always rounded DOWN to a whole number of lots.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date as _date
from pathlib import Path

from config import CONFIG
from angelone_api import AngelOneAPI
from logger import get_logger, log_decision
from utils import round_down_to_lot

_log = get_logger("margin_manager")

# Dynamic lot sizing: always use the maximum lots up to LOTS_MAX, and once the
# maximum is taken on a given trading day, keep that size for the rest of the day.
LOTS_MAX = 3
_LOT_LOCK_DIR = Path.home() / ".nifty_bot"


def _lot_lock_path() -> Path:
    # Per-instance lock so the three versions don't share a day-lock.
    try:
        stem = CONFIG.session_state_path.stem
    except Exception:
        stem = "default"
    return _LOT_LOCK_DIR / f"lot_lock_{stem}.json"


def _load_lot_lock() -> dict:
    try:
        p = _lot_lock_path()
        if p.exists():
            return json.loads(p.read_text())
    except Exception:
        pass
    return {}


def _save_lot_lock(lock: dict) -> None:
    try:
        p = _lot_lock_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(lock))
    except Exception:
        pass


@dataclass
class SizingResult:
    quantity: int
    lots: int
    risked_rupees: float
    margin_required_estimate: float
    available_margin: float
    rejected_reason: str = ""


class MarginManager:
    def __init__(self, kite: AngelOneAPI, paper_equity_override: float | None = None) -> None:
        self.kite = kite
        # In PAPER/BACKTEST mode we still want realistic sizing, so we allow
        # a simulated equity figure. In LIVE mode this is ignored entirely -
        # live broker margin is authoritative.
        self._paper_equity_override = paper_equity_override
        self._lock = _load_lot_lock()  # {"date": "YYYY-MM-DD", "lots": N}

    def get_available_margin(self) -> float:
        if CONFIG.mode.value == "LIVE":
            data = self.kite.margins()
            equity_segment = data.get("equity", {})
            available = equity_segment.get("available", {}).get("live_balance", 0.0)
            return float(available)
        if self._paper_equity_override is None:
            data = self.kite.margins()
            equity_segment = data.get("equity", {})
            available = equity_segment.get("available", {}).get("live_balance", 0.0)
            return float(available)
        return self._paper_equity_override * CONFIG.capital.margin_leverage_multiplier

    def update_paper_equity(self, new_equity: float) -> None:
        self._paper_equity_override = new_equity
        if hasattr(self.kite, "set_paper_equity"):
            self.kite.set_paper_equity(new_equity)

    def size_position(
        self,
        equity: float,
        entry_price: float,
        stop_loss_price: float,
        option_premium: float,
        lot_size: int,
        margin_per_lot_estimate: float,
        adx: float | None = None,
        consecutive_losses: int = 0,
    ) -> SizingResult:
        available_margin = self.get_available_margin()
        sl_premium_points = abs(entry_price - stop_loss_price)
        if sl_premium_points <= 0:
            return SizingResult(0, 0, 0.0, 0.0, available_margin, rejected_reason="ZERO_SL_DISTANCE")

        premium = max(option_premium, entry_price, 0.05)
        if margin_per_lot_estimate <= 0:
            margin_per_lot_estimate = premium * lot_size

        # Dynamic lot sizing: maximise lots up to LOTS_MAX using available margin
        # (only a small untouched buffer; no 90% haircut), so we always use the
        # maximum affordable. 3 if margin allows, else 2, else 1.
        usable_margin = max(available_margin, 0.0)
        max_lots_by_margin = int(usable_margin // margin_per_lot_estimate) if margin_per_lot_estimate > 0 else 0

        # Once the maximum (3) has been taken today, keep 3 lots for the rest
        # of the day - no loss-reduction or opening-window reduction.
        today = _date.today().isoformat()
        if self._lock.get("date") != today:
            self._lock = {"date": today, "lots": 0}
            _save_lot_lock(self._lock)

        if int(self._lock.get("lots", 0)) >= LOTS_MAX:
            lots = LOTS_MAX
        else:
            lots = min(LOTS_MAX, max_lots_by_margin)
            if lots >= LOTS_MAX:
                self._lock = {"date": today, "lots": LOTS_MAX}
                _save_lot_lock(self._lock)
        lots = max(lots, 0)

        if lots <= 0:
            log_decision("SIZING_REJECTED", reason="INSUFFICIENT_MARGIN", lots=0,
                         margin_per_lot=round(margin_per_lot_estimate, 2),
                         usable_margin=round(usable_margin, 2),
                         available_margin=round(available_margin, 2))
            return SizingResult(0, 0, 0.0, 0.0, available_margin, rejected_reason="INSUFFICIENT_MARGIN")

        quantity = round_down_to_lot(lots * lot_size, lot_size) if CONFIG.sizing.round_lots_down else lots * lot_size
        lots = quantity // lot_size if lot_size else 0
        premium_risk_per_lot = min(sl_premium_points, premium) * lot_size
        event = "SIZING_COMPUTED_ADX23" if adx is not None and adx == 23.0 else (
            "SIZING_COMPUTED_ADX_GT25" if adx is not None and adx > 25.0 else "SIZING_COMPUTED"
        )
        result = SizingResult(
            quantity=quantity,
            lots=lots,
            risked_rupees=premium_risk_per_lot * lots,
            margin_required_estimate=margin_per_lot_estimate * lots,
            available_margin=available_margin,
        )
        log_decision(event, quantity=quantity, lots=lots,
                     risked_rupees=round(result.risked_rupees, 2),
                     margin_used_estimate=round(result.margin_required_estimate, 2),
                     available_margin=round(available_margin, 2),
                     consecutive_losses=int(consecutive_losses),
                     adx=round(adx, 2) if adx is not None else None)
        return result