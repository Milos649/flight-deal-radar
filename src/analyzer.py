import statistics
from datetime import datetime, timezone
from database import get_db

def get_local_price_history(origin: str, destination: str, departure_date: str, return_date: str = "") -> list[int]:
    ret_key = return_date or ""
    today_utc = datetime.now(timezone.utc).date().isoformat()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT price_huf FROM price_history
            WHERE origin = ? AND destination = ? AND departure_date = ? AND return_date = ?
              AND scraped_date < ?
        """, (origin, destination, departure_date, ret_key, today_utc))
        return [row[0] for row in cursor.fetchall()]

def evaluate_price_deal(flight_data: dict) -> dict:
    current_price = flight_data["price"]
    days_left = flight_data["days_left"]
    insights = flight_data.get("price_insights", {})

    google_history = [point[1] for point in insights.get("price_history", []) if len(point) >= 2]
    local_history = get_local_price_history(
        flight_data["origin"],
        flight_data["destination"],
        flight_data["departure_date"],
        flight_data.get("return_date", "")
    )

    combined_prices = google_history + local_history
    median_price = int(statistics.median(combined_prices)) if combined_prices else current_price

    raw_typical_range = insights.get("typical_price_range") or []
    has_typical_range = len(raw_typical_range) >= 1 and bool(raw_typical_range[0])
    low_typical = raw_typical_range[0] if has_typical_range else None

    # Ha nincs Google ártörténet/sáv és korábbi napokról sincs lokális mérés,
    # még nincs mihez viszonyítani -> ne adjunk téves BUY_NOW jelzést 0% kedvezményre.
    has_historical_baseline = bool(google_history) or has_typical_range or len(local_history) >= 1
    if not has_historical_baseline:
        recommendation = "WAIT" if days_left > 45 else "PASS"
        return {
            "is_deal": False,
            "recommendation": recommendation,
            "median_price": median_price,
            "discount_pct": 0.0,
            "reason": f"Még nincs elég historikus áradat az összehasonlításhoz (jelenlegi ár: {current_price} Ft)."
        }

    discount_pct = round(((median_price - current_price) / median_price) * 100, 1) if median_price > 0 else 0.0

    # Csak akkor használjuk a low_typical küszöböt, ha a Google valóban adott typical_price_range adatot,
    # és az ár nem drágább a kombinált mediánnál.
    is_deep_typical_low = has_typical_range and current_price <= low_typical * 0.90 and discount_pct >= 0.0
    is_typical_low = has_typical_range and current_price <= low_typical and discount_pct >= 0.0

    if discount_pct >= 20.0 or is_deep_typical_low:
        recommendation = "BUY_NOW"
        is_deal = True
        reason = f"Kiváló ár! {discount_pct}%-kal a historikus medián ({median_price} Ft) alatt van."
    elif discount_pct >= 5.0 or is_typical_low:
        recommendation = "BUY_NOW"
        is_deal = True
        reason = f"Jó vétel! Az ár a szokásos minimum sávban mozog (-{discount_pct}% a mediánhoz képest)."
    elif days_left > 45:
        recommendation = "WAIT"
        is_deal = False
        reason = f"Még {days_left} nap van indulásig ({current_price} Ft vs. medián {median_price} Ft). Érdemes várni."
    else:
        recommendation = "PASS"
        is_deal = False
        reason = f"Drága ({current_price} Ft vs. medián {median_price} Ft), és már közel az indulás."

    return {
        "is_deal": is_deal,
        "recommendation": recommendation,
        "median_price": median_price,
        "discount_pct": discount_pct,
        "reason": reason
    }