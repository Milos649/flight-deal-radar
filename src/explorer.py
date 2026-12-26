import os
import requests
from datetime import datetime, timedelta
from dotenv import load_dotenv
from database import can_make_api_call, log_api_call
from ingestion import fetch_flight_price

load_dotenv()

REGION_IDS = {
    "GREECE": "/m/035qy",
    "ITALY": "/m/03rjj",
    "SPAIN": "/m/06mkj",
    "ROMANIA": "/m/06c1y",
    "PORTUGAL": "/m/05r4w",
    "FRANCE": "/m/0f8l9c",
    "UK": "/m/07ssc",
    "EUROPE": "/m/02j9z",
}

# Repterek, ahová Budapestről rendszeresen van reggeli ÉS esti járat (egynapos utakhoz)
SAME_DAY_CAPABLE_AIRPORTS = {
    "BGY", "MXP", "FCO", "CIA",  # Olaszország (Milánó, Róma)
    "LTN", "STN", "LGW", "LHR",  # Egyesült Királyság (London)
    "CRL", "BRU", "EIN",         # Belgium, Hollandia
    "BVA", "ORY", "CDG",         # Franciaország (Párizs)
    "BER", "FRA", "MUC",         # Németország
    "BCN", "MAD",                # Spanyolország
    "OTP",                       # Románia (Bukarest)
}


def deduplicate_by_airport(deals: list[dict]) -> list[dict]:
    """Ár szerint növekvő sorrendben megtartja reptérenként a legolcsóbb ajánlatot."""
    unique_deals = []
    seen_airports = set()
    for deal in sorted(deals, key=lambda x: x["explore_price"]):
        code = deal["destination"]
        if code not in seen_airports:
            seen_airports.add(code)
            unique_deals.append(deal)
    return unique_deals


def discover_cheapest_destinations(
    origin: str = "BUD",
    region_key: str = "GREECE",
    month: int = 0,
    trip_duration: int = 2,
    max_price_huf: int = 55000,
    max_stops: int = 1
) -> list[dict]:
    api_key = (os.getenv("SERPAPI_KEY") or "").strip()
    if not api_key:
        print("[HIBA] Hiányzó SERPAPI_KEY! Explore API hívás kihagyva.")
        return []
    if not can_make_api_call():
        return []

    url = "https://serpapi.com/search.json"
    arrival_area_id = REGION_IDS.get(region_key.upper(), region_key)

    params = {
        "engine": "google_travel_explore",
        "departure_id": origin,
        "arrival_area_id": arrival_area_id,
        "month": month,
        "travel_duration": trip_duration,
        "stops": str(max_stops),
        "currency": "HUF",
        "hl": "hu",
        "api_key": api_key
    }

    print(f"\n🌐 [EXPLORE RADAR] Legolcsóbb utak keresése: {origin} -> {region_key} ({month}. hónap)...")
    try:
        response = requests.get(url, params=params, timeout=15)
        if response.status_code != 200:
            print(f"[HIBA] Explore API hiba: {response.text}")
            return []
        data = response.json()
        log_api_call("google_travel_explore")
    except (requests.RequestException, ValueError) as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        detail = f"{type(e).__name__} (HTTP {status})" if status is not None else type(e).__name__
        print(f"[HIBA] Hálózati vagy JSON hiba az Explore API hívásakor: {detail}")
        return []

    destinations = data.get("destinations", [])

    raw_deals = []
    for dest in destinations:
        price = dest.get("flight_price")
        if not price or price > max_price_huf:
            continue

        airport_code = dest.get("destination_airport", {}).get("code")
        city_name = dest.get("name", airport_code)
        start_date = dest.get("start_date")
        end_date = dest.get("end_date")
        airline = dest.get("airline", "Ismeretlen")

        if airport_code and start_date:
            raw_deals.append({
                "origin": origin,
                "destination": airport_code,
                "city_name": city_name,
                "departure_date": start_date,
                "return_date": end_date,
                "explore_price": price,
                "airline": airline
            })

    unique_deals = deduplicate_by_airport(raw_deals)

    formatted_max = f"{max_price_huf:,}".replace(",", " ")
    print(f"✅ [TALÁLATOK] {len(unique_deals)} db egyedi reptér található {formatted_max} Ft alatt!")
    return unique_deals


def deep_check_top_candidates(candidates: list[dict], top_n: int = 3, custom_stay_days: int = None) -> list[dict]:
    """
    Ha custom_stay_days == 0 (egynapos mód), automatikusan kiszűri azokat a kis reptereket,
    ahová nincs napi két járat, így csak a valódi hubokat (pl. BGY, CIA, LTN) vizsgálja.
    """
    pool = candidates
    if custom_stay_days == 0:
        hub_only = [c for c in candidates if c["destination"] in SAME_DAY_CAPABLE_AIRPORTS]
        if not hub_only:
            print("☀️🌙 [EGYNAPOS HUB SZŰRŐ] Nincs egynapos útra alkalmas hub a találatok között.")
            return []
        print(f"☀️🌙 [EGYNAPOS HUB SZŰRŐ] {len(candidates)} reptérből {len(hub_only)} napi több járatos hub maradt: {[c['destination'] for c in hub_only]}")
        pool = hub_only

    verified_flights = []
    for item in pool[:top_n]:
        dep_date = item["departure_date"]
        ret_date = item["return_date"]

        if custom_stay_days is not None and custom_stay_days >= 0:
            dep_dt = datetime.strptime(dep_date, "%Y-%m-%d")
            ret_date = (dep_dt + timedelta(days=custom_stay_days)).strftime("%Y-%m-%d")

        print(f"🔎 [MÉLYELEMZÉS] {item['city_name']} ({item['destination']}): {dep_date} -> {ret_date} (Explore alapár: {item['explore_price']} Ft)")

        exact_flight = fetch_flight_price(
            origin=item["origin"],
            destination=item["destination"],
            departure_date=dep_date,
            return_date=ret_date
        )

        if exact_flight:
            exact_flight["city_name"] = item["city_name"]
            verified_flights.append(exact_flight)

    return verified_flights