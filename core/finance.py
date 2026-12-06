"""Market data for the V2 backend: VOO / SCHD quotes, intraday history and derived change.

Ported from main.py (yfinance block in fetch_external_data) and
modules/markets_module.py (TickerCard._render_display change math).
Stdlib + yfinance only.
"""

import logging
import math
import re
from collections.abc import Iterable

import yfinance as yf

logger = logging.getLogger(__name__)

TRACKED: dict[str, str] = {
    "VOO": "VANGUARD S&P 500 ETF",
    "SCHD": "SCHWAB US DIVIDEND ETF",
}
SYMBOL_PATTERN = r"[A-Z0-9.^=-]{1,12}"  # what a symbol may look like (the settings schema and the lookup route share it)
_SYMBOL = re.compile(SYMBOL_PATTERN)
_NAMES: dict[str, str] = {}  # display names fetched once per symbol and kept for the life of the process
HISTORY_INTERVAL = "5m"
PRIMARY_PERIOD = "1d"
FALLBACK_PERIOD = "2d"
MIN_HISTORY_POINTS = 2


class TickerUnavailable(Exception):
    """One symbol could not be fetched. str(exc) is a short reason."""


def _to_positive_finite(value) -> float | None:
    """Coerce to a finite float > 0, or None.

    bool is rejected (float(True) would be 1.0). Numeric strings are accepted
    ("612.3" -> 612.3), as in weather.
    """
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _epoch_seconds(stamp) -> int | None:
    """A history row's timestamp as whole epoch seconds, or None when it is not a usable time."""
    try:
        seconds = stamp.timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds):
        return None
    return int(seconds)


def _fetch_points(ticker, period: str) -> tuple[list[float], list[int]]:
    """Return the usable 5m closes for a period and the epoch second of each, same length and order.

    A close with no usable price or no usable time is dropped together with its time. Any failure yields
    ([], []) and a WARNING.
    """
    try:
        frame = ticker.history(period=period, interval=HISTORY_INTERVAL)
    except Exception as exc:
        logger.warning("history(period=%s) failed: %s", period, type(exc).__name__)
        return [], []
    if frame is None:
        logger.warning("history(period=%s) returned None", period)
        return [], []
    try:
        rows = list(frame["Close"].dropna().items())
    except Exception as exc:
        logger.warning("history(period=%s) has no usable Close column: %s", period, type(exc).__name__)
        return [], []
    closes: list[float] = []
    times: list[int] = []
    for stamp, raw in rows:
        close = _to_positive_finite(raw)
        moment = _epoch_seconds(stamp)
        if close is None or moment is None:
            continue
        closes.append(close)
        times.append(moment)
    if len(closes) < len(rows):
        logger.warning("history(period=%s) dropped %d unusable close(s)", period, len(rows) - len(closes))
    return closes, times


def _fetch_history(ticker) -> tuple[list[float], list[int], str]:
    """Closes, their epoch seconds and the period they cover. Never raises; may return ([], [], "2d")."""
    closes, times = _fetch_points(ticker, PRIMARY_PERIOD)
    if len(closes) >= MIN_HISTORY_POINTS:
        return closes, times, PRIMARY_PERIOD
    logger.warning(
        "history(period=%s) gave %d usable point(s); retrying with %s",
        PRIMARY_PERIOD, len(closes), FALLBACK_PERIOD,
    )
    closes, times = _fetch_points(ticker, FALLBACK_PERIOD)
    return closes, times, FALLBACK_PERIOD


def is_valid_symbol(symbol) -> bool:
    """True for an upper-case symbol the app may fetch (letters, digits and . ^ = -, 1 to 12 characters)."""
    return isinstance(symbol, str) and _SYMBOL.fullmatch(symbol) is not None


def _display_name(ticker, symbol: str) -> str:
    """The tracked name, else the upper-cased short name Yahoo reports (looked up once per symbol), else the symbol."""
    if symbol in TRACKED:
        return TRACKED[symbol]
    if symbol in _NAMES:
        return _NAMES[symbol]
    try:
        info = ticker.info
        raw = info.get("shortName") or info.get("longName")
    except Exception as exc:
        logger.warning("name lookup failed: %s", type(exc).__name__)
        return symbol
    if not isinstance(raw, str) or not raw.strip():
        return symbol
    name = raw.strip().upper()[:60]
    _NAMES[symbol] = name
    return name


def _regular_previous_close(info) -> float | None:
    """fast_info.regular_market_previous_close as a finite float > 0, or None when it is missing, fails or is invalid
    (the caller then falls back to previous_close)."""
    try:
        raw = info.regular_market_previous_close
    except Exception:  # quiet: a good quote logs nothing, and the fallback still gives one
        return None
    return _to_positive_finite(raw)


def fetch_ticker(symbol: str) -> dict:
    """Fetch one symbol. Raises ValueError for a symbol that is not a valid upper-case symbol and
    TickerUnavailable when no valid price could be read; a missing chart is not fatal."""
    if not is_valid_symbol(symbol):
        raise ValueError("invalid symbol")

    try:
        ticker = yf.Ticker(symbol)
        info = ticker.fast_info
        raw_price = info.last_price
    except Exception as exc:
        raise TickerUnavailable(f"fast_info failed: {type(exc).__name__}") from exc

    price = _to_positive_finite(raw_price)
    if price is None:
        raise TickerUnavailable("last_price invalid")
    # The day's change is against the last regular session's close (what Google and Yahoo's own page show).
    # fast_info.previous_close is not that: it is read from the intraday chart and, after the close, comes out at about
    # today's own closing price (VOO on 2026-11-25: 658.83 against the real 660.71), so the change showed ~0.0%.
    # It is read only as a fallback, when the regular close is missing or invalid.
    prev_close = _regular_previous_close(info)
    if prev_close is None:
        try:
            raw_prev_close = info.previous_close
        except Exception as exc:
            raise TickerUnavailable(f"fast_info failed: {type(exc).__name__}") from exc
        prev_close = _to_positive_finite(raw_prev_close)
    if prev_close is None:
        raise TickerUnavailable("previous_close invalid")

    change_raw = price - prev_close
    change = round(change_raw, 4)
    change_pct = round(change_raw / prev_close * 100, 4)  # float overflow gives inf, not an error
    if not (math.isfinite(change) and math.isfinite(change_pct)):
        raise TickerUnavailable("change not finite")

    history, history_times, history_period = _fetch_history(ticker)
    return {
        "symbol": symbol,
        "name": _display_name(ticker, symbol),
        "price": price,
        "prev_close": prev_close,
        "change": change,
        "change_pct": change_pct,
        "history": history,
        "history_times": history_times,
        "history_period": history_period,
        "session_high": max(history) if history else None,
        "session_low": min(history) if history else None,
    }


def get_finance(symbols: Iterable[str] | None = None) -> dict:
    """Fetch every symbol independently (default: TRACKED). Never raises for fetch problems.

    Returns {"tickers": {symbol: payload}, "errors": {symbol: reason}}.
    Raises ValueError, before any fetch, if a symbol is not a valid upper-case symbol.
    """
    wanted = list(TRACKED) if symbols is None else list(symbols)
    for symbol in wanted:
        if not is_valid_symbol(symbol):
            raise ValueError("invalid symbol")

    tickers: dict[str, dict] = {}
    errors: dict[str, str] = {}
    for symbol in wanted:
        try:
            tickers[symbol] = fetch_ticker(symbol)
        except TickerUnavailable as exc:
            logger.warning("%s unavailable: %s", symbol, exc)
            errors[symbol] = str(exc)
        except Exception as exc:
            logger.exception("%s: unexpected error", symbol)
            errors[symbol] = f"unexpected error: {type(exc).__name__}"
    return {"tickers": tickers, "errors": errors}
