"""
option_selector.py
===================
Resolves "NIFTY spot is at X, I want to go long/short" into a concrete
tradeable option contract with delta-based strike selection and
volume/OI confirmation.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Optional, List, Tuple

from config import CONFIG
from kite_api import KiteAPI
from logger import get_logger
from utils import OptionContract, TradeSide, round_to_strike_step

_log = get_logger("option_selector")


class OptionUniverse:
    """Caches the NFO instrument dump for the day and answers ATM lookups."""

    def __init__(self, kite: KiteAPI) -> None:
        self.kite = kite
        self._instruments: list[dict] = []
        self._loaded_date: Optional[date] = None

    def refresh(self) -> None:
        today = date.today()
        if self._loaded_date == today and self._instruments:
            return
        self._instruments = self.kite.instruments(CONFIG.instrument.option_exchange)
        self._instruments = [
            i for i in self._instruments
            if i["name"] == CONFIG.instrument.underlying_tradingsymbol_prefix
            and i["segment"] == "NFO-OPT"
        ]
        self._loaded_date = today
        _log.info("Loaded %d NIFTY option instruments for %s", len(self._instruments), today)

    def nearest_weekly_expiry(self) -> date:
        self.refresh()
        today = date.today()
        expiries = sorted({i["expiry"] for i in self._instruments if i["expiry"] >= today})
        if not expiries:
            raise RuntimeError("No upcoming NIFTY weekly expiries found in instrument dump.")
        return expiries[0]

    def get_option_chain(self, spot_price: float, side: TradeSide, expiry: date) -> List[dict]:
        """Get all strikes for the given side and expiry around spot."""
        self.refresh()
        option_type = CONFIG.instrument.option_type_ce if side == TradeSide.LONG else CONFIG.instrument.option_type_pe
        strikes = sorted({i["strike"] for i in self._instruments 
                          if i["expiry"] == expiry and i["instrument_type"] == option_type})
        # Filter strikes within reasonable range of spot (±1000 points)
        valid_strikes = [s for s in strikes if abs(s - spot_price) <= 1000]
        candidates = [
            i for i in self._instruments
            if i["expiry"] == expiry and i["instrument_type"] == option_type
            and i["strike"] in valid_strikes
        ]
        return candidates

    def select_best_strike_by_delta(self, spot_price: float, side: TradeSide, expiry: date,
                                     target_delta: float = 0.55) -> Optional[dict]:
        """
        Select strike with delta closest to target (0.5-0.6 for ATM/ITM).
        Uses quote() to get Greeks (delta) from Kite.
        """
        candidates = self.get_option_chain(spot_price, side, expiry)
        if not candidates:
            return None

        # Build tokens for quote
        tokens = [f"NFO:{c['tradingsymbol']}" for c in candidates]
        
        try:
            quotes = self.kite.quote(tokens)
        except Exception as e:
            _log.warning("Failed to fetch quotes for delta selection: %s", e)
            # Fallback to ATM
            return self._fallback_atm_contract(candidates, spot_price)

        best = None
        best_diff = float('inf')
        
        for c in candidates:
            key = f"NFO:{c['tradingsymbol']}"
            q = quotes.get(key, {})
            greeks = q.get('greeks', {})
            delta = greeks.get('delta')
            
            if delta is None:
                continue
            
            # For PE, delta is negative - use absolute value
            abs_delta = abs(delta)
            diff = abs(abs_delta - target_delta)
            
            if diff < best_diff:
                best_diff = diff
                best = c
                _log.debug("Delta candidate: %s delta=%.3f diff=%.3f", c['tradingsymbol'], abs_delta, diff)

        if best is None:
            return self._fallback_atm_contract(candidates, spot_price)

        _log.info("Selected by delta: %s (delta=%.3f, target=%.2f)", 
                  best['tradingsymbol'], abs(best.get('greeks', {}).get('delta', 0)), target_delta)
        return best

    def _fallback_atm_contract(self, candidates: List[dict], spot_price: float) -> Optional[dict]:
        """Fallback to nearest ATM strike."""
        if not candidates:
            return None
        strike = round_to_strike_step(spot_price, CONFIG.instrument.strike_step)
        atm_candidates = [c for c in candidates if c["strike"] == strike]
        if atm_candidates:
            return atm_candidates[0]
        # Nearest strike
        return min(candidates, key=lambda c: abs(c["strike"] - spot_price))

    def check_volume_oi_confirmation(self, contract: dict, side: TradeSide,
                                      volume_mult: float = 1.5,
                                      check_oi: bool = True) -> Tuple[bool, str]:
        """
        Check volume and OI confirmation for the option contract.
        Returns (ok, reason).
        """
        try:
            token = f"NFO:{contract['tradingsymbol']}"
            quotes = self.kite.quote([token])
            q = quotes.get(token, {})
            
            # Volume check
            vol = q.get('volume', 0) or 0
            avg_vol = q.get('average_volume', 0) or 0  # May not be available directly
            
            # Try to get 20-period average from historical data
            if avg_vol == 0:
                try:
                    from_date = datetime.combine(date.today(), datetime.min.time())
                    # Get last 20 5-min candles for volume average
                    hist = self.kite.historical_data(contract['instrument_token'], from_date, datetime.now(), "5minute")
                    if hist and len(hist) >= 20:
                        recent_vols = [h.get('volume', 0) for h in hist[-20:] if h.get('volume')]
                        if recent_vols:
                            avg_vol = sum(recent_vols) / len(recent_vols)
                except Exception:
                    pass
            
            if avg_vol > 0 and vol > 0:
                vol_ratio = vol / avg_vol
                if vol_ratio < volume_mult:
                    return False, f"VOL_LOW (vol={vol} avg={avg_vol:.0f} ratio={vol_ratio:.2f}x < {volume_mult}x)"
            
            # OI change check
            if check_oi:
                oi = q.get('oi', 0) or 0
                prev_oi = q.get('oi_day_high', 0) or 0  # Approximation
                # Better: compare with previous close OI if available
                # For now, just check if OI is rising (positive change)
                oi_change = q.get('oi_change', 0) or 0
                if oi_change < 0:
                    return False, f"OI_FALLING (oi_change={oi_change})"
            
            # Direction confirmation
            ltp = q.get('last_price', 0) or 0
            open_price = q.get('ohlc', {}).get('open', 0) or 0
            if ltp > 0 and open_price > 0:
                option_up = ltp > open_price
                # For CE (LONG): want option price rising with index
                # For PE (SHORT): want option price rising (index falling)
                if side == TradeSide.LONG and not option_up:
                    return False, f"CE_WEAK (opt_price down {open_price:.2f}->{ltp:.2f})"
                if side == TradeSide.SHORT and not option_up:
                    return False, f"PE_WEAK (opt_price down {open_price:.2f}->{ltp:.2f})"
            
            return True, "OK"
            
        except Exception as e:
            _log.debug("Volume/OI check failed for %s: %s", contract['tradingsymbol'], e)
            return True, "CHECK_UNAVAILABLE"

    def resolve_contract(self, spot_price: float, side: TradeSide,
                          use_delta: bool = True, target_delta: float = 0.55,
                          check_volume_oi: bool = True, volume_mult: float = 1.5) -> OptionContract:
        """
        Main entry point: resolve contract with delta selection and volume/OI confirmation.
        """
        expiry = self.nearest_weekly_expiry()
        
        if use_delta:
            selected = self.select_best_strike_by_delta(spot_price, side, expiry, target_delta)
            if selected is None:
                raise RuntimeError(f"No suitable contract found for side={side}")
        else:
            # ATM fallback
            self.refresh()
            strike = round_to_strike_step(spot_price, CONFIG.instrument.strike_step)
            option_type = CONFIG.instrument.option_type_ce if side == TradeSide.LONG else CONFIG.instrument.option_type_pe
            candidates = [
                i for i in self._instruments
                if i["expiry"] == expiry and i["strike"] == strike and i["instrument_type"] == option_type
            ]
            if not candidates:
                raise RuntimeError(f"No contract found for strike={strike} type={option_type} expiry={expiry}")
            selected = candidates[0]
        
        # Volume/OI confirmation
        if check_volume_oi:
            ok, reason = self.check_volume_oi_confirmation(selected, side, volume_mult)
            if not ok:
                _log.warning("Volume/OI check failed for %s: %s", selected['tradingsymbol'], reason)
                # Don't block entry, just warn (configurable)
                if getattr(CONFIG.strategy, 'enforce_volume_oi', False):
                    raise RuntimeError(f"Volume/OI check failed: {reason}")
        
        contract = OptionContract(
            tradingsymbol=selected["tradingsymbol"],
            strike=int(selected["strike"]),
            option_type=selected["instrument_type"],
            expiry=str(expiry),
            instrument_token=int(selected["instrument_token"]),
            lot_size=int(selected["lot_size"]),
        )
        _log.info("Resolved contract: %s (strike=%s, lot=%s, delta_target=%.2f, vol_oi_check=%s)", 
                   contract.tradingsymbol, contract.strike, contract.lot_size, target_delta, check_volume_oi)
        return contract

    def get_spot_instrument_token(self) -> int:
        """NIFTY 50 index token lives on NSE, not NFO - fetched separately."""
        idx_instruments = self.kite.instruments(CONFIG.instrument.exchange)
        for inst in idx_instruments:
            if inst["tradingsymbol"] == CONFIG.instrument.underlying_symbol and inst["segment"] == "INDICES":
                return int(inst["instrument_token"])
        raise RuntimeError(f"Could not find instrument token for {CONFIG.instrument.underlying_symbol}")