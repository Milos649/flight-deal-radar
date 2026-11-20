import os
import sqlite3
from contextlib import contextmanager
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
            ai_score REAL NOT NULL,
            ai_summary TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (destination, travel_month)
        )
        """)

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
    """Visszaadja, hány napja ellenőriztük utoljára ezt az útvonalat a price_history alapján."""
    ret_key = ret_date or ""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT CAST((JULIANDAY('now') - JULIANDAY(MAX(scraped_at))) AS INTEGER)
            FROM price_history
            WHERE origin = ? AND destination = ? AND departure_date = ? AND return_date = ?
        """, (origin, destination, dep_date, ret_key))
        row = cursor.fetchone()
        return row[0] if row and row[0] is not None else None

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