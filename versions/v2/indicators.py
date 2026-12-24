"""
indicators.py
=============
Pure functions operating on lists of closed Candle objects. No I/O,
no state - everything here is deterministic and testable, and shared
identically between live/paper and backtest so results never diverge
between modes.

All EMA/ADX/ATR values here are computed using ONLY candles passed in,
so callers must never pass an in-progress candle (market_data.py
enforces that boundary).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from utils import Candle


def ema_series(closes: list[float], period: int) -> list[float]:
    if len(closes) < period:
        return []
    k = 2.0 / (period + 1)
    ema_vals = [sum(closes[:period]) / period]
    for price in closes[period:]:
        ema_vals.append(price * k + ema_vals[-1] * (1 - k))
    return ema_vals


def latest_ema(closes: list[float], period: int) -> Optional[float]:
    series = ema_series(closes, period)
    return series[-1] if series else None


def true_range(prev_close: float, high: float, low: float) -> float:
    return max(high - low, abs(high - prev_close), abs(low - prev_close))


def atr(candles: list[Candle], period: int) -> Optional[float]:
    if len(candles) < period + 1:
        return None
    trs = [
        true_range(candles[i - 1].close, candles[i].high, candles[i].low)
        for i in range(1, len(candles))
    ]
    if len(trs) < period:
        return None
    # Wilder's smoothing
    atr_val = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr_val = (atr_val * (period - 1) + tr) / period
    return atr_val


def adx(candles: list[Candle], period: int) -> Optional[float]:
    if len(candles) < period * 2:
        return None

    plus_dm, minus_dm, trs = [], [], []
    for i in range(1, len(candles)):
        up_move = candles[i].high - candles[i - 1].high
        down_move = candles[i - 1].low - candles[i].low
        plus_dm.append(up_move if (up_move > down_move and up_move > 0) else 0.0)
        minus_dm.append(down_move if (down_move > up_move and down_move > 0) else 0.0)
        trs.append(true_range(candles[i - 1].close, candles[i].high, candles[i].low))

    def wilder_smooth(values: list[float], period: int) -> list[float]:
        smoothed = [sum(values[:period])]
        for v in values[period:]:
            smoothed.append(smoothed[-1] - (smoothed[-1] / period) + v)
        return smoothed

    if len(trs) < period:
        return None

    smoothed_tr = wilder_smooth(trs, period)
    smoothed_plus_dm = wilder_smooth(plus_dm, period)
    smoothed_minus_dm = wilder_smooth(minus_dm, period)

    dx_values = []
    for tr_s, pdm_s, mdm_s in zip(smoothed_tr, smoothed_plus_dm, smoothed_minus_dm):
        if tr_s == 0:
            dx_values.append(0.0)
            continue
        plus_di = 100 * (pdm_s / tr_s)
        minus_di = 100 * (mdm_s / tr_s)
        di_sum = plus_di + minus_di
        dx = 100 * (abs(plus_di - minus_di) / di_sum) if di_sum != 0 else 0.0
        dx_values.append(dx)

    if len(dx_values) < period:
        return None
    return sum(dx_values[-period:]) / period


def adx_directional(candles: list[Candle], period: int) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Returns (adx, plus_di, minus_di) using Wilder smoothing.

    Same calculation as adx() but also exposes the directional indicators
    needed for the "trend alignment" entry rule (plus_di > minus_di etc.).
    """
    if len(candles) < period * 2:
        return None, None, None

    plus_dm, minus_dm, trs = [], [], []
    for i in range(1, len(candles)):
        up_move = candles[i].high - candles[i - 1].high
        down_move = candles[i - 1].low - candles[i].low
        plus_dm.append(up_move if (up_move > down_move and up_move > 0) else 0.0)
        minus_dm.append(down_move if (down_move > up_move and down_move > 0) else 0.0)
        trs.append(true_range(candles[i - 1].close, candles[i].high, candles[i].low))

    def wilder_smooth(values: list[float], period: int) -> list[float]:
        smoothed = [sum(values[:period])]
        for v in values[period:]:
            smoothed.append(smoothed[-1] - (smoothed[-1] / period) + v)
        return smoothed

    if len(trs) < period:
        return None, None, None

    smoothed_tr = wilder_smooth(trs, period)
    smoothed_plus_dm = wilder_smooth(plus_dm, period)
    smoothed_minus_dm = wilder_smooth(minus_dm, period)

    plus_di_vals, minus_di_vals, dx_vals = [], [], []
    for tr_s, pdm_s, mdm_s in zip(smoothed_tr, smoothed_plus_dm, smoothed_minus_dm):
        if tr_s == 0:
            plus_di_vals.append(0.0); minus_di_vals.append(0.0); dx_vals.append(0.0)
            continue
        plus_di = 100 * (pdm_s / tr_s)
        minus_di = 100 * (mdm_s / tr_s)
        di_sum = plus_di + minus_di
        dx = 100 * (abs(plus_di - minus_di) / di_sum) if di_sum != 0 else 0.0
        plus_di_vals.append(plus_di)
        minus_di_vals.append(minus_di)
        dx_vals.append(dx)

    if len(dx_vals) < period:
        return None, None, None
    adx_val = sum(dx_vals[-period:]) / period
    return adx_val, plus_di_vals[-1], minus_di_vals[-1]


@dataclass
class CandleShape:
    body: float
    range_: float
    body_pct: float
    is_bullish: bool
    is_bearish: bool


def candle_shape(c: Candle) -> CandleShape:
    body = abs(c.close - c.open)
    rng = max(c.high - c.low, 1e-9)
    return CandleShape(
        body=body,
        range_=rng,
        body_pct=body / rng,
        is_bullish=c.close > c.open,
        is_bearish=c.close < c.open,
    )


def is_strong_bull_candle(c: Candle, min_body_pct: float) -> bool:
    s = candle_shape(c)
    return s.is_bullish and s.body_pct >= min_body_pct


def is_strong_bear_candle(c: Candle, min_body_pct: float) -> bool:
    s = candle_shape(c)
    return s.is_bearish and s.body_pct >= min_body_pct


def is_bullish_engulfing(prev: Candle, cur: Candle) -> bool:
    return (
        cur.close > cur.open
        and prev.close < prev.open
        and cur.close >= prev.open
        and cur.open <= prev.close
    )


def is_bearish_engulfing(prev: Candle, cur: Candle) -> bool:
    return (
        cur.close < cur.open
        and prev.close > prev.open
        and cur.close <= prev.open
        and cur.open >= prev.close
    )


def is_hammer(c: Candle) -> bool:
    s = candle_shape(c)
    lower_wick = min(c.open, c.close) - c.low
    upper_wick = c.high - max(c.open, c.close)
    return lower_wick >= 2 * s.body and upper_wick <= s.body * 0.5 and s.body_pct > 0


def is_shooting_star(c: Candle) -> bool:
    s = candle_shape(c)
    upper_wick = c.high - max(c.open, c.close)
    lower_wick = min(c.open, c.close) - c.low
    return upper_wick >= 2 * s.body and lower_wick <= s.body * 0.5 and s.body_pct > 0


def volume_confirms(cur: Candle, prev: Candle) -> bool:
    return cur.volume > prev.volume


def ema_is_flat(closes: list[float], period: int, lookback: int, min_move_points: float) -> bool:
    """True if EMA(period) has moved less than min_move_points over the lookback window."""
    series = ema_series(closes, period)
    if len(series) < lookback + 1:
        return True  # not enough data -> treat as flat/unsafe
    move = abs(series[-1] - series[-1 - lookback])
    return move < min_move_points


def vwap_cross_count(candles: list[Candle], vwap_values: list[float], lookback: int) -> int:
    """Counts how many times close crossed VWAP over the last `lookback` candles."""
    n = min(lookback, len(candles) - 1, len(vwap_values) - 1)
    if n <= 0:
        return 0
    crosses = 0
    for i in range(-n, 0):
        prev_above = candles[i - 1].close > vwap_values[i - 1]
        cur_above = candles[i].close > vwap_values[i]
        if prev_above != cur_above:
            crosses += 1
    return crosses


def swing_high(candles: list[Candle], lookback: int) -> Optional[float]:
    if not candles:
        return None
    window = candles[-lookback:] if lookback else candles
    return max(c.high for c in window)


def swing_low(candles: list[Candle], lookback: int) -> Optional[float]:
    if not candles:
        return None
    window = candles[-lookback:] if lookback else candles
    return min(c.low for c in window)


def supertrend(candles: list[Candle], period: int = 10, multiplier: float = 3.0) -> list[Optional[float]]:
    """SuperTrend indicator.

    Returns list of ST values per candle. None for warmup candles.
    ST below price = uptrend (buy CE). ST above price = downtrend (buy PE).
    """
    n = len(candles)
    if n < period + 1:
        return [None] * n

    atr_vals = atr(candles, period)
    if atr_vals is None:
        return [None] * n

    # Compute basic bands
    hl2 = [(c.high + c.low) / 2.0 for c in candles]
    basic_upper = [hl2[i] + multiplier * atr_vals for i in range(n)]
    basic_lower = [hl2[i] - multiplier * atr_vals for i in range(n)]

    final_upper = [0.0] * n
    final_lower = [0.0] * n
    st = [None] * n

    # Initialize first valid ST
    final_upper[period] = basic_upper[period]
    final_lower[period] = basic_lower[period]
    # Trend: True = uptrend (price above ST), False = downtrend
    trend_up = candles[period].close > final_upper[period]
    st[period] = final_lower[period] if trend_up else final_upper[period]

    for i in range(period + 1, n):
        # Final upper band
        if basic_upper[i] < final_upper[i - 1] or candles[i - 1].close > final_upper[i - 1]:
            final_upper[i] = basic_upper[i]
        else:
            final_upper[i] = final_upper[i - 1]

        # Final lower band
        if basic_lower[i] > final_lower[i - 1] or candles[i - 1].close < final_lower[i - 1]:
            final_lower[i] = basic_lower[i]
        else:
            final_lower[i] = final_lower[i - 1]

        # Determine ST and trend
        if st[i - 1] == final_upper[i - 1]:
            # Was in downtrend
            if candles[i].close <= final_upper[i]:
                st[i] = final_upper[i]
                trend_up = False
            else:
                st[i] = final_lower[i]
                trend_up = True
        else:
            # Was in uptrend
            if candles[i].close >= final_lower[i]:
                st[i] = final_lower[i]
                trend_up = True
            else:
                st[i] = final_upper[i]
                trend_up = False

    return st


def supertrend_trend(candles: list[Candle], period: int = 10, multiplier: float = 3.0) -> Optional[bool]:
    """Returns True if current SuperTrend is in uptrend (price above ST = buy CE),
    False if downtrend (price below ST = buy PE), None if insufficient data."""
    st_vals = supertrend(candles, period, multiplier)
    if not st_vals or st_vals[-1] is None:
        return None
    return candles[-1].close > st_vals[-1]


def donchian_channel(candles: list[Candle], period: int) -> tuple[list[float], list[float]]:
    """Donchian channel: (upper, lower) - highest high / lowest low over period."""
    n = len(candles)
    upper = [0.0] * n
    lower = [0.0] * n
    if n < period:
        return upper, lower
    for i in range(period - 1, n):
        window = candles[i - period + 1:i + 1]
        upper[i] = max(c.high for c in window)
        lower[i] = min(c.low for c in window)
    return upper, lower


def vwap_series(candles: list[Candle], period: int) -> list[float]:
    """VWAP over rolling period."""
    n = len(candles)
    out = [0.0] * n
    if n < period:
        return out
    for i in range(period - 1, n):
        window = candles[i - period + 1:i + 1]
        tp_sum = sum((c.high + c.low + c.close) / 3 * c.volume for c in window)
        vol_sum = sum(c.volume for c in window)
        out[i] = tp_sum / vol_sum if vol_sum > 0 else 0.0
    return out


def ema_series_full(closes: list[float], period: int) -> list[float]:
    """Full EMA series (not just latest)."""
    if len(closes) < period:
        return [0.0] * len(closes)
    k = 2.0 / (period + 1)
    ema_vals = [0.0] * (period - 1)
    ema_vals.append(sum(closes[:period]) / period)
    for price in closes[period:]:
        ema_vals.append(price * k + ema_vals[-1] * (1 - k))
    return ema_vals


def macd(closes: list[float], fast: int = 12, slow: int = 26, signal: int = 9) -> tuple[list[float], list[float], list[float]]:
    """MACD: returns (macd_line, signal_line, histogram)."""
    ema_fast = ema_series_full(closes, fast)
    ema_slow = ema_series_full(closes, slow)
    n = len(closes)
    macd_line = [0.0] * n
    signal_line = [0.0] * n
    histogram = [0.0] * n
    if len(ema_fast) != n or len(ema_slow) != n:
        return macd_line, signal_line, histogram
    for i in range(n):
        macd_line[i] = ema_fast[i] - ema_slow[i]
    k = 2.0 / (signal + 1)
    sig = 0.0
    for i in range(n):
        sig = macd_line[i] * k + sig * (1 - k)
        signal_line[i] = sig
        histogram[i] = macd_line[i] - sig
    return macd_line, signal_line, histogram


def volume_avg_series(candles: list[Candle], period: int) -> list[float]:
    """Rolling average volume."""
    n = len(candles)
    out = [0.0] * n
    if n < period:
        return out
    for i in range(period - 1, n):
        window = candles[i - period + 1:i + 1]
        out[i] = sum(c.volume for c in window) / period
    return out


def is_trend_day(candles: list[Candle], config) -> tuple[bool, str]:
    """
    Trend day filter for capturing big moves (100+ pts).
    Checks morning conditions (09:20-09:45) to predict trend day.
    Returns (is_trend_day, reason_string)
    """
    if len(candles) < 200:
        return False, "INSUFFICIENT_DATA"
    
    # Check at or near market open (09:20-09:45)
    last_time = candles[-1].ts.time()
    from datetime import time
    if not (time(9, 20) <= last_time <= time(9, 45)):
        return False, f"WRONG_TIME_FOR_TREND_CHECK={last_time}"
    
    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    volumes = [c.volume for c in candles]
    
    # ADX > 20 at market open (relaxed from 25)
    adx_val = adx(candles, config.indicators.adx_period)
    if adx_val is None or adx_val <= 20:
        return False, f"ADX_LOW={adx_val}"
    
    # Volume surge > 1.2x 20-period avg (relaxed from 1.5x)
    vol_avg = volume_avg_series(candles, 20)
    if volumes[-1] <= 1.2 * vol_avg[-1]:
        return False, f"NO_VOL_SURGE vol={volumes[-1]} avg={vol_avg[-1]:.0f}"
    
    # Price > VWAP + 0.5*ATR (relaxed from 1.0)
    vwap_vals = vwap_series(candles, 20)
    atr_val = atr(candles, 14)
    if atr_val is None or closes[-1] <= vwap_vals[-1] + 0.5 * atr_val:
        return False, f"BELOW_VWAP_ATR close={closes[-1]:.1f} vwap={vwap_vals[-1]:.1f} atr={atr_val}"
    
    # EMA stack: 9 > 20 > 50 (relaxed - removed 200 requirement)
    ema9 = ema_series_full(closes, 9)
    ema20 = ema_series_full(closes, 20)
    ema50 = ema_series_full(closes, 50)
    if not (ema9[-1] > ema20[-1] > ema50[-1]):
        return False, f"EMA_STACK_FAIL 9={ema9[-1]:.1f} 20={ema20[-1]:.1f} 50={ema50[-1]:.1f}"
    
    # MACD hist expanding for 2 candles (relaxed from 3)
    _, _, macd_hist = macd(closes)
    if not (macd_hist[-1] > macd_hist[-2]):
        return False, f"MACD_HIST_NOT_EXPANDING h1={macd_hist[-1]:.2f} h2={macd_hist[-2]:.2f}"
    
    return True, f"TREND_DAY adx={adx_val:.1f} vol_surge={volumes[-1]/vol_avg[-1]:.1f}x vwap_atr={closes[-1]-vwap_vals[-1]-atr_val:.0f}"