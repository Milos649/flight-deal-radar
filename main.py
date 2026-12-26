import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from dotenv import load_dotenv

sys.path.append(str(Path(__file__).resolve().parent / "src"))
load_dotenv()

from database import (
    BASE_DIR,
    init_db,
    is_valid_date,
    should_send_alert,
    record_alert_sent,
    get_monthly_api_usage,
    get_monthly_api_limit,
    days_since_last_check,
    evaluate_watchlist_alert,
)
from explorer import deduplicate_by_airport, discover_cheapest_destinations, deep_check_top_candidates
from flex_optimizer import evaluate_flex_alternatives
from ingestion import fetch_flight_price
from analyzer import evaluate_price_deal
from ai_evaluator import evaluate_destination
from visualizer import generate_price_chart
from notifier import send_telegram_alert

ROTATION_POOL = ["ITALY", "GREECE", "SPAIN"]
WATCHLIST_PATH = BASE_DIR / "watchlist.json"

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
    "region_mode": os.getenv("SEARCH_REGION") or "WATCHLIST_ONLY",
    "period": os.getenv("SEARCH_PERIOD") or os.getenv("SEARCH_MONTH") or "ANY",
    "date_from": (os.getenv("DATE_FROM") or "").strip(),
    "date_to": (os.getenv("DATE_TO") or "").strip(),
    "trip_duration": int(os.getenv("SEARCH_DURATION") or "1"),
    "custom_stay_days": parse_optional_int("CUSTOM_STAY_DAYS"),
    "max_budget_huf": int(os.getenv("MAX_BUDGET_HUF") or "55000"),
    "top_n_to_verify": int(os.getenv("TOP_N_VERIFY") or "2"),
    "target_airport": (os.getenv("TARGET_AIRPORT") or "").strip().upper(),
    "target_city": (os.getenv("TARGET_CITY") or "").strip(),
    "target_dep_date": (os.getenv("TARGET_DEP_DATE") or "").strip(),
    "target_ret_date": (os.getenv("TARGET_RET_DATE") or "").strip(),
}

MIN_AI_SCORE = 7.0

def load_active_watchlist(path: Path = WATCHLIST_PATH) -> list[dict]:
    """Beolvassa az aktív, jövőbeli dátumú tételeket a watchlist.json fájlból."""
    if not path.exists():
        return []
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"⚠️ [WATCHLIST HIBA] Nem sikerült beolvasni a {path.name} fájlt: {e}")
        return []
    if not isinstance(items, list):
        print(f"⚠️ [WATCHLIST HIBA] A {path.name} gyökéreleme nem lista.")
        return []

    today_str = datetime.now(timezone.utc).date().isoformat()
    active_items = []
    for item in items:
        if not item.get("active", False):
            continue
        dep = str(item.get("departure_date", "")).strip()
        if not dep or not is_valid_date(dep) or dep < today_str:
            continue
        active_items.append(item)
    return active_items

def run_watchlist_checks(ranked_results: list):
    """Lefuttatja az esedékes watchlist figyeléseket (pl. fesztiválok, céláras utak)."""
    items = load_active_watchlist()
    if not items:
        return

    print(f"\n📌 [WATCHLIST] {len(items)} db aktív megfigyelt útvonal ellenőrzése...")
    for item in items:
        origin = item.get("origin", SEARCH_CONFIG["origin"]).upper()
        dest = item["destination"].upper()
        dep_date = item["departure_date"]
        ret_date = item.get("return_date", "")
        check_every = int(item.get("check_every_n_days", 1))
        target_price = int(item.get("target_price_huf", SEARCH_CONFIG["max_budget_huf"]))
        min_change_huf = int(item.get("min_change_huf", 2000))
        min_change_pct = float(item.get("min_change_pct", 5.0))
        notify_on_price_change = bool(item.get("notify_on_price_change", True))
        label = item.get("name") or f"{item.get('city_name', dest)} ({dest})"

        days_ago = days_since_last_check(origin, dest, dep_date, ret_date)
        if days_ago is not None and days_ago < check_every:
            print(f"  ⏭️ [{label}] Kihagyva (utolsó ellenőrzés: {days_ago} napja, gyakoriság: {check_every} nap).")
            continue

        print(f"  🔎 [{label}] Árellenőrzés: {origin} -> {dest} ({dep_date} -> {ret_date or 'Egyirányú'}) | Célár: {target_price:,} Ft".replace(",", " "))
        exact_flight = fetch_flight_price(
            origin=origin,
            destination=dest,
            departure_date=dep_date,
            return_date=ret_date or None
        )
        if not exact_flight:
            continue

        exact_flight["city_name"] = item.get("city_name") or dest
        exact_flight["watchlist_name"] = label
        exact_flight["target_price_huf"] = target_price

        wl_decision = evaluate_watchlist_alert(
            origin=origin,
            destination=dest,
            dep_date=dep_date,
            ret_date=ret_date,
            current_price=exact_flight["price"],
            target_price=target_price,
            min_change_huf=min_change_huf,
            min_change_pct=min_change_pct,
            notify_on_price_change=notify_on_price_change,
        )
        exact_flight["watchlist_alert"] = wl_decision

        flex_summary = evaluate_flex_alternatives(item=item, base_flight=exact_flight, origin=origin)
        if flex_summary:
            exact_flight["flex_comparison"] = flex_summary
            best_alt = flex_summary["best_alternative"]
            net_sav = best_alt["net_total_saving_huf"]
            sav_sign = "-" if net_sav > 0 else "+"
            print(
                f"  🗓️ [{label}] Legjobb ±napos opció: {best_alt['departure_date']} -> {best_alt['return_date'] or 'Egyirányú'} "
                f"| Repjegy: {best_alt['price']} Ft | Teljes út: ~{best_alt['total_cost_huf']} Ft "
                f"({sav_sign}{abs(net_sav)} Ft az alaphoz képest)"
            )

        trigger_by_flex_only = (not wl_decision["should_notify"]) and bool(
            flex_summary and flex_summary.get("should_trigger_flex_alert")
        )

        if wl_decision["should_notify"] or trigger_by_flex_only:
            if trigger_by_flex_only:
                best_alt = flex_summary["best_alternative"]
                wl_decision = dict(wl_decision)
                wl_decision["event_type"] = "FLEX_DEAL"
                exact_flight["watchlist_alert"] = wl_decision
                exact_flight["record_base_alert"] = False
                print(
                    f"  💡 [{label}] FLEX RIASZTÁS: {best_alt['departure_date']} -> {best_alt['return_date']} "
                    f"({best_alt['price']} Ft, nettó -{best_alt['net_total_saving_huf']} Ft teljes út megtakarítás!)"
                )
            else:
                evt = wl_decision["event_type"]
                prev = wl_decision["previous_price"]
                diff = wl_decision["diff_huf"]
                pct = wl_decision["diff_pct"]
                if prev is not None and diff is not None:
                    sign = "+" if diff > 0 else ""
                    print(f"  🔔 [{label}] RIASZTÁS ({evt}): {prev} Ft -> {exact_flight['price']} Ft ({sign}{diff} Ft / {sign}{pct}%)")
                else:
                    print(f"  🔔 [{label}] RIASZTÁS ({evt}): {exact_flight['price']} Ft (célár: {target_price} Ft)")

            process_verified_flights(
                [exact_flight],
                ranked_results,
                is_targeted=True,
                respect_spam_filter=False,
                allow_ai_fallback=True,
            )
        else:
            prev = wl_decision["previous_price"]
            diff = wl_decision["diff_huf"]
            if prev is not None and diff is not None:
                sign = "+" if diff > 0 else ""
                print(
                    f"  ⏳ [{label}] Nincs lényeges árváltozás ({exact_flight['price']} Ft vs. utolsó riasztás {prev} Ft, "
                    f"{sign}{diff} Ft). Ártörténet frissítve."
                )
            else:
                print(f"  ⏳ [{label}] Még célár felett ({exact_flight['price']} Ft vs. célár {target_price} Ft). Ártörténet frissítve.")

def resolve_target_regions(region_mode: str) -> list[str]:
    mode = region_mode.strip().upper()
    if mode in ("", "NONE", "OFF", "WATCHLIST_ONLY"):
        print("📌 [WATCHLIST_ONLY] Régiós Explore keresés kikapcsolva – csak a figyelőlista fut.")
        return []
    if mode == "AUTO_ROTATE":
        day_of_year = datetime.now(timezone.utc).date().timetuple().tm_yday
        selected = ROTATION_POOL[day_of_year % len(ROTATION_POOL)]
        print(f"🔄 [AUTO-ROTATE] A mai nap régiója (kvóta-optimalizált): {selected}")
        return [selected]
    return [r.strip().upper() for r in mode.split(",") if r.strip()]

def is_year_month_in_explore_window(year: int, month: int, now: datetime | None = None) -> bool:
    """Ellenőrzi, hogy egy konkrét (év, hónap) pár beleesik-e a Google Travel Explore 0..6 hónapos ablakába."""
    now = now or datetime.now(timezone.utc)
    months_ahead = (year - now.year) * 12 + (month - now.month)
    return 0 <= months_ahead <= 6

def is_month_in_explore_window(month: int, now: datetime | None = None) -> bool:
    """Ellenőrzi, hogy a kért hónap (1..12, vagy 0=bármikor) beleesik-e a Google Travel Explore 6 hónapos ablakába."""
    if month == 0:
        return True
    now = now or datetime.now(timezone.utc)
    year = now.year if month >= now.month else now.year + 1
    return is_year_month_in_explore_window(year, month, now=now)

def resolve_target_months(period_str: str, date_from: str = "", date_to: str = "", now: datetime | None = None) -> list[int]:
    now = now or datetime.now(timezone.utc)
    raw = (period_str or "").strip().upper() or "ANY"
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
            elif t.isascii() and t.isdigit() and 0 <= int(t) <= 12:
                months.append(int(t))
            else:
                months = []
                break

    if not months:
        print(f"⚠️ [FIGYELEM] Érvénytelen SEARCH_PERIOD érték: {period_str}")
        return []

    if date_from and not is_valid_date(date_from):
        print(f"⚠️ [FIGYELEM] Érvénytelen DATE_FROM dátum: {date_from}")
        return []
    if date_to and not is_valid_date(date_to):
        print(f"⚠️ [FIGYELEM] Érvénytelen DATE_TO dátum: {date_to}")
        return []
    if date_from and not date_to:
        start_dt = datetime.strptime(date_from, "%Y-%m-%d")
        if (start_dt.year - now.year) * 12 + (start_dt.month - now.month) > 6:
            print(f"⏭️ [6 HÓNAPOS KORLÁT] A DATE_FROM ({date_from}) kívül esik a Google Explore 6 hónapos ablakán.")
            return []
    if date_to and not date_from and date_to < now.date().isoformat():
        print(f"⚠️ [FIGYELEM] A DATE_TO ({date_to}) múltbeli dátumra mutat.")
        return []

    has_date_range = bool(date_from and date_to)
    if has_date_range:
        if date_from > date_to:
            print(f"⚠️ [FIGYELEM] Érvénytelen DATE_FROM/DATE_TO intervallum: {date_from} - {date_to}")
            return []

        start_dt = datetime.strptime(date_from, "%Y-%m-%d")
        end_dt = datetime.strptime(date_to, "%Y-%m-%d")
        in_window_months: list[int] = []
        cursor = start_dt.replace(day=1)
        while cursor <= end_dt:
            if is_year_month_in_explore_window(cursor.year, cursor.month, now=now):
                if cursor.month not in in_window_months:
                    in_window_months.append(cursor.month)
            else:
                print(
                    f"⏭️ [6 HÓNAPOS KORLÁT] A(z) {cursor.year}-{cursor.month:02d} kívül esik "
                    f"a Google Explore 6 hónapos ablakán (kredit megspórolva)."
                )
            next_month = cursor.month + 1
            cursor = cursor.replace(
                year=cursor.year + (1 if next_month > 12 else 0),
                month=1 if next_month > 12 else next_month,
            )

        if not months or months == [0]:
            return in_window_months

        explicit_unique = [m for m in dict.fromkeys(months) if m != 0]
        return [m for m in explicit_unique if m in in_window_months]

    unique_months = list(dict.fromkeys(months))
    valid_months = []
    for m in unique_months:
        if is_month_in_explore_window(m, now=now):
            valid_months.append(m)
        else:
            print(f"⏭️ [6 HÓNAPOS KORLÁT] A(z) {m}. hónap jelenleg kívül esik a Google Explore 6 hónapos ablakán (kredit megspórolva).")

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

def process_verified_flights(
    verified_flights: list[dict],
    ranked_results: list,
    is_targeted: bool = False,
    respect_spam_filter: bool = True,
    allow_ai_fallback: bool = False,
):
    """Közös értékelő és riasztó logika a régiós, watchlist és célzott kereséshez."""
    for flight_data in verified_flights:
        dest = flight_data["destination"]
        dep_date = flight_data["departure_date"]
        ret_date = flight_data.get("return_date", "")

        analysis = evaluate_price_deal(flight_data)
        flight_data["median_price"] = analysis["median_price"]
        print(f"\n📊 [ELEMZÉS - {flight_data['city_name']}] Javaslat: {analysis['recommendation']} | {analysis['reason']}")

        within_budget = flight_data["price"] <= SEARCH_CONFIG["max_budget_huf"]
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

            env_allow_fallback = (os.getenv("ALLOW_AI_FALLBACK_ALERTS") or "").strip().lower() in ("1", "true", "yes")
            effective_allow_fallback = allow_ai_fallback or env_allow_fallback

            if ai_review.get("is_fallback", False) and not effective_allow_fallback:
                print(
                    f"⚠️ [AI HIBA / RIASZTÁS BLOKKOLVA] {flight_data['city_name']} jó vétel ({flight_data['price']} Ft), "
                    f"de minden AI modell sikertelen volt (állítsd be az ALLOW_AI_FALLBACK_ALERTS=true változót a kiküldéshez)."
                )

            passes_ai = (
                effective_allow_fallback
                if ai_review.get("is_fallback", False)
                else (is_targeted or ai_review["score"] >= MIN_AI_SCORE)
            )

            if passes_ai:
                can_notify = (not respect_spam_filter) or should_send_alert(
                    flight_data["origin"], dest, dep_date, ret_date, flight_data["price"]
                )
                if can_notify:
                    try:
                        chart_path = generate_price_chart(flight_data)
                    except OSError as e:
                        print(f"⚠️ [GRAFIKON HIBA] Nem sikerült menteni a grafikont ({type(e).__name__}), szöveges értesítés megy ki.")
                        chart_path = ""
                    flight_data["chart_path"] = chart_path

                    if send_telegram_alert(flight_data, analysis, ai_review, is_targeted=is_targeted):
                        if flight_data.get("record_base_alert", True):
                            record_alert_sent(flight_data["origin"], dest, dep_date, ret_date, flight_data["price"])
                        flex_comp = flight_data.get("flex_comparison") or {}
                        if flex_comp.get("should_trigger_flex_alert") and flex_comp.get("best_alternative"):
                            best_alt = flex_comp["best_alternative"]
                            record_alert_sent(
                                flight_data["origin"],
                                dest,
                                best_alt["departure_date"],
                                best_alt.get("return_date", ""),
                                best_alt["price"],
                            )
                else:
                    print(f"🔕 [SPAM SZŰRŐ] Erről az árról ({flight_data['price']} Ft) már küldtünk értesítést.")
        elif analysis["is_deal"]:
            print(f"⚠️ [SZŰRVE] Jó ár-érték arány, de a valós idejű ár ({flight_data['price']} Ft) meghaladja a max_budget_huf ({SEARCH_CONFIG['max_budget_huf']} Ft) keretet.")

def print_quota_status():
    used = get_monthly_api_usage()
    limit = get_monthly_api_limit()
    print(f"💳 [FINOPS KVÓTA] Havi SerpApi fogyasztás: {used}/{limit} kredit (maradt: {max(0, limit - used)})")

def run_flexible_pipeline():
    print("=== Flight Deal Radar: Rugalmas Dátum-, Watchlist- és Fesztiválkereső ===")
    init_db()
    print_quota_status()
    ranked_results = []

    # 1. ESET: KÉZI CÉLZOTT VÁROS ÉS DÁTUM MÓD
    if SEARCH_CONFIG["target_airport"] and SEARCH_CONFIG["target_dep_date"]:
        airport = SEARCH_CONFIG["target_airport"]
        city = SEARCH_CONFIG["target_city"] or airport
        dep_date = SEARCH_CONFIG["target_dep_date"]
        ret_date = SEARCH_CONFIG["target_ret_date"]

        if not is_valid_date(dep_date):
            print(f"[HIBA] Érvénytelen TARGET_DEP_DATE formátum (YYYY-MM-DD szükséges): {dep_date}")
            return
        if ret_date and not is_valid_date(ret_date):
            print(f"[HIBA] Érvénytelen TARGET_RET_DATE formátum (YYYY-MM-DD szükséges): {ret_date}")
            return
        today_str = datetime.now(timezone.utc).date().isoformat()
        if dep_date < today_str:
            print(f"[HIBA] Múltbeli TARGET_DEP_DATE dátum: {dep_date}")
            return
        if ret_date and ret_date < dep_date:
            print(f"[HIBA] A TARGET_RET_DATE ({ret_date}) nem lehet korábbi a TARGET_DEP_DATE ({dep_date}) dátumnál!")
            return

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
            process_verified_flights([exact_flight], ranked_results, is_targeted=True, respect_spam_filter=False)
        print_quota_status()
        return

    # 2. ESET: AUTOMATIKUS WATCHLIST (watchlist.json) ELLENŐRZÉS
    run_watchlist_checks(ranked_results)

    # 3. ESET: RÉGIÓS EXPLORE KERESÉS
    target_regions = resolve_target_regions(SEARCH_CONFIG["region_mode"])
    if not target_regions:
        print_quota_status()
        return

    target_months = resolve_target_months(
        SEARCH_CONFIG["period"],
        date_from=SEARCH_CONFIG["date_from"],
        date_to=SEARCH_CONFIG["date_to"]
    )

    if not target_months:
        print("Nincs jelenleg lekérdezhető hónap a megadott időszakban.")
        print_quota_status()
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

        candidates = deduplicate_by_airport(merged_candidates)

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
        process_verified_flights(verified_flights, ranked_results, is_targeted=False, respect_spam_filter=True)

    if ranked_results:
        ranked_results.sort(key=lambda x: x[2]["score"], reverse=True)
        print("\n🏆 === VÉGSŐ AI RANGSOR (Hova érdemes leginkább elmenni?) ===")
        for i, (f, a, ai) in enumerate(ranked_results, 1):
            formatted_p = f"{f['price']:,}".replace(",", " ")
            print(f"  #{i} {f['city_name']} ({f['destination']}) - AI: {ai['score']}/10 | Ár: {formatted_p} Ft ({f['departure_date']} - {f['return_date']})")

    print_quota_status()

if __name__ == "__main__":
    run_flexible_pipeline()