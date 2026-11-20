import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import load_dotenv

sys.path.append(str(Path(__file__).resolve().parent / "src"))
load_dotenv()

from database import init_db, should_send_alert, record_alert_sent
from explorer import discover_cheapest_destinations, deep_check_top_candidates
from ingestion import fetch_flight_price
from analyzer import evaluate_price_deal
from ai_evaluator import evaluate_destination
from visualizer import generate_price_chart
from notifier import send_telegram_alert

ROTATION_POOL = ["ITALY", "GREECE", "SPAIN"]

PERIOD_ALIASES = {
    "ANY": [0], "0": [0], "BARMIKOR": [0], "BÁRMIKOR": [0],
    "TAVASZ": [3, 4, 5], "SPRING": [3, 4, 5],
    "NYAR": [6, 7, 8], "NYÁR": [6, 7, 8], "SUMMER": [6, 7, 8],
    "OSZ": [9, 10, 11], "ŐSZ": [9, 10, 11], "AUTUMN": [9, 10, 11], "FALL": [9, 10, 11],
    "TEL": [12, 1, 2], "TÉL": [12, 1, 2], "WINTER": [12, 1, 2],
    "JANUAR": [1], "JANUÁR": [1], "JANUARY": [1],
    "FEBRUAR": [2], "FEBRUÁR": [2], "FEBRUARY": [2],
    "MARCIUS": [3], "MÁRCIUS": [3], "MARCH": [3],
    "APRILIS": [4], "ÁPRILIS": [4], "APRIL": [4],
    "MAJUS": [5], "MÁJUS": [5], "MAY": [5],
    "JUNIUS": [6], "JÚNIUS": [6], "JUNE": [6],
    "JULIUS": [7], "JÚLIUS": [7], "JULY": [7],
    "AUGUSZTUS": [8], "AUGUST": [8],
    "SZEPTEMBER": [9], "SEPTEMBER": [9],
    "OKTOBER": [10], "OKTÓBER": [10], "OCTOBER": [10],
    "NOVEMBER": [11],
    "DECEMBER": [12],
}

def parse_optional_int(env_key: str) -> int | None:
    val = (os.getenv(env_key) or "").strip()
    if val == "" or val.upper() == "AUTO":
        return None
    return int(val)

SEARCH_CONFIG = {
    "origin": os.getenv("SEARCH_ORIGIN") or "BUD",
    "region_mode": os.getenv("SEARCH_REGION") or "AUTO_ROTATE",
    # Elfogad: ANY / 0, hónapszám (6 vagy 6,7), hónapnév (JUNIUS), vagy évszak (SUMMER / NYAR)
    "period": os.getenv("SEARCH_PERIOD") or os.getenv("SEARCH_MONTH") or "ANY",
    "date_from": (os.getenv("DATE_FROM") or "").strip(),  # Opcionális pontos ablak: YYYY-MM-DD
    "date_to": (os.getenv("DATE_TO") or "").strip(),      # Opcionális pontos ablak: YYYY-MM-DD
    "trip_duration": int(os.getenv("SEARCH_DURATION") or "1"),
    "custom_stay_days": parse_optional_int("CUSTOM_STAY_DAYS"),
    "max_budget_huf": int(os.getenv("MAX_BUDGET_HUF") or "55000"),
    "top_n_to_verify": int(os.getenv("TOP_N_VERIFY") or "2"),
    # Célzott Fesztivál / Konkrét Város Mód
    "target_airport": (os.getenv("TARGET_AIRPORT") or "").strip().upper(),
    "target_city": (os.getenv("TARGET_CITY") or "").strip(),
    "target_dep_date": (os.getenv("TARGET_DEP_DATE") or "").strip(),
    "target_ret_date": (os.getenv("TARGET_RET_DATE") or "").strip(),
}

MIN_AI_SCORE = 7.0

def resolve_target_regions(region_mode: str) -> list[str]:
    mode = region_mode.strip().upper()
    if mode == "AUTO_ROTATE":
        day_of_year = datetime.now().timetuple().tm_yday
        selected = ROTATION_POOL[day_of_year % len(ROTATION_POOL)]
        print(f"🔄 [AUTO-ROTATE] A mai nap régiója (kvóta-optimalizált): {selected}")
        return [selected]
    return [r.strip().upper() for r in mode.split(",") if r.strip()]

def is_month_in_explore_window(month: int, now: datetime | None = None) -> bool:
    """Ellenőrzi, hogy a kért hónap beleesik-e a Google Travel Explore 6 hónapos ablakába."""
    if month == 0:
        return True
    now = now or datetime.now()
    year = now.year if month >= now.month else now.year + 1
    months_ahead = (year - now.year) * 12 + (month - now.month)
    return 0 <= months_ahead <= 6

def resolve_target_months(period_str: str, date_from: str = "", date_to: str = "", now: datetime | None = None) -> list[int]:
    """
    Hónaplistát képez a SEARCH_PERIOD (pl. SUMMER, 6,7, JUNIUS) és az opcionális
    DATE_FROM / DATE_TO intervallum alapján, kiszűrve a 6 hónapon túli hónapokat.
    """
    raw = (period_str or "ANY").strip().upper()
    months: list[int] = []

    if raw in PERIOD_ALIASES:
        months = list(PERIOD_ALIASES[raw])
    else:
        for token in raw.split(","):
            t = token.strip()
            if not t:
                continue
            if t in PERIOD_ALIASES:
                months.extend(PERIOD_ALIASES[t])
            elif t.isdigit() and 0 <= int(t) <= 12:
                months.append(int(t))

    # Ha nincs explicit hónap/évszak, de van DATE_FROM és DATE_TO, származtassuk a lefedett hónapokat
    if (not months or months == [0]) and date_from and date_to:
        try:
            start_dt = datetime.strptime(date_from, "%Y-%m-%d")
            end_dt = datetime.strptime(date_to, "%Y-%m-%d")
            derived = []
            cursor = start_dt.replace(day=1)
            while cursor <= end_dt:
                if cursor.month not in derived:
                    derived.append(cursor.month)
                next_month = cursor.month + 1
                cursor = cursor.replace(year=cursor.year + (1 if next_month > 12 else 0), month=1 if next_month > 12 else next_month)
            if derived:
                months = derived
        except ValueError:
            print(f"⚠️ [FIGYELEM] Érvénytelen DATE_FROM/DATE_TO formátum (YYYY-MM-DD kell): {date_from} - {date_to}")

    if not months:
        return [0]

    # Sorrendet megtartó deduplikáció + 6 hónapos Explore ablak ellenőrzése
    unique_months = list(dict.fromkeys(months))
    valid_months = []
    for m in unique_months:
        if is_month_in_explore_window(m, now=now):
            valid_months.append(m)
        else:
            print(f"⏭️ [6 HÓNAPOS KORLÁT] A(z) {m}. hónap jelenleg kívül esik a Google Explore 6 hónapos ablakán (kredit megspórolva). Konkrét nyári dátumhoz használd a TARGET_AIRPORT módot!")

    return valid_months

def filter_by_date_window(candidates: list[dict], date_from: str, date_to: str) -> list[dict]:
    if not date_from and not date_to:
        return candidates
    filtered = []
    for c in candidates:
        dep = c.get("departure_date", "")
        if date_from and dep < date_from:
            continue
        if date_to and dep > date_to:
            continue
        filtered.append(c)
    return filtered

def process_verified_flights(verified_flights: list[dict], ranked_results: list, is_targeted: bool = False):
    """Közös értékelő és riasztó logika a régiós és a célzott kereséshez."""
    for flight_data in verified_flights:
        dest = flight_data["destination"]
        dep_date = flight_data["departure_date"]
        ret_date = flight_data.get("return_date", "")

        analysis = evaluate_price_deal(flight_data)
        print(f"\n📊 [ELEMZÉS - {flight_data['city_name']}] Javaslat: {analysis['recommendation']} | {analysis['reason']}")

        within_budget = flight_data["price"] <= SEARCH_CONFIG["max_budget_huf"]

        # Célzott módban akkor is értékeljük és riportoljuk a járatot, ha WAIT vagy drágább a mediánnál
        should_evaluate = is_targeted or (analysis["is_deal"] and within_budget)

        if should_evaluate:
            ai_review = evaluate_destination(
                dest,
                dep_date,
                city_name=flight_data.get("city_name", ""),
                airline=flight_data.get("airline", "")
            )
            print(f"🤖 [AI PONTSZÁM] {flight_data['city_name']}: {ai_review['score']}/10 | 📰 Hírek: {ai_review.get('news_alert')}")

            if not ai_review.get("is_fallback", False):
                ranked_results.append((flight_data, analysis, ai_review))

            passes_ai = not ai_review.get("is_fallback", False) and (is_targeted or ai_review["score"] >= MIN_AI_SCORE)

            if passes_ai:
                if is_targeted or should_send_alert(flight_data["origin"], dest, dep_date, ret_date, flight_data["price"]):
                    chart_path = generate_price_chart(flight_data)
                    flight_data["chart_path"] = chart_path

                    if send_telegram_alert(flight_data, analysis, ai_review, is_targeted=is_targeted):
                        record_alert_sent(flight_data["origin"], dest, dep_date, ret_date, flight_data["price"])
                else:
                    print(f"🔕 [SPAM SZŰRŐ] Erről az árról ({flight_data['price']} Ft) már küldtünk értesítést.")
        elif analysis["is_deal"]:
            print(f"⚠️ [SZŰRVE] Jó ár-érték arány, de a valós idejű ár ({flight_data['price']} Ft) meghaladja a max_budget_huf ({SEARCH_CONFIG['max_budget_huf']} Ft) keretet.")

def run_flexible_pipeline():
    print("=== Flight Deal Radar: Rugalmas Dátum-, Intervallum- és Fesztiválkereső ===")
    init_db()
    ranked_results = []

    # 1. ESET: CÉLZOTT VÁROS ÉS DÁTUM MÓD (pl. Beach, Please! Fesztivál - Bukarest OTP)
    if SEARCH_CONFIG["target_airport"] and SEARCH_CONFIG["target_dep_date"]:
        airport = SEARCH_CONFIG["target_airport"]
        city = SEARCH_CONFIG["target_city"] or airport
        dep_date = SEARCH_CONFIG["target_dep_date"]
        ret_date = SEARCH_CONFIG["target_ret_date"]

        if not ret_date and SEARCH_CONFIG["custom_stay_days"] is not None:
            dep_dt = datetime.strptime(dep_date, "%Y-%m-%d")
            ret_date = (dep_dt + timedelta(days=SEARCH_CONFIG["custom_stay_days"])).strftime("%Y-%m-%d")

        print(f"\n🎯 [CÉLZOTT KERESÉS] {SEARCH_CONFIG['origin']} -> {city} ({airport}) | Dátum: {dep_date} -> {ret_date or 'Egyirányú'}")
        exact_flight = fetch_flight_price(
            origin=SEARCH_CONFIG["origin"],
            destination=airport,
            departure_date=dep_date,
            return_date=ret_date or None
        )
        if exact_flight:
            exact_flight["city_name"] = city
            process_verified_flights([exact_flight], ranked_results, is_targeted=True)
        return

    # 2. ESET: RÉGIÓS EXPLORE KERESÉS (Hónap / Évszak / Dátumintervallum szűréssel)
    target_regions = resolve_target_regions(SEARCH_CONFIG["region_mode"])
    target_months = resolve_target_months(
        SEARCH_CONFIG["period"],
        date_from=SEARCH_CONFIG["date_from"],
        date_to=SEARCH_CONFIG["date_to"]
    )

    if not target_months:
        print("Nincs jelenleg lekérdezhető hónap a megadott időszakban.")
        return

    for region in target_regions:
        merged_candidates = []
        for month in target_months:
            month_candidates = discover_cheapest_destinations(
                origin=SEARCH_CONFIG["origin"],
                region_key=region,
                month=month,
                trip_duration=SEARCH_CONFIG["trip_duration"],
                max_price_huf=SEARCH_CONFIG["max_budget_huf"]
            )
            merged_candidates.extend(month_candidates)

        merged_candidates = filter_by_date_window(
            merged_candidates,
            SEARCH_CONFIG["date_from"],
            SEARCH_CONFIG["date_to"]
        )

        # Globális ár szerinti rendezés és reptér-deduplikáció a több hónapból összefésült jelölteken
        merged_candidates.sort(key=lambda x: x["explore_price"])
        candidates = []
        seen_airports = set()
        for c in merged_candidates:
            if c["destination"] not in seen_airports:
                seen_airports.add(c["destination"])
                candidates.append(c)

        if not candidates:
            print(f"Nincs a büdzsén és dátumablakon belüli találat ebben a régióban: {region}")
            continue

        print(f"\n📋 [ELŐZETES TOPLISTA ({region} | időszak: {SEARCH_CONFIG['period']}) - Legolcsóbb egyedi repterek]:")
        for idx, c in enumerate(candidates, 1):
            formatted_exp = f"{c['explore_price']:,}".replace(",", " ")
            print(f"  {idx}. {c['city_name']} ({c['destination']}): {formatted_exp} Ft | {c['departure_date']} -> {c['return_date']} ({c['airline']})")

        verified_flights = deep_check_top_candidates(
            candidates,
            top_n=SEARCH_CONFIG["top_n_to_verify"],
            custom_stay_days=SEARCH_CONFIG["custom_stay_days"]
        )
        process_verified_flights(verified_flights, ranked_results, is_targeted=False)

    if ranked_results:
        ranked_results.sort(key=lambda x: x[2]["score"], reverse=True)
        print("\n🏆 === VÉGSŐ AI RANGSOR (Hova érdemes leginkább elmenni?) ===")
        for i, (f, a, ai) in enumerate(ranked_results, 1):
            formatted_p = f"{f['price']:,}".replace(",", " ")
            print(f"  #{i} {f['city_name']} ({f['destination']}) - AI: {ai['score']}/10 | Ár: {formatted_p} Ft ({f['departure_date']} - {f['return_date']})")

if __name__ == "__main__":
    run_flexible_pipeline()