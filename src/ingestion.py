import os
import requests
from datetime import datetime, timezone
from dotenv import load_dotenv
from database import get_db, can_make_api_call, log_api_call

load_dotenv()

def _extract_time_only(raw_time: str) -> str:
    """'2027-07-07 06:15' -> '06:15' (ha csak óra:perc, vagy üres, biztonságosan visszaadja)."""
    parts = (raw_time or "").strip().split()
    return parts[-1] if parts else ""

def _format_leg_schedule(segments: list[dict]) -> str:
    if not segments:
        return ""
    dep_t = _extract_time_only(segments[0].get("departure_airport", {}).get("time", ""))
    arr_t = _extract_time_only(segments[-1].get("arrival_airport", {}).get("time", ""))
    if dep_t and arr_t:
        return f"{dep_t}->{arr_t}"
    return dep_t or arr_t

def _fetch_return_leg_schedule(base_params: dict, departure_token: str) -> str:
    """Opcionális (1 extra SerpApi kredit): pontos visszaúti menetrend lekérése departure_token-nel."""
    if not departure_token or not can_make_api_call():
        return ""
    ret_params = dict(base_params)
    ret_params["departure_token"] = departure_token
    ret_params.pop("outbound_times", None)
    try:
        resp = requests.get("https://serpapi.com/search.json", params=ret_params, timeout=15)
        resp.raise_for_status()
        ret_data = resp.json()
        log_api_call("google_flights_return")
        ret_flights = ret_data.get("best_flights", []) + ret_data.get("other_flights", [])
        priced_ret = [f for f in ret_flights if f.get("price")]
        if not priced_ret:
            return ""
        cheapest_ret = min(priced_ret, key=lambda f: f["price"])
        return _format_leg_schedule(cheapest_ret.get("flights", []))
    except (requests.RequestException, ValueError):
        return ""

def fetch_flight_price(origin: str, destination: str, departure_date: str, return_date: str = None, max_stops: int = 1):
    api_key = (os.getenv("SERPAPI_KEY") or "").strip()
    if not api_key:
        print("[HIBA] Hiányzó SERPAPI_KEY! Google Flights API hívás kihagyva.")
        return None
    if not can_make_api_call():
        return None

    url = "https://serpapi.com/search.json"
    params = {
        "engine": "google_flights",
        "departure_id": origin,
        "arrival_id": destination,
        "outbound_date": departure_date,
        "stops": str(max_stops),
        "currency": "HUF",
        "hl": "hu",
        "api_key": api_key
    }

    is_same_day = bool(return_date and return_date == departure_date)

    if return_date:
        params["return_date"] = return_date
        params["type"] = "1"
        if is_same_day:
            params["outbound_times"] = "4,11"
            params["return_times"] = "17,23"
            print(f"☀️🌙 [EGYNAPOS MÓD] Reggeli odaút + esti visszaút szűrő aktív ({departure_date})")
    else:
        params["type"] = "2"

    try:
        response = requests.get(url, params=params, timeout=15)
        response.raise_for_status()
        data = response.json()
        log_api_call("google_flights")
    except (requests.RequestException, ValueError) as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        detail = f"{type(e).__name__} (HTTP {status})" if status is not None else type(e).__name__
        print(f"[INGESTION HIBA] Hálózati vagy API hiba ({origin}->{destination}): {detail}")
        return None

    best_flights = data.get("best_flights", []) + data.get("other_flights", [])
    if not best_flights:
        if is_same_day and "outbound_times" in params:
            print(f"[INFO] Nincs reggel-esti egynapos közvetlen járat ide: {destination} ezen a napon.")
            return None
        if max_stops == 1:
            print(f"[INFO] Nincs közvetlen járat ide: {destination}, keresés max 1 átszállással...")
            return fetch_flight_price(origin, destination, departure_date, return_date, max_stops=2)
        print(f"Nincs találat erre: {origin} -> {destination} ({departure_date})")
        return None

    priced_flights = [f for f in best_flights if f.get("price")]
    if not priced_flights:
        return None
    cheapest = min(priced_flights, key=lambda f: f["price"])
    price = cheapest["price"]

    flights_segments = cheapest.get("flights", [])
    airline = flights_segments[0].get("airline", "Ismeretlen") if flights_segments else "Ismeretlen"
    outbound_sched = _format_leg_schedule(flights_segments)
    if not outbound_sched and flights_segments:
        outbound_sched = flights_segments[0].get("departure_airport", {}).get("time", "")

    stops_count = max(0, len(flights_segments) - 1)
    total_duration_min = cheapest.get("total_duration", 0)
    hours, mins = divmod(total_duration_min, 60)

    return_sched = ""
    if return_date and (os.getenv("FETCH_RETURN_SCHEDULE") or "").strip().lower() in ("1", "true", "yes"):
        return_sched = _fetch_return_leg_schedule(params, cheapest.get("departure_token", ""))

    return_part = f", Visszaút: {return_sched}" if return_sched else (", Vissza: 17:00-23:59 sáv" if is_same_day else "")
    day_trip_tag = " [1 NAPOS: Reggel-Este]" if is_same_day else ""
    stops_label = "Közvetlen" if stops_count == 0 else f"{stops_count} átszállás"
    duration_str = f"{hours}ó {mins}p (Odaút: {outbound_sched}{return_part}, {stops_label}){day_trip_tag}"

    dep_dt = datetime.strptime(departure_date, "%Y-%m-%d")
    days_left = (dep_dt.date() - datetime.now(timezone.utc).date()).days
    price_insights = data.get("price_insights", {})

    save_price(origin, destination, departure_date, return_date, airline, price, days_left)

    return {
        "origin": origin,
        "destination": destination,
        "departure_date": departure_date,
        "return_date": return_date or "",
        "price": price,
        "airline": airline,
        "duration_str": duration_str,
        "stops_count": stops_count,
        "days_left": days_left,
        "price_insights": price_insights
    }

def save_price(origin, destination, dep_date, ret_date, airline, price, days_left):
    ret_key = ret_date or ""
    scraped_date = datetime.now(timezone.utc).date().isoformat()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO price_history
            (origin, destination, departure_date, return_date, airline, price_huf, days_before_departure, scraped_date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(origin, destination, departure_date, return_date, scraped_date)
            DO UPDATE SET
                price_huf = excluded.price_huf,
                airline = excluded.airline,
                scraped_at = CURRENT_TIMESTAMP
        """, (origin, destination, dep_date, ret_key, airline, price, days_left, scraped_date))
    print(f"[UPSERT MENTVE] {origin} -> {destination} ({dep_date} -> {ret_key}): {price} HUF ({airline})")