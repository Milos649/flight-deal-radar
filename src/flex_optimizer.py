from datetime import datetime, timedelta, timezone
from database import (
    days_since_last_check,
    get_latest_cached_flight,
    get_monthly_api_limit,
    get_monthly_api_usage,
    should_send_alert,
)
from fx_rates import calculate_total_trip_cost
from ingestion import fetch_flight_price

DEFAULT_FLEX_CHECK_EVERY_N_DAYS = 7
DEFAULT_FLEX_MIN_SAVING_HUF = 5000
DEFAULT_FLEX_QUOTA_BUFFER = 15
DEFAULT_MAX_FLEX_COMBINATIONS = 8


def generate_flex_date_pairs(
    departure_date: str,
    return_date: str = "",
    flex_mode: str = "both",
    flex_days: int = 0,
    flex_days_before: int | None = None,
    flex_days_after: int | None = None,
    max_combinations: int = DEFAULT_MAX_FLEX_COMBINATIONS,
    today_str: str | None = None,
) -> list[tuple[str, str, str]]:
    """
    Előállítja a vizsgálandó alternatív (alt_dep, alt_ret, leírás) dátumpárokat az alap dátum nélkül.

    Támogatott módok (flex_mode) és a (flex_days_before, flex_days_after) pár jelentése:
    - 'both' (alapértelmezett): indulás ±flex_days_before nap ÉS hazaút ±flex_days_after nap
      (rövidebb, eltolt és hosszabb "nyaralás" opciók egyaránt; egyirányúnál: -before..+after nap).
    - 'extend': nem rövidíti meg az eseményt, csak korábbi érkezést (-flex_days_before..0)
      és/vagy későbbi hazautat (0..+flex_days_after) vizsgál.
    - 'shift': az út hosszát megtartva tolja el az egész utat -flex_days_before..+flex_days_after nappal.
    """
    days_before = flex_days if flex_days_before is None else max(0, int(flex_days_before))
    days_after = flex_days if flex_days_after is None else max(0, int(flex_days_after))
    if days_before <= 0 and days_after <= 0:
        return []

    mode = (flex_mode or "both").strip().lower()
    today_cutoff = today_str or datetime.now(timezone.utc).date().isoformat()
    dep_dt = datetime.strptime(departure_date, "%Y-%m-%d")
    ret_dt = datetime.strptime(return_date, "%Y-%m-%d") if return_date else None
    min_nights = 1 if (ret_dt is not None and ret_dt > dep_dt) else 0

    raw_offsets: list[tuple[int, int]] = []

    if ret_dt is None:
        # Egyirányú út: indulási nap csúsztatása -days_before .. +days_after tartományban
        for d_off in range(-days_before, days_after + 1):
            if d_off != 0:
                raw_offsets.append((d_off, 0))
    elif mode == "shift":
        max_shift = max(days_before, days_after)
        for s in range(1, max_shift + 1):
            if s <= days_before:
                raw_offsets.append((-s, -s))
            if s <= days_after:
                raw_offsets.append((s, s))
    elif mode == "extend":
        # 'extend': dep csak korábbra (-days_before..0), ret csak későbbre (0..+days_after)
        for d_off in range(0, -days_before - 1, -1):
            for r_off in range(0, days_after + 1):
                if d_off == 0 and r_off == 0:
                    continue
                raw_offsets.append((d_off, r_off))
    else:
        # 'both': korábbi/későbbi indulás (-span_dep..+span_dep) ÉS korábbi/későbbi hazaút (-span_ret..+span_ret)
        span_dep = max(days_before, flex_days)
        span_ret = max(days_after, flex_days)
        for d_off in range(-span_dep, span_dep + 1):
            for r_off in range(-span_ret, span_ret + 1):
                if d_off == 0 and r_off == 0:
                    continue
                raw_offsets.append((d_off, r_off))

    # Rendezés a legkisebb összesített dátumeltérés szerint (azonosság esetén a kisebb visszaúti eltérés előbb)
    raw_offsets.sort(key=lambda pair: (abs(pair[0]) + abs(pair[1]), abs(pair[1]), abs(pair[0]), pair[0], pair[1]))

    results: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()

    for d_off, r_off in raw_offsets:
        alt_dep_dt = dep_dt + timedelta(days=d_off)
        alt_dep_str = alt_dep_dt.strftime("%Y-%m-%d")
        if alt_dep_str < today_cutoff:
            continue

        if ret_dt is not None:
            alt_ret_dt = ret_dt + timedelta(days=r_off)
            if (alt_ret_dt - alt_dep_dt).days < min_nights:
                continue
            alt_ret_str = alt_ret_dt.strftime("%Y-%m-%d")
        else:
            alt_ret_str = ""

        key = (alt_dep_str, alt_ret_str)
        if key in seen or key == (departure_date, return_date or ""):
            continue
        seen.add(key)

        label = _describe_offset(d_off, r_off, has_return=ret_dt is not None)
        results.append((alt_dep_str, alt_ret_str, label))
        if max_combinations > 0 and len(results) >= max_combinations:
            break

    return results


def _describe_offset(dep_offset: int, ret_offset: int, has_return: bool = True) -> str:
    parts = []
    if dep_offset < 0:
        parts.append(f"{abs(dep_offset)} nappal korábbi indulás")
    elif dep_offset > 0:
        parts.append(f"{dep_offset} nappal későbbi indulás")

    if has_return:
        if ret_offset > 0:
            parts.append(f"{ret_offset} nappal későbbi hazaút")
        elif ret_offset < 0:
            parts.append(f"{abs(ret_offset)} nappal korábbi hazaút")

    return " + ".join(parts) if parts else "Alap dátum"


def has_quota_for_flex_checks(min_buffer: int = DEFAULT_FLEX_QUOTA_BUFFER) -> bool:
    """FinOps védelem: csak akkor engedi a rugalmas mellékkereséseket, ha van elég havi tartalék."""
    remaining = get_monthly_api_limit() - get_monthly_api_usage()
    return remaining > max(0, int(min_buffer))


def evaluate_flex_alternatives(
    item: dict,
    base_flight: dict,
    origin: str,
) -> dict | None:
    """
    Lekéri és összehasonlítja az esedékes rugalmas dátum-alternatívákat az alap járattal
    mind repjegyár, mind teljes becsült utazási költség (repjegy + kinti éjszakák EUR->HUF) szerint.
    """
    flex_days = int(item.get("flex_days", 0) or 0)
    flex_before = item.get("flex_days_before")
    flex_after = item.get("flex_days_after")

    pairs = generate_flex_date_pairs(
        departure_date=item["departure_date"],
        return_date=item.get("return_date", ""),
        flex_mode=item.get("flex_mode", "both"),
        flex_days=flex_days,
        flex_days_before=int(flex_before) if flex_before is not None else None,
        flex_days_after=int(flex_after) if flex_after is not None else None,
        max_combinations=int(item.get("max_flex_combinations", DEFAULT_MAX_FLEX_COMBINATIONS)),
    )
    if not pairs:
        return None

    flex_every = int(item.get("flex_check_every_n_days", DEFAULT_FLEX_CHECK_EVERY_N_DAYS))
    min_saving_huf = int(item.get("flex_min_saving_huf", DEFAULT_FLEX_MIN_SAVING_HUF))
    quota_buffer = int(item.get("flex_min_quota_buffer", DEFAULT_FLEX_QUOTA_BUFFER))
    target_price = int(item.get("target_price_huf", base_flight["price"]))
    dest = item["destination"].upper()

    quota_ok_at_start = has_quota_for_flex_checks(min_buffer=quota_buffer)
    if not quota_ok_at_start:
        print(
            f"  💳 [FLEX FINOPS] Élő rugalmas keresés szünetel (kvótatartalék < {quota_buffer} kredit); "
            f"korábbi lokális mérések használata."
        )

    base_cost = calculate_total_trip_cost(
        base_flight["price"],
        dest,
        base_flight["departure_date"],
        base_flight.get("return_date", ""),
    )

    alternatives: list[dict] = []
    for alt_dep, alt_ret, offset_label in pairs:
        days_ago = days_since_last_check(origin, dest, alt_dep, alt_ret)
        can_query_live = has_quota_for_flex_checks(min_buffer=quota_buffer) and (
            days_ago is None or days_ago >= flex_every
        )

        alt_flight = None
        is_cached = False
        cached_days_ago = 0

        if can_query_live:
            print(f"  🗓️ [FLEX ELLENŐRZÉS] {origin} -> {dest}: {alt_dep} -> {alt_ret or 'Egyirányú'} ({offset_label})")
            alt_flight = fetch_flight_price(
                origin=origin,
                destination=dest,
                departure_date=alt_dep,
                return_date=alt_ret or None,
            )
        else:
            cached = get_latest_cached_flight(origin, dest, alt_dep, alt_ret)
            if cached:
                is_cached = True
                cached_days_ago = cached["days_ago"]
                alt_flight = cached
                print(
                    f"  ⏭️ [FLEX CACHE {alt_dep} -> {alt_ret or 'Egyirányú'}] "
                    f"Lokális ár betöltve ({cached['price']} Ft, {cached_days_ago} napja mérve, 0 kredit)."
                )
            elif days_ago is not None:
                print(
                    f"  ⏭️ [FLEX {alt_dep} -> {alt_ret or 'Egyirányú'}] Kihagyva "
                    f"(utolsó ellenőrzés: {days_ago} napja, gyakoriság: {flex_every} nap)."
                )

        if not alt_flight:
            continue

        alt_cost = calculate_total_trip_cost(
            alt_flight["price"],
            dest,
            alt_dep,
            alt_ret,
        )

        flight_saving_huf = base_flight["price"] - alt_flight["price"]
        net_total_saving_huf = base_cost["total_cost_huf"] - alt_cost["total_cost_huf"]
        extra_nights = (
            (alt_cost["nights"] - base_cost["nights"])
            if (alt_cost["nights"] is not None and base_cost["nights"] is not None)
            else 0
        )
        # Hosszabb/azonos útnál a plusz éjszakák költségével csökkentett nettó megtakarítás dönt;
        # rövidebb útnál (pl. 1 nappal későbbi indulás / korábbi hazaút) a repjegyen is valódi
        # megtakarításnak kell lennie, miközben a net_total_saving_huf a teljes nyaralás spórolását mutatja.
        deal_score_huf = net_total_saving_huf if extra_nights >= 0 else flight_saving_huf

        alternatives.append({
            "departure_date": alt_dep,
            "return_date": alt_ret,
            "offset_label": offset_label,
            "price": alt_flight["price"],
            "airline": alt_flight.get("airline", "Ismeretlen"),
            "duration_str": alt_flight.get("duration_str", ""),
            "nights": alt_cost["nights"],
            "extra_nights": extra_nights,
            "stay_cost_huf": alt_cost["stay_cost_huf"],
            "total_cost_huf": alt_cost["total_cost_huf"],
            "flight_saving_huf": flight_saving_huf,
            "net_total_saving_huf": net_total_saving_huf,
            "deal_score_huf": deal_score_huf,
            "hits_target_price": alt_flight["price"] <= target_price,
            "is_cached": is_cached,
            "cached_days_ago": cached_days_ago,
        })

    if not alternatives:
        return None

    # Legjobb alternatíva kiválasztása a valódi megtakarítási érték (azonosság esetén teljes út, majd jegyár) alapján
    alternatives.sort(key=lambda a: (-a["deal_score_huf"], a["total_cost_huf"], a["price"]))
    best = alternatives[0]

    beats_total_threshold = best["deal_score_huf"] >= min_saving_huf
    unlocks_target_price = (
        best["hits_target_price"]
        and base_flight["price"] > target_price
        and best["deal_score_huf"] > 0
    )

    # Önálló flex riasztást csak frissen lekérdezett (nem cache-elt) nyerő alternatíva indíthat
    should_trigger_flex_alert = False
    if (beats_total_threshold or unlocks_target_price) and not best["is_cached"]:
        should_trigger_flex_alert = should_send_alert(
            origin,
            dest,
            best["departure_date"],
            best["return_date"],
            best["price"],
        )

    return {
        "base_total_cost_huf": base_cost["total_cost_huf"],
        "base_nights": base_cost["nights"],
        "eur_huf_rate": base_cost["eur_huf_rate"],
        "daily_eur": base_cost["daily_eur"],
        "min_saving_huf": min_saving_huf,
        "alternatives": alternatives,
        "best_alternative": best,
        "is_recommended": beats_total_threshold or unlocks_target_price,
        "should_trigger_flex_alert": should_trigger_flex_alert,
    }
