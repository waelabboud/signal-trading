"""Monitor open Amana positions and move their stop loss to entry at a profit threshold."""

import argparse
import json
import logging
import math

import anyio
from mcp import Client
from mcp.client.oauth import BrowserAuth


MCP_URL = "https://mcp.amana.app/mcp"
DEFAULT_POLL_SECONDS = 5.0
GOLD_PIP_SIZE = 0.1
OTHER_PIP_SIZE = 1.0
INITIAL_SL_DISTANCE_PIPS = 100

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("amana-break-even-watcher")


def result_data(result):
    data = getattr(result, "structuredContent", None)
    if data is None:
        data = getattr(result, "structured_content", None)
    if data is not None:
        return data

    for block in getattr(result, "content", []) or []:
        text = getattr(block, "text", None)
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                continue
    return {}


def nested_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from nested_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from nested_dicts(child)


def first_value(data, *keys):
    for key in keys:
        value = data.get(key)
        if value is not None and value != "":
            return value
    return None


def as_float(value, field):
    try:
        parsed = float(str(value).replace(",", ""))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} is missing or not numeric") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{field} is not finite")
    return parsed


def positions_from(data):
    """Find position-shaped objects in the several common MCP response wrappers."""
    positions = []
    seen = set()
    for item in nested_dicts(data):
        position_id = first_value(item, "id", "positionId", "position_id", "_id")
        symbol = first_value(item, "symbol", "ticker", "instrument")
        if position_id is None or symbol is None:
            continue
        key = str(position_id)
        if key not in seen:
            positions.append(item)
            seen.add(key)
    return positions


def pip_size(symbol):
    normalized = str(symbol).upper().replace(".", "")
    return GOLD_PIP_SIZE if normalized.startswith(("XAUUSD", "GOLD")) else OTHER_PIP_SIZE


def position_values(position):
    position_id = first_value(position, "id", "positionId", "position_id", "_id")
    symbol = str(first_value(position, "symbol", "ticker", "instrument"))
    is_buy = position.get("isBuy")
    if isinstance(is_buy, bool):
        direction = 1 if is_buy else -1
    else:
        side_value = first_value(position, "side", "direction", "tradeType", "positionType", "type")
        side = str(side_value).strip().lower()
        if side not in ("buy", "long", "sell", "short"):
            raise ValueError(f"position {position_id} has unrecognized side {side_value!r}")
        direction = 1 if side in ("buy", "long") else -1

    entry = as_float(
        first_value(position, "entryPrice", "entry_price", "openPrice", "open_price", "openRate", "priceOpen"),
        "entry price",
    )
    current = as_float(
        first_value(
            position,
            "currentPrice", "current_price", "marketPrice", "markPrice", "lastPrice",
            "currentRate", "marketRate", "priceCurrent",
        ),
        "current price",
    )
    sl_value = first_value(position, "sl", "stopLoss", "stop_loss", "stopLossPrice")
    sl = as_float(sl_value, "stop loss") if sl_value is not None else None
    if sl is not None and sl <= 0:
        sl = None
    tp_value = first_value(position, "tp", "takeProfit", "take_profit", "takeProfitPrice")
    tp = as_float(tp_value, "take profit") if tp_value is not None else None
    if tp is not None and tp <= 0:
        tp = None
    return str(position_id), symbol, direction, entry, current, sl, tp


def should_move_to_entry(direction, entry, current, current_sl, threshold):
    favorable_move = direction * (current - entry)
    if favorable_move < threshold:
        return False
    # Do not move a stop that is already at entry or protecting more profit.
    if current_sl is not None and direction * (current_sl - entry) >= 0:
        return False
    return True


async def monitor(move_after_pips, poll_seconds):
    auth = BrowserAuth("Amana Break Even Watcher")
    log.info("Connecting to Amana MCP at %s", MCP_URL)
    async with Client(MCP_URL, auth=auth) as client:
        available = await client.list_tools()
        tool_names = {tool.name for tool in available.tools}
        required = {"get_positions", "modify_position"}
        missing = required - tool_names
        if missing:
            raise RuntimeError(f"Connected Amana MCP is missing required tools: {', '.join(sorted(missing))}")

        log.info("Monitoring open positions; trigger: %g pips", move_after_pips)
        observed_ids = set()
        while True:
            try:
                data = result_data(await client.call_tool("get_positions", {}))
                positions = positions_from(data)
                current_ids = set()
                for position in positions:
                    try:
                        position_id, symbol, direction, entry, current, current_sl, current_tp = position_values(position)
                        current_ids.add(position_id)
                        threshold = move_after_pips * pip_size(symbol)
                        if position_id not in observed_ids:
                            log.info(
                                "Monitoring open %s %s position %s from entry %g; current price %g, trigger distance %g",
                                symbol,
                                "BUY" if direction > 0 else "SELL",
                                position_id,
                                entry,
                                current,
                                threshold,
                            )
                        updates = {}
                        reasons = []
                        if should_move_to_entry(direction, entry, current, current_sl, threshold):
                            updates["sl"] = entry
                            reasons.append("profit threshold reached")
                        elif current_sl is None:
                            updates["sl"] = entry - direction * INITIAL_SL_DISTANCE_PIPS * pip_size(symbol)
                            reasons.append(f"initial {INITIAL_SL_DISTANCE_PIPS}-pip protective stop")

                        if current_tp is None:
                            updates["tp"] = entry + direction * INITIAL_SL_DISTANCE_PIPS * pip_size(symbol)
                            reasons.append(f"initial {INITIAL_SL_DISTANCE_PIPS}-pip take profit")

                        if not updates:
                            continue

                        result = await client.call_tool(
                            "modify_position", {"id": position_id, **updates}
                        )
                        response = result_data(result)
                        if not isinstance(response, dict) or response.get("success") is not True:
                            raise RuntimeError(f"Amana did not report position update success: {response or result}")
                        log.info(
                            "Updated %s %s position %s with %s (%s); favorable move %g",
                            symbol,
                            "BUY" if direction > 0 else "SELL",
                            position_id,
                            ", ".join(f"{key.upper()} {value:g}" for key, value in updates.items()),
                            ", ".join(reasons),
                            direction * (current - entry),
                        )
                    except (TypeError, ValueError, RuntimeError) as exc:
                        log.error("Could not process position: %s", exc)
                observed_ids = current_ids
            except Exception:
                log.exception("Could not poll positions")
            await anyio.sleep(poll_seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--move-sl-to-entry-after",
        type=float,
        required=True,
        help="favorable price movement in pips before moving SL to entry (Gold uses 0.1 price per pip)",
    )
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=DEFAULT_POLL_SECONDS,
        help=f"seconds between position polls (default: {DEFAULT_POLL_SECONDS:g})",
    )
    args = parser.parse_args()
    if not math.isfinite(args.move_sl_to_entry_after) or args.move_sl_to_entry_after <= 0:
        parser.error("--move-sl-to-entry-after must be a finite number greater than zero")
    if not math.isfinite(args.poll_seconds) or args.poll_seconds <= 0:
        parser.error("--poll-seconds must be a finite number greater than zero")
    anyio.run(monitor, args.move_sl_to_entry_after, args.poll_seconds)


if __name__ == "__main__":
    main()
