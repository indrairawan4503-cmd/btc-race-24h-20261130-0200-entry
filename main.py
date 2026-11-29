"""Variant C — breakout / volatility-adaptive BTC bot (agent-fun/bars-replay/v1).

Strategy, in one paragraph: Donchian-style breakout on the recent N-bar high,
entered only when the close breaks that high on an unusually large 1-minute
burst (the 1-min move itself must clear BURST_BPS) in the direction of the
short-term trend (close above a 30-bar EMA), sized by recent volatility so a
trade is only taken when the expected move justifies the ~26 bps round-trip
cost; exits fast on a take-profit, a hard stop-loss, or a break of the recent
N-bar low (the trailing Donchian exit). Long only, one position, deterministic:
no clock, no network, no randomness.

Tuned on the frozen 24h dev window (flat, whipsaw, +0.17%): the scan behind
these parameters is in the build notes; the numbers below are the scanned
optimum, not a guess.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- strategy parameters (set 1: scanned optimum on the dev window) ---
DONCHIAN_N = 10        # breakout lookback: buy when close > max high of prior N bars
EXIT_N = 30            # trailing exit lookback: sell when close < min low of prior N bars
TP_BPS = 40            # take-profit above the fill price
SL_BPS = 80            # hard stop-loss below the fill price
BURST_BPS = 15         # entry needs a 1-min close-to-close move of at least this
EMA_LEN = 30           # trend filter: close must be above the EMA of this length
ATR_N = 60             # volatility window (bars) for adaptive sizing
SIZE_ATR_TARGET_BPS = 30  # size so a 1x ATR move roughly covers the round-trip cost
MIN_SIZE_FRAC = 0.5    # never size below half the equity on a breakout
MAX_SLIPPAGE_BPS = 300  # 3%: generous vs typical 1-min moves, blocks gap fills

_closes = []   # int closes, oldest first
_highs = []    # int highs
_lows = []     # int lows
_ema = None    # float EMA of closes
_entry_px = None  # int fill price of the open position (price_scale units)
_entry_ref = None  # int close at the bar the entry was decided on (fallback)
_hi_since_entry = None  # int highest close seen while holding


def _atr_bps():
    """Mean absolute 1-min close-to-close move over the last ATR_N bars, in bps."""
    n = min(ATR_N, len(_closes) - 1)
    if n <= 0:
        return 0.0
    total = 0
    for i in range(len(_closes) - n, len(_closes)):
        prev = _closes[i - 1]
        if prev > 0:
            total += abs(_closes[i] - prev) * 10000 // prev
    return total / n


def _size_frac():
    """Volatility-adaptive size: full size in calm tape, trimmed when 1-min
    volatility is high, so a single adverse burst cannot take the full book."""
    atr = _atr_bps()
    if atr <= 0:
        return 1.0
    frac = SIZE_ATR_TARGET_BPS / atr
    if frac > 1.0:
        frac = 1.0
    if frac < MIN_SIZE_FRAC:
        frac = MIN_SIZE_FRAC
    return frac


def on_batch(state, batch):
    global _ema, _entry_px, _entry_ref, _hi_since_entry

    bar = None
    for b in batch.get("bars", []):
        if b.get("symbol") == SYMBOL:
            bar = b
            break
    if bar is None:
        return []

    # Fold in fills of the previous reply: learn the true entry price.
    for f in batch.get("fills", []):
        if f.get("symbol") != SYMBOL or f.get("status") != "filled":
            continue
        if f.get("side") == "buy":
            _entry_px = int(f["price"])
            _hi_since_entry = _entry_px
        elif f.get("side") == "sell":
            _entry_px = None
            _entry_ref = None
            _hi_since_entry = None

    close = int(bar["c"])
    high = int(bar["h"])
    low = int(bar["l"])
    _closes.append(close)
    _highs.append(high)
    _lows.append(low)
    if _ema is None:
        _ema = float(close)
    else:
        _ema += (2.0 / (EMA_LEN + 1.0)) * (close - _ema)
    if _hi_since_entry is not None and close > _hi_since_entry:
        _hi_since_entry = close

    if state.warming_up:
        return []

    holding = state.positions.get(SYMBOL)

    if holding is not None and holding.qty > 0:
        # --- exit logic (decided on this close, fills at the next open) ---
        ref = _entry_px if _entry_px is not None else _entry_ref
        take_profit = ref is not None and close * 10000 >= ref * (10000 + TP_BPS)
        stop_loss = ref is not None and close * 10000 <= ref * (10000 - SL_BPS)
        donchian_low = None
        if len(_lows) > 1:
            donchian_low = min(_lows[max(0, len(_lows) - 1 - EXIT_N):len(_lows) - 1])
        broke_low = donchian_low is not None and close < donchian_low
        if take_profit or stop_loss or broke_low:
            return [{
                "side": "sell",
                "symbol": SYMBOL,
                "qty": holding.qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }]
        return []

    # --- entry logic: flat, so look for a burst breakout ---
    if len(_closes) < DONCHIAN_N + 1:
        return []
    prior_high = max(_highs[-DONCHIAN_N - 1:-1])
    prev_close = _closes[-2]
    burst_bps = (close - prev_close) * 10000 // prev_close if prev_close > 0 else 0
    trend_up = _ema is not None and close > _ema
    if close > prior_high and burst_bps >= BURST_BPS and trend_up:
        frac = _size_frac()
        notional = int(state.cash * frac)
        room = state.weight_room(SYMBOL)
        if notional > room:
            notional = room
        if notional < 1_000_000:  # below the $1 minimum notional
            return []
        _entry_ref = close
        return [{
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": notional,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }]
    return []


makefun_bars.run(on_batch)
