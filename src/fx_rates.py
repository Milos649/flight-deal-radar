from datetime import datetime
import time
import requests
from database import get_deterministic_daily_cost

FALLBACK_EUR_HUF = 405.0
FX_CACHE_TTL_SECONDS = 6 * 3600
_cached_eur_huf: float | None = None
_cached_eur_huf_at: float | None = None

def get_eur_huf_rate() -> tuple[float, bool]:
    """
    Lekéri az aktuális EUR -> HUF árfolyamot (0 SerpApi kredit, kulcs nélküli API, 6 órás TTL).
    Visszatérési érték: (árfolyam, live_e).
    """
    global _cached_eur_huf, _cached_eur_huf_at
    now_ts = time.monotonic()
    if (
        _cached_eur_huf is not None
        and _cached_eur_huf_at is not None
        and (now_ts - _cached_eur_huf_at) < FX_CACHE_TTL_SECONDS
    ):
        return _cached_eur_huf, True

    try:
        resp = requests.get(
            "https://api.frankfurter.app/latest",
            params={"from": "EUR", "to": "HUF"},
            timeout=5
        )
        if resp.status_code == 200:
            rate = float(resp.json()["rates"]["HUF"])
            _cached_eur_huf = rate
            _cached_eur_huf_at = now_ts
            return rate, True
    except (requests.RequestException, KeyError, ValueError, TypeError):
        pass

    return (_cached_eur_huf if _cached_eur_huf is not None else FALLBACK_EUR_HUF), False

def calculate_total_trip_cost(
    flight_price_huf: int,
    airport_code: str,
    dep_date: str,
    ret_date: str = ""
) -> dict:
    """Kiszámolja az út hosszát, a kinti költést és a teljes becsült utazási büdzsét HUF-ban."""
    daily_eur = get_deterministic_daily_cost(airport_code)
    eur_huf, is_live_fx = get_eur_huf_rate()

    if not ret_date:
        return {
            "nights": None,
            "is_same_day": False,
            "daily_eur": daily_eur,
            "eur_huf_rate": eur_huf,
            "is_live_fx": is_live_fx,
            "stay_cost_eur": None,
            "stay_cost_huf": None,
            "total_cost_huf": flight_price_huf,
        }

    dep_dt = datetime.strptime(dep_date, "%Y-%m-%d")
    ret_dt = datetime.strptime(ret_date, "%Y-%m-%d")
    nights = max(0, (ret_dt - dep_dt).days)
    is_same_day = nights == 0

    # Egynapos útnál nincs szállás, csak étkezés + helyi közlekedés (~napi index 45%-a)
    stay_cost_eur = round(daily_eur * 0.45) if is_same_day else nights * daily_eur
    stay_cost_huf = int(round(stay_cost_eur * eur_huf))

    return {
        "nights": nights,
        "is_same_day": is_same_day,
        "daily_eur": daily_eur,
        "eur_huf_rate": eur_huf,
        "is_live_fx": is_live_fx,
        "stay_cost_eur": stay_cost_eur,
        "stay_cost_huf": stay_cost_huf,
        "total_cost_huf": flight_price_huf + stay_cost_huf,
    }