import argparse
import sys
import time
from pathlib import Path
from dotenv import load_dotenv

sys.path.append(str(Path(__file__).resolve().parent / "src"))
load_dotenv()

from bot_handler import process_pending_updates, register_bot_commands
from database import init_db


def main():
    parser = argparse.ArgumentParser(
        description="Flight Deal Radar – Kétirányú Interaktív Telegram Bot"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Csak a jelenleg sorban álló üzeneteket dolgozza fel, majd kilép.",
    )
    parser.add_argument(
        "--poll-timeout",
        type=int,
        default=25,
        help="Long-polling várakozási idő másodpercben folyamatos módban (alapértelmezett: 25).",
    )
    args = parser.parse_args()

    init_db()
    register_bot_commands()

    if args.once:
        count = process_pending_updates(poll_timeout=0)
        print(f"✅ [TELEGRAM BOT --once] {count} db beérkezett parancs feldolgozva.")
        return

    print("🤖 === Flight Deal Radar: Interaktív Telegram Bot elindult! ===")
    print("📱 Nyisd meg a Telegramot és küldd el a /help vagy /watchlist parancsot (leállítás: Ctrl+C).")
    try:
        while True:
            try:
                process_pending_updates(poll_timeout=max(1, args.poll_timeout))
            except Exception as e:
                print(f"[TELEGRAM BOT HIBA] {type(e).__name__}: {e}")
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n👋 [TELEGRAM BOT] Leállítva.")


if __name__ == "__main__":
    main()
