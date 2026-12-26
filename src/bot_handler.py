import html
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
import requests
from dotenv import load_dotenv

from ai_evaluator import evaluate_destination
from analyzer import evaluate_price_deal
from database import (
    BASE_DIR,
    can_make_api_call,
    get_bot_offset,
    get_latest_cached_flight,
    get_monthly_api_limit,
    get_monthly_api_usage,
    is_valid_date,
    set_bot_offset,
)
from fx_rates import get_eur_huf_rate
from ingestion import fetch_flight_price
from notifier import send_telegram_alert
from visualizer import generate_price_chart

load_dotenv()

DEFAULT_WATCHLIST_PATH = BASE_DIR / "watchlist.json"
IATA_RE = re.compile(r"^[A-Z]{3}$")


class WatchlistFileError(Exception):
    """A watchlist.json olvasási, írási vagy JSON formátumhibája."""


def _is_ascii_uint(value: str) -> bool:
    return value.isascii() and value.isdigit()


def _format_flex_summary(fb: int, fa: int, mode: str, has_return: bool = True) -> str:
    safe_mode = html.escape(mode)
    if not has_return:
        return f"indulás -{fb} / +{fa} nap (egyirányú)"
    if mode == "shift":
        return f"eltolás -{fb} / +{fa} nap ({safe_mode})"
    if mode == "extend":
        return f"indulás -{fb}, vissza +{fa} nap ({safe_mode})"
    return f"indulás ±{fb}, vissza ±{fa} nap ({safe_mode})"


def _load_all_watchlist_items(watchlist_path: Path = DEFAULT_WATCHLIST_PATH) -> list[dict]:
    if not watchlist_path.exists():
        return []
    try:
        raw = watchlist_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (json.JSONDecodeError, OSError) as e:
        raise WatchlistFileError(str(e)) from e
    if not isinstance(data, list):
        raise WatchlistFileError("A watchlist.json gyökéreleme nem lista")
    return data


def _save_all_watchlist_items(items: list[dict], watchlist_path: Path = DEFAULT_WATCHLIST_PATH):
    try:
        watchlist_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(watchlist_path.parent),
            prefix=f".{watchlist_path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(items, ensure_ascii=False, indent=2) + "\n")
            os.replace(tmp_name, watchlist_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)
            raise
    except OSError as e:
        raise WatchlistFileError(str(e)) from e


def send_bot_text(text: str, chat_id: str | None = None, token: str | None = None) -> bool:
    bot_token = token or os.getenv("TELEGRAM_TOKEN")
    target_chat = chat_id or os.getenv("TELEGRAM_CHAT_ID")
    if not bot_token or not target_chat:
        print("[BOT HIBA] Hiányzó TELEGRAM_TOKEN vagy TELEGRAM_CHAT_ID!")
        return False

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": target_chat,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = requests.post(url, json=payload, timeout=15)
        return resp.status_code == 200
    except requests.RequestException as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        detail = f"{type(e).__name__} (HTTP {status})" if status is not None else type(e).__name__
        print(f"[BOT HÁLÓZATI HIBA] {detail}")
        return False


def register_bot_commands(token: str | None = None):
    """Beállítja a Telegram alkalmazásban a '/' gombos natív parancsmenüt."""
    bot_token = token or os.getenv("TELEGRAM_TOKEN")
    if not bot_token:
        return
    commands = [
        {"command": "watchlist", "description": "Figyelt utak és legutóbbi árak listázása"},
        {"command": "add", "description": "Új út hozzáadása: /add IATA INDULÁS [VISSZA] CÉLÁR NÉV"},
        {"command": "check", "description": "Azonnali élő árellenőrzés (#sorszám vagy IATA DÁTUM)"},
        {"command": "quota", "description": "Havi SerpApi kreditállás és árfolyam"},
        {"command": "flex", "description": "Rugalmas dátumok: /flex # N1 N2 [both|extend|shift]"},
        {"command": "toggle", "description": "Watchlist tétel ki-/bekapcsolása sorszám alapján"},
        {"command": "remove", "description": "Watchlist tétel törlése sorszám alapján"},
        {"command": "help", "description": "Parancsok és példák megjelenítése"},
    ]
    try:
        requests.post(
            f"https://api.telegram.org/bot{bot_token}/setMyCommands",
            json={"commands": commands},
            timeout=10,
        )
    except requests.RequestException:
        pass


def build_help_message() -> str:
    return (
        "✈️ <b>Flight Deal Radar – Interaktív Bot Parancsok</b>\n\n"
        "📋 <b>Figyelőlista kezelése (0 kredit):</b>\n"
        "• <code>/watchlist</code> – Figyelt utak és utolsó ismert áruk\n"
        "• <code>/add OTP 2027-07-07 2027-07-12 45000 Beach Please</code> – Új oda-vissza út\n"
        "• <code>/add LTN 2027-05-15 - 15000 London egyirányú</code> – Új egyirányú út\n"
        "• <code>/flex 1 1 1 both</code> – Rugalmas dátumok a #1 tételre "
        "(<code>both</code>: ind. ±N1 / vissza ±N2; <code>shift</code>: -N1/+N2 eltolás; <code>extend</code>: -N1/+N2 bővítés)\n"
        "• <code>/toggle 1</code> – #1 tétel szüneteltetése / aktiválása\n"
        "• <code>/remove 1</code> – #1 tétel törlése\n\n"
        "🔎 <b>Élő lekérdezés &amp; FinOps:</b>\n"
        "• <code>/quota</code> – Havi SerpApi kvóta és élő EUR/HUF árfolyam (0 kredit)\n"
        "• <code>/check 1</code> – A #1 watchlist tétel azonnali élő ellenőrzése (1 kredit)\n"
        "• <code>/check BGY 2027-03-15 2027-03-17 Milánó</code> – Tetszőleges járat élő elemzése + grafikon (1 kredit)"
    )


def handle_quota_command(watchlist_path: Path = DEFAULT_WATCHLIST_PATH) -> str:
    used = get_monthly_api_usage()
    limit = get_monthly_api_limit()
    remaining = max(0, limit - used)
    pct = round((used / limit) * 100, 1) if limit > 0 else 0.0
    items = _load_all_watchlist_items(watchlist_path)
    active_count = sum(1 for i in items if i.get("active", False))
    eur_huf, is_live = get_eur_huf_rate()
    fx_note = "élő ECB" if is_live else "fallback"

    return (
        "💳 <b>FinOps Kvóta &amp; Rendszerállapot</b>\n\n"
        f"• Havi SerpApi keret: <b>{used} / {limit} kredit</b> ({pct}%)\n"
        f"• Maradék keret: <b>{remaining} kredit</b>\n"
        f"• Figyelőlista: <b>{active_count} aktív</b> / {len(items)} összes tétel\n"
        f"• Árfolyam: <b>{eur_huf:.1f} Ft/EUR</b> <i>({fx_note})</i>"
    )


def handle_watchlist_command(watchlist_path: Path = DEFAULT_WATCHLIST_PATH) -> str:
    items = _load_all_watchlist_items(watchlist_path)
    if not items:
        return (
            "📭 <b>A figyelőlista jelenleg üres.</b>\n"
            "Adj hozzá új utat pl.:\n"
            "<code>/add BGY 2027-04-10 2027-04-12 25000 Milánó hétvége</code>"
        )

    lines = ["📌 <b>Figyelőlista (watchlist.json):</b>\n"]
    for idx, item in enumerate(items, 1):
        is_active = item.get("active", False)
        status_icon = "🟢" if is_active else "⏸️"
        origin = html.escape(str(item.get("origin", "BUD")).upper())
        dest = html.escape(str(item.get("destination", "?")).upper())
        dep = html.escape(str(item.get("departure_date", "")))
        ret_raw = (item.get("return_date") or "").strip()
        ret = html.escape(ret_raw)
        date_str = f"{dep} ➡️ {ret}" if ret else f"{dep} (Egyirányú)"
        name = html.escape(str(item.get("name") or item.get("city_name") or dest))
        target = int(item.get("target_price_huf", 0))
        fmt_target = f"{target:,}".replace(",", " ")

        cached = get_latest_cached_flight(
            item.get("origin", "BUD").upper(),
            item.get("destination", "").upper(),
            item.get("departure_date", ""),
            ret_raw,
        )
        if cached:
            fmt_last = f"{cached['price']:,}".replace(",", " ")
            age_str = "ma" if cached["days_ago"] == 0 else f"{cached['days_ago']} napja"
            last_info = f"Utolsó ár: <b>{fmt_last} Ft</b> <i>({age_str})</i>"
        else:
            last_info = "<i>Még nincs mérés</i>"

        fb = int(item.get("flex_days_before", item.get("flex_days", 0)) or 0)
        fa = int(item.get("flex_days_after", item.get("flex_days", 0)) or 0)
        mode_str = str(item.get("flex_mode", "both")).strip().lower() or "both"
        flex_tag = f" | 🗓 {_format_flex_summary(fb, fa, mode_str, has_return=bool(ret_raw))}" if (fb or fa) else ""

        lines.append(
            f"<b>#{idx}</b> {status_icon} <b>{name}</b>\n"
            f"   ✈️ {origin} ➡️ {dest} | {date_str}\n"
            f"   🎯 Célár: {fmt_target} Ft | {last_info}{flex_tag}"
        )

    return "\n\n".join(lines)


def handle_add_command(args: list[str], watchlist_path: Path = DEFAULT_WATCHLIST_PATH) -> str:
    """
    Formátumok:
      /add <IATA> <DEP_DATE> <RET_DATE|-> <TARGET_HUF> [NÉV...]
      /add <IATA> <DEP_DATE> <TARGET_HUF> [NÉV...]
    """
    if len(args) < 3:
        return (
            "⚠️ <b>Hiányzó paraméterek!</b>\n"
            "Használat:\n"
            "<code>/add OTP 2027-07-07 2027-07-12 45000 Beach Please</code>\n"
            "vagy egyirányú úthoz:\n"
            "<code>/add LTN 2027-05-15 - 15000 London</code>"
        )

    dest = args[0].strip().upper()
    if not IATA_RE.match(dest):
        return f"⚠️ Érvénytelen reptér IATA kód (3 angol betű szükséges, pl. OTP, BGY): <code>{html.escape(dest)}</code>"

    dep_date = args[1].strip()
    today_str = datetime.now(timezone.utc).date().isoformat()
    if not is_valid_date(dep_date) or dep_date < today_str:
        return f"⚠️ Érvénytelen vagy múltbeli indulási dátum (YYYY-MM-DD szükséges): <code>{html.escape(dep_date)}</code>"

    third = args[2].strip()
    if third == "-" or is_valid_date(third):
        if len(args) < 4:
            return "⚠️ Add meg a célárat is forintban (pl. <code>45000</code>)!"
        ret_date = "" if third == "-" else third
        if ret_date and ret_date < dep_date:
            return "⚠️ A visszaút dátuma nem lehet korábbi az indulásnál!"
        price_token = args[3].strip()
        name_tokens = args[4:]
    elif _is_ascii_uint(third):
        ret_date = ""
        price_token = third
        name_tokens = args[3:]
    else:
        return (
            f"⚠️ Érvénytelen visszaút dátum vagy célár: <code>{html.escape(third)}</code>\n"
            "Használj <code>YYYY-MM-DD</code> dátumot, vagy <code>-</code> jelet egyirányú úthoz."
        )

    if not _is_ascii_uint(price_token) or int(price_token) <= 0:
        return f"⚠️ A célárnak pozitív egész számnak kell lennie (pl. <code>45000</code>): <code>{html.escape(price_token)}</code>"

    target_price = int(price_token)
    origin = (os.getenv("SEARCH_ORIGIN") or "BUD").strip().upper()
    custom_label = " ".join(name_tokens).strip()
    city_name = custom_label.split("(")[0].strip() if custom_label else dest
    display_name = custom_label if custom_label else f"{origin} -> {dest} ({dep_date})"

    items = _load_all_watchlist_items(watchlist_path)
    new_item = {
        "name": display_name,
        "origin": origin,
        "destination": dest,
        "city_name": city_name,
        "departure_date": dep_date,
        "return_date": ret_date,
        "target_price_huf": target_price,
        "check_every_n_days": 1,
        "min_change_huf": 2000,
        "min_change_pct": 5.0,
        "notify_on_price_change": True,
        "active": True,
    }
    items.append(new_item)
    _save_all_watchlist_items(items, watchlist_path)

    fmt_target = f"{target_price:,}".replace(",", " ")
    date_label = f"{dep_date} ➡️ {ret_date}" if ret_date else f"{dep_date} (Egyirányú)"
    return (
        f"✅ <b>Hozzáadva a figyelőlistához (#{len(items)}):</b>\n\n"
        f"• Név: <b>{html.escape(display_name)}</b>\n"
        f"• Útvonal: <b>{html.escape(origin)} ➡️ {html.escape(dest)}</b>\n"
        f"• Dátum: <b>{html.escape(date_label)}</b>\n"
        f"• Célár: <b>{fmt_target} Ft</b>\n\n"
        f"💡 Azonnali ellenőrzéshez küldd: <code>/check {len(items)}</code>"
    )


def handle_toggle_command(args: list[str], watchlist_path: Path = DEFAULT_WATCHLIST_PATH) -> str:
    if not args or not _is_ascii_uint(args[0].lstrip("#")):
        return "⚠️ Add meg a tétel sorszámát! Példa: <code>/toggle 1</code>"
    idx = int(args[0].lstrip("#"))
    items = _load_all_watchlist_items(watchlist_path)
    if idx < 1 or idx > len(items):
        return f"⚠️ Érvénytelen sorszám: <code>#{idx}</code> (összesen {len(items)} tétel van)."

    item = items[idx - 1]
    item["active"] = not bool(item.get("active", False))
    _save_all_watchlist_items(items, watchlist_path)
    state_str = "🟢 AKTÍV" if item["active"] else "⏸️ SZÜNETELTETVE"
    name = html.escape(str(item.get("name") or item.get("destination")))
    return f"🔄 <b>#{idx} {name}</b> új állapota: <b>{state_str}</b>"


def handle_remove_command(args: list[str], watchlist_path: Path = DEFAULT_WATCHLIST_PATH) -> str:
    if not args or not _is_ascii_uint(args[0].lstrip("#")):
        return "⚠️ Add meg a törlendő tétel sorszámát! Példa: <code>/remove 1</code>"
    idx = int(args[0].lstrip("#"))
    items = _load_all_watchlist_items(watchlist_path)
    if idx < 1 or idx > len(items):
        return f"⚠️ Érvénytelen sorszám: <code>#{idx}</code> (összesen {len(items)} tétel van)."

    removed = items.pop(idx - 1)
    _save_all_watchlist_items(items, watchlist_path)
    name = html.escape(str(removed.get("name") or removed.get("destination")))
    return f"🗑️ <b>Törölve a figyelőlistáról:</b> #{idx} {name}"


def handle_flex_command(args: list[str], watchlist_path: Path = DEFAULT_WATCHLIST_PATH) -> str:
    """/flex <SORSZÁM> <N1> <N2> [both|extend|shift]"""
    if (
        len(args) < 3
        or not _is_ascii_uint(args[0].lstrip("#"))
        or not _is_ascii_uint(args[1])
        or not _is_ascii_uint(args[2])
    ):
        return (
            "⚠️ <b>Használat:</b> <code>/flex &lt;sorszám&gt; &lt;N1&gt; &lt;N2&gt; [both|extend|shift]</code>\n"
            "• <code>both</code>: indulás <b>±N1</b> nap, hazaút <b>±N2</b> nap\n"
            "• <code>shift</code>: teljes út eltolása <b>-N1 / +N2</b> nappal (azonos hossz)\n"
            "• <code>extend</code>: korábbi indulás <b>-N1</b>, későbbi hazaút <b>+N2</b> nap\n"
            "Példa: <code>/flex 1 1 1 both</code> (kikapcsolás: <code>/flex 1 0 0</code>)"
        )

    idx = int(args[0].lstrip("#"))
    before = int(args[1])
    after = int(args[2])
    mode = (args[3].strip().lower() if len(args) >= 4 else "both")
    if mode not in ("extend", "shift", "both"):
        return "⚠️ A mód csak <code>extend</code>, <code>shift</code> vagy <code>both</code> lehet."
    if before > 3 or after > 3:
        return "⚠️ Kvótavédelem miatt az eltérés legfeljebb 3 nap lehet irányonként."

    items = _load_all_watchlist_items(watchlist_path)
    if idx < 1 or idx > len(items):
        return f"⚠️ Érvénytelen sorszám: <code>#{idx}</code> (összesen {len(items)} tétel van)."

    item = items[idx - 1]
    item["flex_days_before"] = before
    item["flex_days_after"] = after
    item["flex_mode"] = mode
    item.setdefault("flex_check_every_n_days", 7)
    item.setdefault("flex_min_saving_huf", 5000)
    _save_all_watchlist_items(items, watchlist_path)

    name = html.escape(str(item.get("name") or item.get("destination")))
    if before == 0 and after == 0:
        return f"🗓 <b>#{idx} {name}:</b> rugalmas dátumkeresés kikapcsolva."
    summary = _format_flex_summary(before, after, mode, has_return=bool(item.get("return_date")))
    return (
        f"✅ <b>#{idx} {name}</b> rugalmas dátumablak frissítve:\n"
        f"• Tartomány: <b>{summary}</b>"
    )


def execute_live_check(
    args: list[str],
    chat_id: str | None = None,
    token: str | None = None,
    watchlist_path: Path = DEFAULT_WATCHLIST_PATH,
) -> str | None:
    """
    Élő árellenőrzés:
      /check <SORSZÁM>
      /check <IATA> <DEP_DATE> [RET_DATE|-] [VÁROSNÉV...]
    """
    if not args:
        return (
            "⚠️ <b>Használat:</b>\n"
            "• Meglévő tételhez: <code>/check 1</code>\n"
            "• Tetszőleges úthoz: <code>/check BGY 2027-03-15 2027-03-17 Milánó</code>"
        )

    origin = (os.getenv("SEARCH_ORIGIN") or "BUD").strip().upper()
    watchlist_name = None
    target_price_huf = None

    first = args[0].lstrip("#")
    if _is_ascii_uint(first):
        idx = int(first)
        items = _load_all_watchlist_items(watchlist_path)
        if idx < 1 or idx > len(items):
            return f"⚠️ Érvénytelen sorszám: <code>#{idx}</code> (összesen {len(items)} tétel van)."
        item = items[idx - 1]
        origin = str(item.get("origin", origin)).upper()
        dest = str(item["destination"]).upper()
        dep_date = str(item["departure_date"])
        ret_date = (item.get("return_date") or "").strip()
        city_name = str(item.get("city_name") or dest)
        watchlist_name = item.get("name")
        target_price_huf = int(item.get("target_price_huf", 0)) or None
    else:
        dest = args[0].strip().upper()
        if not IATA_RE.match(dest):
            return f"⚠️ Érvénytelen IATA kód (vagy watchlist sorszám): <code>{html.escape(dest)}</code>"
        if len(args) < 2 or not is_valid_date(args[1].strip()):
            return "⚠️ Add meg az indulási dátumot is (<code>YYYY-MM-DD</code>)! Példa: <code>/check BGY 2027-03-15</code>"
        dep_date = args[1].strip()
        ret_date = ""
        city_tokens = args[2:]
        if len(args) >= 3:
            if args[2].strip() == "-":
                city_tokens = args[3:]
            elif is_valid_date(args[2].strip()):
                ret_date = args[2].strip()
                if ret_date < dep_date:
                    return "⚠️ A visszaút dátuma nem lehet korábbi az indulásnál!"
                city_tokens = args[3:]
        city_name = " ".join(city_tokens).strip() or dest

    today_str = datetime.now(timezone.utc).date().isoformat()
    if not is_valid_date(dep_date) or dep_date < today_str:
        return f"⚠️ Érvénytelen vagy múltbeli indulási dátum (YYYY-MM-DD szükséges): <code>{html.escape(dep_date)}</code>"

    if not can_make_api_call():
        return "🛑 <b>FinOps Kvóta Vészfék:</b> Elérted a havi SerpApi keretet, az élő lekérdezés blokkolva!"

    send_bot_text(
        f"🔎 <b>Élő lekérdezés folyamatban...</b> ({html.escape(origin)} ➡️ {html.escape(city_name)}, {html.escape(dep_date)})",
        chat_id=chat_id,
        token=token,
    )

    flight = fetch_flight_price(
        origin=origin,
        destination=dest,
        departure_date=dep_date,
        return_date=ret_date or None,
    )
    if not flight:
        return f"❌ Nem található járat erre: <b>{html.escape(origin)} ➡️ {html.escape(dest)}</b> ({html.escape(dep_date)})."

    flight["city_name"] = city_name
    if watchlist_name:
        flight["watchlist_name"] = watchlist_name
        flight["watchlist_alert"] = {"event_type": "MANUAL_CHECK", "target_price_huf": target_price_huf}
    if target_price_huf:
        flight["target_price_huf"] = target_price_huf

    analysis = evaluate_price_deal(flight)
    flight["median_price"] = analysis["median_price"]
    ai_review = evaluate_destination(dest, dep_date, city_name=city_name, airline=flight.get("airline", ""))
    try:
        flight["chart_path"] = generate_price_chart(flight)
    except OSError as e:
        print(f"⚠️ [GRAFIKON HIBA] Nem sikerült menteni a grafikont ({type(e).__name__}), szöveges értesítés megy ki.")
        flight["chart_path"] = ""

    send_telegram_alert(flight, analysis, ai_review, is_targeted=True, chat_id=chat_id, token=token)
    return None


def dispatch_command(
    raw_text: str,
    chat_id: str | None = None,
    token: str | None = None,
    watchlist_path: Path = DEFAULT_WATCHLIST_PATH,
) -> str | None:
    """Értelmez egy Telegram szöveges üzenetet, végrehajtja a parancsot, és visszaadja a válaszszöveget."""
    text = (raw_text or "").strip()
    if not text.startswith("/"):
        return "💡 Parancsok listájához küldd: <code>/help</code>"

    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]

    try:
        if cmd in ("/start", "/help"):
            return build_help_message()
        if cmd in ("/quota", "/kvota", "/status"):
            return handle_quota_command(watchlist_path=watchlist_path)
        if cmd in ("/watchlist", "/list", "/wl"):
            return handle_watchlist_command(watchlist_path=watchlist_path)
        if cmd == "/add":
            return handle_add_command(args, watchlist_path=watchlist_path)
        if cmd == "/toggle":
            return handle_toggle_command(args, watchlist_path=watchlist_path)
        if cmd in ("/remove", "/del"):
            return handle_remove_command(args, watchlist_path=watchlist_path)
        if cmd == "/flex":
            return handle_flex_command(args, watchlist_path=watchlist_path)
        if cmd == "/check":
            return execute_live_check(args, chat_id=chat_id, token=token, watchlist_path=watchlist_path)
    except WatchlistFileError as e:
        print(f"[WATCHLIST HIBA] {e}")
        return (
            "❌ <b>Hibás watchlist.json!</b> Javítsd a fájl JSON formátumát; "
            "a meglévő adatok védelme érdekében a művelet megszakadt."
        )

    return f"❓ Ismeretlen parancs: <code>{html.escape(cmd)}</code>\nKüldd a <code>/help</code> parancsot a listához!"


def process_pending_updates(
    poll_timeout: int = 0,
    token: str | None = None,
    allowed_chat_id: str | None = None,
    watchlist_path: Path = DEFAULT_WATCHLIST_PATH,
) -> int:
    """
    Lekéri és feldolgozza a sorban álló Telegram üzeneteket.
    - Csak az engedélyezett TELEGRAM_CHAT_ID üzeneteit hajtja végre.
    - Elmenti az update_id offsetet az SQLite adatbázisba.
    """
    bot_token = token or os.getenv("TELEGRAM_TOKEN")
    expected_chat = str(allowed_chat_id or os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not bot_token or not expected_chat:
        print("[BOT HIBA] Hiányzó TELEGRAM_TOKEN vagy TELEGRAM_CHAT_ID a .env fájlból!")
        return 0

    offset = get_bot_offset()
    params = {"timeout": poll_timeout, "allowed_updates": json.dumps(["message"])}
    if offset > 0:
        params["offset"] = offset

    try:
        resp = requests.get(
            f"https://api.telegram.org/bot{bot_token}/getUpdates",
            params=params,
            timeout=poll_timeout + 10,
        )
        if resp.status_code != 200:
            print(f"[BOT API HIBA] {resp.status_code}: {resp.text}")
            return 0
        updates = resp.json().get("result", [])
    except (requests.RequestException, ValueError) as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        detail = f"{type(e).__name__} (HTTP {status})" if status is not None else type(e).__name__
        print(f"[BOT HÁLÓZATI HIBA] {detail}")
        return 0

    processed = 0
    for upd in updates:
        upd_id = upd.get("update_id")
        if upd_id is not None:
            set_bot_offset(int(upd_id) + 1)

        msg = upd.get("message") or {}
        incoming_chat = str((msg.get("chat") or {}).get("id", "")).strip()
        text = (msg.get("text") or "").strip()
        if not text:
            continue

        if incoming_chat != expected_chat:
            print(f"🛡️ [BOT BIZTONSÁG] Jogosulatlan chat_id elutasítva: {incoming_chat}")
            continue

        print(f"📩 [BOT PARANCS] {text}")
        try:
            reply = dispatch_command(
                text,
                chat_id=expected_chat,
                token=bot_token,
                watchlist_path=watchlist_path,
            )
        except Exception as e:
            print(f"[BOT PARANCS HIBA] {type(e).__name__}: {e}")
            send_bot_text(
                "❌ <b>Váratlan hiba történt a parancs feldolgozásakor.</b>",
                chat_id=expected_chat,
                token=bot_token,
            )
            continue
        if reply:
            send_bot_text(reply, chat_id=expected_chat, token=bot_token)
        processed += 1

    return processed
