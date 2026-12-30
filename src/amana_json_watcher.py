"""Watch a JSON signal file and submit permitted XAUUSD.m orders via Amana MCP.

Requires Python 3.11+ and the MCP Python SDK. The first run may open a browser
for Amana sign-in. No Amana password or API token is stored in this script.
"""

import argparse
import anyio
import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from mcp import Client
from mcp.client.oauth import BrowserAuth


MCP_URL = "https://mcp.amana.app/mcp"
SYMBOL = "XAUUSD.m"
BTC_SYMBOL = "BTCUSD"
US30_SYMBOL = "U30USD.m"
NAS100_SYMBOL = "NASUSD.m"
DEFAULT_UNITS_BY_SYMBOL = {
    SYMBOL: 0.02,
    BTC_SYMBOL: 0.01,
    US30_SYMBOL: 0.01,
    NAS100_SYMBOL: 0.01,
}
SYMBOL_ALIASES = {
    "XAUUSD": SYMBOL,
    "XAUUSD.M": SYMBOL,
    "GOLD": SYMBOL,
    "BTCUSD": BTC_SYMBOL,
    "BITCOIN": BTC_SYMBOL,
    "DOW30": US30_SYMBOL,
    "DJ30": US30_SYMBOL,
    "US30": US30_SYMBOL,
    "U30USD.M": US30_SYMBOL,
    "NAS100": NAS100_SYMBOL,
    "US100": NAS100_SYMBOL,
    "NASDAQ": NAS100_SYMBOL,
    "NASUSD.M": NAS100_SYMBOL,
}
PIP_SIZE_BY_SYMBOL = {
    SYMBOL: 0.1,
    BTC_SYMBOL: 1.0,
    US30_SYMBOL: 1.0,
    NAS100_SYMBOL: 1.0,
}
MAX_UNITS_EXCLUSIVE = 1.1
POLL_SECONDS = 0.5
STABILITY_POLLS = 2
STATE_SUFFIX = ".amana-watcher-state.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("amana-json-watcher")


def first_value(payload: Dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in payload and payload[name] is not None and payload[name] != "":
            return payload[name]
    return None


def number(value: Any, field: str) -> float:
    try:
        parsed = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a numeric price")
    if not (parsed > 0 and parsed < float("inf")):
        raise ValueError(f"{field} must be a finite price greater than zero")
    return parsed


def price_offset(value: Any) -> float:
    try:
        parsed = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        raise ValueError("dow_offset must be a numeric value greater than or equal to zero")
    if not (parsed >= 0 and parsed < float("inf")):
        raise ValueError("dow_offset must be a finite value greater than or equal to zero")
    return parsed


def normalized_symbol(payload: Dict[str, Any]) -> str:
    symbol_value = str(payload.get("symbol", "")).strip().upper()
    symbol = SYMBOL_ALIASES.get(symbol_value)
    if symbol is None:
        raise ValueError("instrument must be XAUUSD/GOLD, BTCUSD/Bitcoin, DOW30/DJ30/US30, or NAS100/NASDAQ/US100")
    return symbol


def normalize_order(payload: Dict[str, Any]) -> Dict[str, Any]:
    symbol = normalized_symbol(payload)
    dow_offset = price_offset(payload.get("dow_offset", 0)) if symbol == US30_SYMBOL else 0

    side = str(payload.get("side", "")).strip().upper()
    if side not in ("BUY", "SELL"):
        raise ValueError("side must be BUY or SELL")

    # `price` / `entry_price` means a pending order at that trigger price.
    # `currentprice` is an optional signal reference for a market order. If no
    # price field is supplied, submit immediately at the market price.
    pending_price = first_value(payload, "price", "entry_price")
    market_price = payload.get("currentprice") if pending_price is None else None
    if pending_price is not None:
        pending_price = number(pending_price, "entry price")
    elif market_price is not None:
        number(market_price, "currentprice")

    sl_value = first_value(payload, "sl", "SL_input", "stop_loss")
    tp_value = first_value(payload, "tp", "TP_input", "tp1", "take_profit")
    sl = number(sl_value, "SL") - dow_offset if sl_value is not None else None
    tp = number(tp_value, "TP") - dow_offset if tp_value is not None else None
    if pending_price is not None:
        pending_price -= dow_offset
    # Validate adjusted values too: a large offset must not produce invalid prices.
    if sl is not None:
        sl = number(sl, "adjusted SL")
    if tp is not None:
        tp = number(tp, "adjusted TP")
    if pending_price is not None:
        pending_price = number(pending_price, "adjusted entry price")

    units = DEFAULT_UNITS_BY_SYMBOL[symbol]

    order = {
        "symbol": symbol,
        "side": side.lower(),
        "type": "unit",
        "exposure_amount": units,
        "exposure_currency": "USD",  # Required by the Amana tool; ignored for unit orders.
    }
    if sl is not None:
        order["sl"] = sl
    if tp is not None:
        order["tp"] = tp
    if pending_price is not None:
        order["price"] = pending_price
    return order


def sl_distance_in_pips(payload: Dict[str, Any]) -> float | None:
    sl_value = first_value(payload, "sl", "SL_input", "stop_loss")
    if sl_value is None:
        return None
    if payload.get("sl_in_pips") is True:
        return number(sl_value, "SL pip distance")
    match = re.fullmatch(r"\s*([\d,]+(?:\.\d{1,5})?)\s*pips?\s*", str(sl_value), re.IGNORECASE)
    return number(match.group(1), "SL pip distance") if match else None


async def fetch_current_price(client: Client, symbol: str) -> float:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        result = await client.call_tool(
            "get_candles",
            {"ticker": symbol, "dt": now, "resolution": 60, "count": 1},
        )
    except Exception as exc:
        raise ValueError(f"could not fetch a recent price for {symbol}: {exc}") from exc
    data = result_data(result)
    candles = data.get("data") if isinstance(data, dict) else None
    if isinstance(candles, list) and candles:
        last = candles[-1]
        if isinstance(last, (list, tuple)) and len(last) >= 5:
            return number(last[4], "fetched current price")
        if isinstance(last, dict):
            close = first_value(last, "close", "c", "priceClose")
            if close is not None:
                return number(close, "fetched current price")
    raise ValueError(f"could not fetch a recent price for {symbol}")


async def apply_pip_sl(client: Client, payload: Dict[str, Any]) -> Dict[str, Any]:
    distance = sl_distance_in_pips(payload)
    if distance is None:
        return payload

    symbol = normalized_symbol(payload)
    side = str(payload.get("side", "")).strip().lower()
    if side not in ("buy", "sell"):
        raise ValueError("side must be BUY or SELL")
    entry_price = first_value(payload, "price", "entry_price")
    if entry_price is not None:
        reference_price = number(entry_price, "entry price")
        reference_source = "entry"
    else:
        reference_price = await fetch_current_price(client, symbol)
        reference_source = "fetched current"
    price_distance = distance * PIP_SIZE_BY_SYMBOL[symbol]
    sl = reference_price - price_distance if side == "buy" else reference_price + price_distance

    resolved = dict(payload)
    resolved["sl"] = sl
    resolved.pop("sl_in_pips", None)
    if entry_price is None:
        resolved["_market_reference_price"] = reference_price
    log.info(
        "Resolved %g-pip %s SL using %s %s price %g: SL %g",
        distance,
        side.upper(),
        reference_source,
        symbol,
        reference_price,
        sl,
    )
    return resolved


PRICE_PATTERN = r"(\d{1,8}(?:[.,]\d{1,5})?)"
SL_PATTERN = re.compile(
    rf"\b(?:SL|STOP\s*LOSS)\s*[:=\-]?\s*{PRICE_PATTERN}\b", re.IGNORECASE
)
TP_PATTERN = re.compile(
    rf"\bTP(?:\s*1\b)?(?!\s*[2-9]\b)\s*[:=\-]?\s*{PRICE_PATTERN}\b", re.IGNORECASE
)
TRADE_SYMBOL_WORDS = r"(?:GOLD|XAUUSD|BTCUSD|BITCOIN|DOW\s*30|DJ\s*30|US\s*30|NASDAQ|NAS\s*100|US\s*100)"
BUY_NOW_PATTERN = re.compile(rf"\bBUY\s+(?:{TRADE_SYMBOL_WORDS}\s+)?NOW\b", re.IGNORECASE)
SELL_NOW_PATTERN = re.compile(rf"\bSELL\s+(?:{TRADE_SYMBOL_WORDS}\s+)?NOW\b", re.IGNORECASE)
GOLD_ORDER_PATTERN = re.compile(r"\b(BUY|SELL)\s+(?:GOLD|XAUUSD(?:\.M)?)\b", re.IGNORECASE)
ENTRY_AFTER_GOLD_PATTERN = re.compile(
    rf"^\s*(?:(?:@\s*)|(?:\bAT\b\s*)|(?:\bPRICE\s*[:=\-]?\s*))?{PRICE_PATTERN}\b",
    re.IGNORECASE,
)
BUY_LIMIT_PATTERN = re.compile(r"\bBUY\s+LIMIT\b", re.IGNORECASE)
SELL_LIMIT_PATTERN = re.compile(r"\bSELL\s+LIMIT\b", re.IGNORECASE)
IMPLICIT_LIMIT_PATTERN = re.compile(
    r"\b(BUY|SELL)\s+(?:DOW\s*30|DJ\s*30|US\s*30|NASDAQ|NAS\s*100|US\s*100)\s+(\d{5})\b",
    re.IGNORECASE,
)
INSTRUMENT_PATTERNS = (
    (re.compile(r"\b(?:XAU\s*/?\s*USD|GOLD)\b", re.IGNORECASE), SYMBOL),
    (re.compile(r"\b(?:BTC\s*/?\s*USD|BITCOIN)\b", re.IGNORECASE), BTC_SYMBOL),
    (re.compile(r"\b(?:DOW\s*30|DJ\s*30|US\s*30)\b", re.IGNORECASE), US30_SYMBOL),
    (re.compile(r"\b(?:NASDAQ|NAS\s*100|US\s*100)\b", re.IGNORECASE), NAS100_SYMBOL),
)
LOT_SIZE_PATTERN = re.compile(
    rf"\b(?:LOT(?:\s*SIZE)?|VOLUME|UNITS?)\s*[:=\-]?\s*{PRICE_PATTERN}\b",
    re.IGNORECASE,
)


def invalid_trade(reason: str, record: Dict[str, Any]) -> None:
    raw_text = record.get("raw_text")
    log.error(
        "invalid trade — %s (signal %s)\nRaw message: %s",
        reason,
        record.get("signal_id", "unknown"),
        raw_text if isinstance(raw_text, str) and raw_text else "<not provided>",
    )


def parse_raw_message(record: Dict[str, Any]) -> Dict[str, Any] | None:
    """Convert supported Telegram wording into the existing order payload."""
    text = record.get("raw_text")
    if not isinstance(text, str) or not text.strip():
        return None

    matched_symbols = {mapped for pattern, mapped in INSTRUMENT_PATTERNS if pattern.search(text)}
    has_trade_direction = bool(re.search(r"\b(?:BUY|SELL)\b", text, re.IGNORECASE))
    if len(matched_symbols) > 1:
        invalid_trade("message mentions more than one supported instrument", record)
        return None
    if not matched_symbols:
        if has_trade_direction:
            invalid_trade("instrument is not one of the supported markets", record)
        return None
    symbol = next(iter(matched_symbols))

    if BUY_NOW_PATTERN.search(text):
        side, entry_price = "BUY", None
    elif SELL_NOW_PATTERN.search(text):
        side, entry_price = "SELL", None
    elif GOLD_ORDER_PATTERN.search(text):
        gold_match = GOLD_ORDER_PATTERN.search(text)
        side = gold_match.group(1).upper()
        suffix = text[gold_match.end():]
        limit_match = re.match(r"\s+LIMIT\b", suffix, re.IGNORECASE)
        if limit_match:
            entry_match = ENTRY_AFTER_GOLD_PATTERN.match(suffix[limit_match.end():])
            if not entry_match:
                invalid_trade("limit order is missing its entry price", record)
                return None
            entry_price = entry_match.group(1)
        else:
            entry_match = ENTRY_AFTER_GOLD_PATTERN.match(suffix)
            entry_price = entry_match.group(1) if entry_match else None
    else:
        implicit_limit = IMPLICIT_LIMIT_PATTERN.search(text)
        order_match = BUY_LIMIT_PATTERN.search(text)
        side = "BUY" if order_match else None
        if order_match is None:
            order_match = SELL_LIMIT_PATTERN.search(text)
            if order_match:
                side = "SELL"
        if implicit_limit:
            side = implicit_limit.group(1).upper()
            entry_price = implicit_limit.group(2)
        elif order_match is None:
            if has_trade_direction:
                invalid_trade("trade type must be buy now, sell now, buy limit, or sell limit", record)
            return None

        if not implicit_limit:
            # The limit price must follow the BUY LIMIT / SELL LIMIT instruction.
            entry_match = re.search(
                rf"(?:@|\bAT\b|\bPRICE\s*[:=\-]?)\s*{PRICE_PATTERN}|\s+{PRICE_PATTERN}",
                text[order_match.end():],
                re.IGNORECASE,
            )
            if not entry_match:
                invalid_trade("limit order is missing its entry price", record)
                return None
            entry_price = next((group for group in entry_match.groups() if group), None)
            if entry_price is None:
                invalid_trade("limit order is missing its entry price", record)
                return None

    sl_match = SL_PATTERN.search(text)
    tp_match = TP_PATTERN.search(text)

    lot_match = LOT_SIZE_PATTERN.search(text)

    payload = {
        "signal_id": record.get("signal_id") or record.get("id"),
        "source": record.get("chat_id"),
        "symbol": symbol,
        "side": side,
    }
    if sl_match:
        payload["sl"] = sl_match.group(1)
    if tp_match:
        payload["tp"] = tp_match.group(1)
    if sl_match and re.match(r"\s*pips?\b", text[sl_match.end():], re.IGNORECASE):
        payload["sl_in_pips"] = True
    if lot_match:
        payload["lot_size"] = lot_match.group(1)
    if entry_price is not None:
        payload["price"] = entry_price
    return payload


def signal_key(payload: Dict[str, Any]) -> str:
    explicit_id = payload.get("signal_id") or payload.get("id")
    if explicit_id is not None:
        source = str(explicit_id).encode("utf-8")
    else:
        source = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(source).hexdigest()


def read_state(path: Path) -> set:
    try:
        with path.open("r", encoding="utf-8") as state_file:
            data = json.load(state_file)
        ids = data.get("attempted_signal_ids", [])
        return set(str(item) for item in ids if isinstance(item, str))
    except FileNotFoundError:
        return set()
    except (OSError, json.JSONDecodeError, AttributeError):
        log.warning("Could not read watcher state; starting with an empty deduplication set")
        return set()


def write_state(path: Path, attempted: set) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep a bounded history while retaining recent duplicate protection.
    ordered = list(attempted)[-500:]
    temp_path = path.with_name(path.name + ".tmp")
    with temp_path.open("w", encoding="utf-8") as state_file:
        json.dump({"attempted_signal_ids": ordered}, state_file)
        state_file.flush()
        os.fsync(state_file.fileno())
    os.replace(temp_path, path)


def result_data(result: Any) -> Dict[str, Any]:
    data = getattr(result, "structuredContent", None)
    if data is None:
        data = getattr(result, "structured_content", None)
    if isinstance(data, dict):
        return data

    for block in getattr(result, "content", []) or []:
        text = getattr(block, "text", None)
        if text:
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    return {}


async def submit(
    client: Client, payload: Dict[str, Any], attempted: set, state_path: Path,
) -> None:
    key = signal_key(payload)
    if key in attempted:
        log.info("Ignoring already attempted signal %s", key[:12])
        return

    payload = await apply_pip_sl(client, payload)
    order = normalize_order(payload)
    # Persist before the call: if the connection drops after submission, a restart
    # must not blindly duplicate a possibly accepted live order.
    attempted.add(key)
    write_state(state_path, attempted)

    log.info(
        "\n---------------\n"
        "Trade type: %s\n"
        "SL: %s\n"
        "TP: %s\n"
        "Current price: %s\n"
        "Source: %s\n"
        "---------------",
        (
            f"{order['side'].upper()} LIMIT"
            if "price" in order
            else f"{order['side'].upper()} NOW"
        ),
        order.get("sl", "NOT SET"),
        order.get("tp", "NOT SET"),
        order.get("price", payload.get("_market_reference_price", "MARKET PRICE")),
        payload.get("source", payload.get("chat_id", "unknown")),
    )
    log.info("Amana request JSON:\n%s", json.dumps(order, indent=2, ensure_ascii=False))
    result = await client.call_tool("place_order", order)
    data = result_data(result)
    if data.get("success") is not True:
        raise RuntimeError(f"Amana did not report order success: {data or result}")
    log.info("Amana order accepted; order ID: %s", data.get("orderId", "not returned"))


async def watch(path: Path, process_existing: bool) -> None:
    state_path = path.with_name(path.name + STATE_SUFFIX)
    attempted = read_state(state_path)
    auth = BrowserAuth("Amana XAUUSD Signal Watcher")

    log.info("Connecting to Amana MCP at %s", MCP_URL)
    async with Client(MCP_URL, auth=auth) as client:
        available = await client.list_tools()
        tool_names = {tool.name for tool in available.tools}
        if "place_order" not in tool_names:
            raise RuntimeError("Connected Amana MCP does not expose place_order")
        log.info("Amana sign-in and place_order access are ready")
        log.info("Watching %s", path)
        last_seen = None
        if path.exists() and not process_existing:
            try:
                last_seen = hashlib.sha256(path.read_bytes()).hexdigest()
                log.info("Existing file recorded; waiting for a change")
            except OSError:
                pass

        candidate = None
        stable_count = 0
        while True:
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                candidate = None
                stable_count = 0
                await anyio.sleep(POLL_SECONDS)
                continue
            except OSError as exc:
                log.warning("Cannot read %s: %s", path, exc)
                await anyio.sleep(POLL_SECONDS)
                continue

            digest = hashlib.sha256(raw).hexdigest()
            if digest == last_seen:
                candidate = None
                stable_count = 0
                await anyio.sleep(POLL_SECONDS)
                continue

            if digest == candidate:
                stable_count += 1
            else:
                candidate = digest
                stable_count = 1

            if stable_count >= STABILITY_POLLS:
                try:
                    data = json.loads(raw.decode("utf-8"))
                    records = data if isinstance(data, list) else [data]
                    if not all(isinstance(record, dict) for record in records):
                        raise ValueError("JSON must contain an object or an array of objects")
                    for record in records:
                        try:
                            if "raw_text" in record:
                                payload = parse_raw_message(record)
                                if payload is None:
                                    continue
                                if "dow_offset" in record:
                                    payload["dow_offset"] = record["dow_offset"]
                            else:
                                # Keep compatibility with existing structured signal objects.
                                payload = record
                            await submit(client, payload, attempted, state_path)
                        except (ValueError, RuntimeError) as exc:
                            invalid_trade(str(exc), record)
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                    log.error("invalid trade — %s\nRaw message: <not available>", exc)
                except Exception:
                    # A connection error may occur after Amana accepted the order.
                    # The signal was durably marked attempted before calling MCP.
                    log.exception("MCP request failed; signal remains marked attempted to prevent duplicates")
                last_seen = digest
                candidate = None
                stable_count = 0

            await anyio.sleep(POLL_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    default_signal_path = Path(__file__).with_name("input_signal.json")
    parser.add_argument(
        "json_file", nargs="?", type=Path, default=default_signal_path,
        help=f"Signal JSON file to watch (default: {default_signal_path})",
    )
    parser.add_argument(
        "--process-existing", action="store_true",
        help="submit the current file once at startup (default: wait for a later change)",
    )
    args = parser.parse_args()
    anyio.run(watch, args.json_file.expanduser().resolve(), args.process_existing)


if __name__ == "__main__":
    main()
