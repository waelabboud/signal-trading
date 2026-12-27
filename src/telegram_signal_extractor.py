import asyncio
import argparse
import fcntl
import json
import math
import os
import re
import tempfile
from datetime import timezone
from pathlib import Path
from uuid import uuid4

from telethon import TelegramClient, events

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]


def nonnegative_offset(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a numeric price offset") from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError("must be a finite number greater than or equal to zero")
    return parsed

def append_message(message: dict, destination: Path) -> None:
    """Append under a cross-process lock, then atomically replace the JSON file."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_path = destination.with_name(f"{destination.name}.lock")
    with lock_path.open("a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        records = []
        try:
            with destination.open("r", encoding="utf-8") as source:
                existing = json.load(source)
            if isinstance(existing, list):
                records = existing
            elif isinstance(existing, dict):
                # Preserve the previous single-record format when upgrading the file.
                records = [existing]
        except FileNotFoundError:
            pass

        records.append(message)
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=destination.parent,
                prefix=f".{destination.name}.", suffix=".tmp", delete=False,
            ) as temp_file:
                temp_name = temp_file.name
                json.dump(records, temp_file, ensure_ascii=False, indent=2)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_name, destination)
        finally:
            if temp_name and os.path.exists(temp_name):
                os.unlink(temp_name)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


async def main():
    parser = argparse.ArgumentParser(description="Save messages from one Telegram group to a shared JSON file.")
    parser.add_argument(
        "--group", default=os.environ.get("TG_GROUP"),
        help="Telegram group username or numeric chat ID (or set TG_GROUP)",
    )
    parser.add_argument(
        "--session-name",
        help="Unique Telethon session name for this process (defaults to one derived from the group)",
    )
    parser.add_argument(
        "--dow-offset", type=nonnegative_offset, default=0,
        help="subtract this amount from order prices when the watcher processes each captured message",
    )
    args = parser.parse_args()
    if not args.group:
        parser.error("provide --group or set TG_GROUP")

    group_value = str(args.group).strip()
    chat_target = int(group_value) if group_value.lstrip("-").isdigit() else group_value
    safe_group = re.sub(r"[^A-Za-z0-9_-]", "_", group_value).strip("_") or "group"
    session_name = args.session_name or f"input_signal_reader_{safe_group}"
    client = TelegramClient(session_name, API_ID, API_HASH)
    default_path = Path(__file__).with_name("input_signal.json")
    message_path = Path(os.environ.get("SIGNAL_JSON_PATH", str(default_path))).expanduser()

    @client.on(events.NewMessage(chats=chat_target))
    async def handler(event):
        message_time = event.date.astimezone(timezone.utc)
        record = {
            "signal_id": uuid4().hex,
            "chat_id": event.chat_id,
            "message_id": event.id,
            "timestamp": message_time.isoformat(timespec="microseconds").replace("+00:00", "Z"),
            "raw_text": event.raw_text or "",
            "dow_offset": args.dow_offset,
        }
        append_message(record, message_path)
        print(f"[{record['timestamp']}] Telegram message:\n{record['raw_text']}")
        print(f"Saved Telegram message to {message_path}")

    await client.start()
    print(f"Listening for messages in: {chat_target} ...")
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
