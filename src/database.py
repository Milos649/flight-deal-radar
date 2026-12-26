import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "data" / "flights.db"

CITY_DAILY_COSTS_EUR = {
    # Görögország
    "ATH": 65, "SKG": 55, "CFU": 70, "CHQ": 75, "RHO": 75, "JTR": 130, "JMK": 150,
    # Olaszország
    "BGY": 90, "MXP": 95, "BLQ": 80, "CIA": 95, "FCO": 95, "PSA": 75, "NAP": 65, "BRI": 60, "CTA": 60, "VCE": 110, "CAG": 70, "RMI": 70, "PMO": 65,
    # Spanyolország
    "VLC": 70, "MAD": 85, "BCN": 95, "AGP": 75, "PMI": 85, "ALC": 65, "BIO": 80, "SVQ": 70, "LPA": 75, "TFS": 80, "CDT": 60,
    # Románia (Beach, Please! / Városlátogatás)
    "OTP": 55, "CND": 65, "CLJ": 50, "TSR": 45, "TGV": 45,
    # További népszerű európai célpontok (1-3 napos utakhoz)
    "CRL": 85, "BRU": 100, "EIN": 90, "LTN": 115, "STN": 115, "BVA": 105, "LIS": 85, "OPO": 75, "MLA": 75, "LCA": 70, "PFO": 70, "BER": 95
}
DEFAULT_DAILY_COST_EUR = 75

@contextmanager
def get_db():
    """Biztonságos SQLite kapcsolatkezelő: automatikus commit és garantált lezárás."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def is_valid_date(date_str: str) -> bool:
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").strftime("%Y-%m-%d") == date_str
    except (ValueError, TypeError):
        return False


def get_deterministic_daily_cost(airport_code: str) -> int:
    """Visszaadja a város determinisztikus napi költségindexét EUR-ban."""
    return CITY_DAILY_COSTS_EUR.get(airport_code.upper(), DEFAULT_DAILY_COST_EUR)

def init_db():
    with get_db() as conn:
        cursor = conn.cursor()

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            origin TEXT NOT NULL,
            destination TEXT NOT NULL,
            departure_date TEXT NOT NULL,
            return_date TEXT NOT NULL DEFAULT '',
            airline TEXT,
            price_huf INTEGER NOT NULL,
            days_before_departure INTEGER NOT NULL,
            scraped_date TEXT NOT NULL DEFAULT (DATE('now')),
            scraped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(origin, destination, departure_date, return_date, scraped_date)
        )
        """)

        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_route_history
        ON price_history(origin, destination, departure_date, return_date)
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS destination_evaluations (
            destination TEXT NOT NULL,
            travel_month INTEGER NOT NULL,
            airline TEXT NOT NULL DEFAULT '',
            ai_score REAL NOT NULL,
            ai_summary TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (destination, travel_month, airline)
        )
        """)

        # Automatikus migráció régebbi flights.db adatbázisokhoz, ahol az airline oszlop még hiányzott
        cursor.execute("PRAGMA table_info(destination_evaluations)")
        eval_cols = {row[1] for row in cursor.fetchall()}
        if eval_cols and "airline" not in eval_cols:
            cursor.execute("ALTER TABLE destination_evaluations RENAME TO destination_evaluations_legacy")
            cursor.execute("""
            CREATE TABLE destination_evaluations (
                destination TEXT NOT NULL,
                travel_month INTEGER NOT NULL,
                airline TEXT NOT NULL DEFAULT '',
                ai_score REAL NOT NULL,
                ai_summary TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (destination, travel_month, airline)
            )
            """)
            cursor.execute("""
            INSERT OR IGNORE INTO destination_evaluations (destination, travel_month, airline, ai_score, ai_summary, updated_at)
            SELECT destination, travel_month, '', ai_score, ai_summary, updated_at
            FROM destination_evaluations_legacy
            """)
            cursor.execute("DROP TABLE destination_evaluations_legacy")

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS sent_alerts (
            origin TEXT NOT NULL,
            destination TEXT NOT NULL,
            departure_date TEXT NOT NULL,
            return_date TEXT NOT NULL DEFAULT '',
            last_alerted_price INTEGER NOT NULL,
            alerted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (origin, destination, departure_date, return_date)
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS api_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            engine TEXT NOT NULL,
            called_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS bot_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

def get_bot_offset() -> int:
    """Visszaadja az utoljára feldolgozott Telegram update_id + 1 offsetet."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM bot_state WHERE key = 'telegram_offset'")
        row = cursor.fetchone()
        return int(row[0]) if row and str(row[0]).isdigit() else 0

def set_bot_offset(offset: int):
    """Elmenti a következő Telegram getUpdates offsetet az ismételt feldolgozás elkerülésére."""
    with get_db() as conn:
        conn.execute("""
            INSERT INTO bot_state (key, value, updated_at)
            VALUES ('telegram_offset', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
        """, (str(int(offset)),))

def log_api_call(engine: str):
    """Naplózza a sikeres SerpApi hívást a havi kvóta-nyilvántartásba."""
    with get_db() as conn:
        conn.execute("INSERT INTO api_usage (engine) VALUES (?)", (engine,))

def get_monthly_api_usage() -> int:
    """Visszaadja az aktuális naptári hónapban felhasznált SerpApi kreditek számát."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT COUNT(*) FROM api_usage
            WHERE strftime('%Y-%m', called_at) = strftime('%Y-%m', 'now')
        """)
        row = cursor.fetchone()
        return int(row[0]) if row else 0

def get_monthly_api_limit() -> int:
    return int(os.getenv("MONTHLY_API_LIMIT") or "95")

def can_make_api_call(limit: int | None = None) -> bool:
    """Vészfék: megakadályozza a havi ingyenes SerpApi kvóta túllépését."""
    effective_limit = limit if limit is not None else get_monthly_api_limit()
    used = get_monthly_api_usage()
    if used >= effective_limit:
        print(f"🛑 [KVÓTA VÉSZFÉK] Elérted a havi limitet ({used}/{effective_limit} SerpApi hívás). Hívás blokkolva!")
        return False
    return True

def days_since_last_check(origin: str, destination: str, dep_date: str, ret_date: str = "") -> int | None:
    """Visszaadja, hány naptári napja ellenőriztük utoljára ezt az útvonalat a price_history alapján."""
    ret_key = ret_date or ""
    today_utc = datetime.now(timezone.utc).date().isoformat()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT CAST(ROUND(JULIANDAY(?) - JULIANDAY(MAX(scraped_date))) AS INTEGER)
            FROM price_history
            WHERE origin = ? AND destination = ? AND departure_date = ? AND return_date = ?
        """, (today_utc, origin, destination, dep_date, ret_key))
        row = cursor.fetchone()
        return row[0] if row and row[0] is not None else None

def get_latest_cached_flight(origin: str, destination: str, dep_date: str, ret_date: str = "") -> dict | None:
    """Visszaadja az adott útvonal legutóbbi lokálisan mentett árát és légitársaságát (0 API kredit)."""
    ret_key = ret_date or ""
    today_utc = datetime.now(timezone.utc).date().isoformat()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT price_huf, airline,
                   CAST(ROUND(JULIANDAY(?) - JULIANDAY(scraped_date)) AS INTEGER) AS days_ago
            FROM price_history
            WHERE origin = ? AND destination = ? AND departure_date = ? AND return_date = ?
            ORDER BY scraped_date DESC, id DESC
            LIMIT 1
        """, (today_utc, origin, destination, dep_date, ret_key))
        row = cursor.fetchone()
        if not row:
            return None
        return {
            "origin": origin,
            "destination": destination,
            "departure_date": dep_date,
            "return_date": ret_key,
            "price": int(row[0]),
            "airline": row[1] or "Ismeretlen",
            "days_ago": int(row[2]) if row[2] is not None else 0,
        }

def get_last_alerted_price(origin: str, destination: str, dep_date: str, ret_date: str = "") -> int | None:
    """Visszaadja az adott útvonalra utoljára Telegramon kiküldött árat."""
    ret_key = ret_date or ""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT last_alerted_price
            FROM sent_alerts
            WHERE origin = ? AND destination = ? AND departure_date = ? AND return_date = ?
        """, (origin, destination, dep_date, ret_key))
        row = cursor.fetchone()
        return int(row[0]) if row and row[0] is not None else None

def evaluate_watchlist_alert(
    origin: str,
    destination: str,
    dep_date: str,
    ret_date: str,
    current_price: int,
    target_price: int,
    min_change_huf: int = 2000,
    min_change_pct: float = 5.0,
    notify_on_price_change: bool = True,
) -> dict:
    """
    Eldönti, hogy egy watchlist tételnél kell-e riasztani:
    - Első mérésnél (ha notify_on_price_change aktív, vagy ha célár alatt van)
    - Ha az ár átlépi lefelé a célárat
    - Ha az ár lényegesen megváltozott az utolsó értesítéshez képest (>= min_change_huf vagy >= min_change_pct)
    """
    last_price = get_last_alerted_price(origin, destination, dep_date, ret_date)

    if last_price is None:
        if current_price <= target_price:
            return {
                "should_notify": True,
                "event_type": "TARGET_REACHED",
                "previous_price": None,
                "diff_huf": None,
                "diff_pct": None,
                "target_price_huf": target_price,
            }
        if notify_on_price_change:
            return {
                "should_notify": True,
                "event_type": "INITIAL",
                "previous_price": None,
                "diff_huf": None,
                "diff_pct": None,
                "target_price_huf": target_price,
            }
        return {
            "should_notify": False,
            "event_type": "ABOVE_TARGET",
            "previous_price": None,
            "diff_huf": None,
            "diff_pct": None,
            "target_price_huf": target_price,
        }

    diff_huf = current_price - last_price
    diff_pct = round((diff_huf / last_price) * 100, 1) if last_price > 0 else 0.0
    crossed_below_target = (current_price <= target_price) and (last_price > target_price)
    significant_change = (abs(diff_huf) >= min_change_huf) or (abs(diff_pct) >= min_change_pct)

    if crossed_below_target:
        event_type = "TARGET_REACHED"
        should_notify = True
    elif notify_on_price_change and significant_change:
        if current_price <= target_price and diff_huf < 0:
            event_type = "TARGET_DROP"
        elif diff_huf < 0:
            event_type = "PRICE_DROP"
        else:
            event_type = "PRICE_RISE"
        should_notify = True
    elif not notify_on_price_change and current_price <= target_price:
        should_notify = should_send_alert(origin, destination, dep_date, ret_date, current_price)
        event_type = "TARGET_REACHED" if should_notify else "UNCHANGED"
    else:
        event_type = "UNCHANGED"
        should_notify = False

    return {
        "should_notify": should_notify,
        "event_type": event_type,
        "previous_price": last_price,
        "diff_huf": diff_huf,
        "diff_pct": diff_pct,
        "target_price_huf": target_price,
    }

def should_send_alert(origin: str, destination: str, dep_date: str, ret_date: str, current_price: int, cooldown_days: int = 7) -> bool:
    ret_key = ret_date or ""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT last_alerted_price,
                   CAST((JULIANDAY('now') - JULIANDAY(alerted_at)) AS INTEGER) AS days_since
            FROM sent_alerts
            WHERE origin = ? AND destination = ? AND departure_date = ? AND return_date = ?
        """, (origin, destination, dep_date, ret_key))
        row = cursor.fetchone()

    if not row:
        return True

    last_price, days_since = row[0], row[1]

    if current_price <= int(last_price * 0.90):
        return True

    if days_since is not None and days_since >= cooldown_days and current_price <= last_price:
        return True

    return False

def record_alert_sent(origin: str, destination: str, dep_date: str, ret_date: str, price: int):
    ret_key = ret_date or ""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO sent_alerts (origin, destination, departure_date, return_date, last_alerted_price, alerted_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(origin, destination, departure_date, return_date)
            DO UPDATE SET last_alerted_price = excluded.last_alerted_price, alerted_at = CURRENT_TIMESTAMP
        """, (origin, destination, dep_date, ret_key, price))