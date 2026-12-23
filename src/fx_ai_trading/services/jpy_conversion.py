"""Quote-currency -> JPY conversion for account-currency risk figures.

The account is held in JPY, while ATR, price and P&L of a pair come in that
pair's quote currency.  There is deliberately no fallback rate: when the
needed prices are missing the answer is None and the caller must not open a
position on it.
"""

from __future__ import annotations

import math
from collections.abc import Callable

# Latest price of an instrument, or None when that instrument has no price.
PriceLookup = Callable[[str], float | None]


def quote_to_jpy_rate(instrument: str, price_of: PriceLookup) -> float | None:
    """JPY value of one unit of *instrument*'s quote currency, or None."""
    _, _, quote = instrument.partition("_")
    if not quote:
        return None
    if quote == "JPY":
        return 1.0
    direct = _valid(price_of(f"{quote}_JPY"))
    if direct is not None:
        return direct
    # Not every quote currency has a JPY pair in the traded set: go through USD.
    usd_jpy = _valid(price_of("USD_JPY"))
    if usd_jpy is None:
        return None
    quote_usd = _valid(price_of(f"{quote}_USD"))
    if quote_usd is not None:
        return usd_jpy * quote_usd
    usd_quote = _valid(price_of(f"USD_{quote}"))
    if usd_quote is not None:
        return usd_jpy / usd_quote
    return None


def _valid(price: float | None) -> float | None:
    if price is None or not math.isfinite(price) or price <= 0:
        return None
    return float(price)


__all__ = ["PriceLookup", "quote_to_jpy_rate"]
