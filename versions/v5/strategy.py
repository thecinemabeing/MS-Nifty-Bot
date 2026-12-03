"""
Strategy — SuperTrend All Day + Trend Day Quality Filter
=========================================================
Primary signal: SuperTrend(10,3) on 15min chart
- Entry: Price closes above ST line (green) → LONG; below ST line (red) → SHORT
- Exit: Price closes back across ST line (flip)
- Trend day filter (ADX>20, vol>1.3x, VWAP+0.5ATR, EMA 9>20>50, MACD expand, ST aligned) as quality gate
"""

from __future__ import annotations

from typing import Optional

from config import CONFIG
from indicators import (
    adx,
    atr,
    ema_series_full,
    supertrend,
    vwap_series,
    macd,
    volume_avg_series,
    is_trend_day,
)
from logger import get_logger
from utils import Signal, TradeSide, Candle

_log = get_logger("strategy")


class StrategyEngine:
    def __init__(self) -> None:
        self._last_signal_side: TradeSide = TradeSide.NONE
        self._trend_day_quality: bool = False
        self._last_st_trend: Optional[bool] = None  # Track ST trend state for flip detection

    def evaluate(
        self,
        closed_5m: list[Candle],
        closed_15m: list[Candle],
        vwap_series: list[float],
        symbol: str = "NIFTY",
    ) -> Signal:
        # Use 15min candles for SuperTrend (as specified)
        if len(closed_15m) < 50:
            return Signal(side=TradeSide.NONE, reason="INSUFFICIENT_15M_DATA")

        current_date = closed_15m[-1].ts.date()
        current_time = closed_15m[-1].ts.time()
        from datetime import time as _t

        # Check trend day quality at 09:20-09:45 (once per day)
        if _t(9, 20) <= current_time <= _t(9, 45):
            if getattr(CONFIG.strategy, 'trend_day_filter', False):
                trend_day, trend_reason = is_trend_day(closed_5m, CONFIG)
                self._trend_day_quality = trend_day
                if trend_day:
                    _log.info(f"TREND DAY QUALITY: PASS at {current_time} - {trend_reason}")
                else:
                    _log.info(f"TREND DAY QUALITY: FAIL at {current_time} - {trend_reason}")

        # Force square-off time - no new entries
        if current_time >= _t(15, 15):
            return Signal(side=TradeSide.NONE, reason="FORCE_SQUARE_OFF_TIME")

        # Get 15min data for SuperTrend
        closes_15m = [c.close for c in closed_15m]
        
        st_period = getattr(CONFIG.indicators, 'supertrend_period', 10)
        st_mult = getattr(CONFIG.indicators, 'supertrend_multiplier', 3.0)
        st_vals = supertrend(closed_15m, st_period, st_mult)
        
        if not st_vals or st_vals[-1] is None:
            return Signal(side=TradeSide.NONE, reason="ST_NOT_READY")

        st_val = st_vals[-1]
        current_price = closes_15m[-1]
        st_trend_up = current_price > st_val

        # Detect SuperTrend flip (entry signal)
        if self._last_st_trend is not None and self._last_st_trend != st_trend_up:
            # Flip detected - this is our entry signal
            side = TradeSide.LONG if st_trend_up else TradeSide.SHORT
            reason = "ST_FLIP_UP" if st_trend_up else "ST_FLIP_DOWN"
            
            # Apply trend day quality filter - only take trades if trend day quality is good
            # OR if not a trend day, require higher ADX
            adx_val = adx(closed_5m, CONFIG.indicators.adx_period)
            adx_threshold = CONFIG.strategy.trend_day_adx_min if self._trend_day_quality else CONFIG.strategy.adx_min
            
            if adx_val is None or adx_val < adx_threshold:
                _log.info(f"ST flip ignored: ADX {adx_val:.1f} < threshold {adx_threshold} (trend_quality={self._trend_day_quality})")
            else:
                atr_val = atr(closed_5m, CONFIG.indicators.atr_period)
                
                # Use trend day params if quality pass, else base params
                if self._trend_day_quality:
                    sl_distance = CONFIG.strategy.trend_day_fixed_sl
                    target_distance = CONFIG.strategy.trend_day_fixed_sl * CONFIG.strategy.trend_day_target_mult
                    trail_start = CONFIG.strategy.trend_day_trail_start
                    trail_lock = CONFIG.strategy.trend_day_trail_lock
                else:
                    sl_distance = CONFIG.trade_mgmt.fixed_sl_premium_points
                    target_distance = CONFIG.trade_mgmt.fixed_target_premium_points
                    trail_start = CONFIG.trade_mgmt.trail_start_premium_points
                    trail_lock = CONFIG.trade_mgmt.trail_initial_lock_premium_points

                entry_price = current_price
                stop_loss = entry_price - sl_distance
                target = entry_price + target_distance

                self._last_st_trend = st_trend_up
                return Signal(
                    side=side,
                    reason=reason,
                    entry_price=entry_price,
                    stop_loss=round(stop_loss, 2),
                    target=round(target, 2),
                    swing_level=round(st_val, 2),
                    confidence_notes=f"st={st_val:.2f} adx={adx_val:.1f} atr={atr_val:.1f} trend_quality={self._trend_day_quality}",
                    adx=adx_val,
                    atr=atr_val,
                    trend_day=self._trend_day_quality,
                    trail_start=trail_start,
                    trail_lock=trail_lock,
                )

        # Update last ST trend state
        self._last_st_trend = st_trend_up

        # Check for exit on existing position (handled by order_manager via ST trailing)
        # But we can also signal exit on ST flip against position
        # This is mainly handled by order_manager's SL at ST line

        return Signal(side=TradeSide.NONE, reason="NO_FLIP")