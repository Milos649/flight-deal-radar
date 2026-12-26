import os
import html
import requests
from dotenv import load_dotenv
from fx_rates import calculate_total_trip_cost

load_dotenv()

def _build_flex_section(flight: dict) -> str:
    flex_comp = flight.get("flex_comparison") or {}
    best = flex_comp.get("best_alternative")
    if not best:
        return ""

    alt_dep = html.escape(str(best["departure_date"]))
    alt_ret_raw = best.get("return_date") or ""
    alt_date_label = html.escape(f"{best['departure_date']} ➡️ {alt_ret_raw or 'Egyirányú'}")
    offset_label = html.escape(str(best.get("offset_label", "Rugalmas dátum")))
    fmt_alt_price = f"{best['price']:,}".replace(",", " ")
    fmt_alt_total = f"{best['total_cost_huf']:,}".replace(",", " ")
    cache_note = f" <i>({best['cached_days_ago']} napja mérve)</i>" if best.get("is_cached") else ""

    alt_gf_link = (
        f"https://www.google.com/travel/flights?q=Flights%20to%20{flight['destination']}"
        f"%20from%20{flight['origin']}%20on%20{alt_dep}"
        + (f"%20through%20{html.escape(alt_ret_raw)}" if alt_ret_raw else "%20one%20way")
    )

    net_sav = best.get("net_total_saving_huf", 0)
    flight_sav = best.get("flight_saving_huf", 0)
    deal_score = best.get("deal_score_huf", net_sav)
    extra_nights = best.get("extra_nights", 0)
    nights_val = best.get("nights")
    nights_tag = f"{nights_val} éj + repjegy" if nights_val is not None else "repjegy"

    runner_ups = [
        a for a in (flex_comp.get("alternatives") or [])[1:]
        if a.get("deal_score_huf", a.get("net_total_saving_huf", 0)) > 0
    ][:2]
    runner_up_lines = ""
    for alt in runner_ups:
        r_dates = html.escape(f"{alt['departure_date']} ➡️ {alt.get('return_date') or 'Egyirányú'}")
        r_price = f"{alt['price']:,}".replace(",", " ")
        r_tot = f"{alt['total_cost_huf']:,}".replace(",", " ")
        r_n = f"{alt['nights']} éj, " if alt.get("nights") is not None else ""
        runner_up_lines += f"• Másik jó opció: <b>{r_dates}</b> – jegy: <b>{r_price} Ft</b> ({r_n}teljes: ~{r_tot} Ft)\n"

    if deal_score > 0 and net_sav > 0:
        fmt_net_sav = f"{net_sav:,}".replace(",", " ")
        flight_note = (
            f"-{f'{flight_sav:,}'.replace(',', ' ')} Ft a jegyen"
            if flight_sav >= 0
            else f"+{f'{abs(flight_sav):,}'.replace(',', ' ')} Ft a jegyen"
        )
        if extra_nights > 0:
            extra_note = f", +{extra_nights} éj kinti költséggel együtt is"
        elif extra_nights < 0:
            extra_note = f", {extra_nights} éjjel rövidebb nyaralással"
        else:
            extra_note = ", azonos éjszakaszámmal"
        return (
            f"💡 <b>Rugalmas Dátum Optimalizáló ({offset_label}):</b>\n"
            f"• Jobb dátum: <b>{alt_date_label}</b>{cache_note}\n"
            f"• Repjegy: <b>{fmt_alt_price} Ft</b> <i>({flight_note})</i>\n"
            f"• Teljes út ({nights_tag}): <b>~{fmt_alt_total} Ft</b> "
            f"(<b>-{fmt_net_sav} Ft összmegtakarítás{extra_note}!</b>)\n"
            f"{runner_up_lines}"
            f"• 🔗 <a href='{alt_gf_link}'>Alternatív dátum megnyitása Google Flights-on</a>\n\n"
        )

    if flight_sav > 0:
        fmt_flight_sav = f"{flight_sav:,}".replace(",", " ")
        fmt_extra_gap = f"{abs(net_sav):,}".replace(",", " ")
        return (
            f"🗓 <b>Rugalmas Dátum Összehasonlítás ({offset_label}):</b>\n"
            f"• Alternatív dátum: <b>{alt_date_label}</b>{cache_note}\n"
            f"• Repjegy: <b>{fmt_alt_price} Ft</b> (<b>-{fmt_flight_sav} Ft olcsóbb jegy</b>, "
            f"de +{extra_nights} éj kinti költséggel a teljes út ~{fmt_alt_total} Ft, +{fmt_extra_gap} Ft)\n"
            f"• 🔗 <a href='{alt_gf_link}'>Alternatív dátum megnyitása Google Flights-on</a>\n\n"
        )

    return (
        f"🗓 <b>Rugalmas dátumok (±nap):</b> Jelenleg az alap dátum a legkedvezőbb "
        f"<i>(legközelebbi alternatíva: {alt_date_label} – jegy: {fmt_alt_price} Ft, teljes: ~{fmt_alt_total} Ft)</i>.\n\n"
    )


def send_telegram_alert(
    flight: dict,
    analysis: dict,
    ai_review: dict,
    is_targeted: bool = False,
    chat_id: str | None = None,
    token: str | None = None,
) -> bool:
    bot_token = token or os.getenv("TELEGRAM_TOKEN")
    target_chat = chat_id or os.getenv("TELEGRAM_CHAT_ID")
    if not bot_token or not target_chat:
        print("[HIBA] Hiányzó Telegram konfiguráció a .env fájlból!")
        return False

    score = ai_review["score"]
    score_emoji = "🔥" if score >= 8.5 else "✅" if score >= 7.0 else "⚠️"

    watchlist_name = flight.get("watchlist_name")
    watchlist_alert = flight.get("watchlist_alert") or {}
    if watchlist_name:
        escaped_wl = html.escape(watchlist_name)
        evt = watchlist_alert.get("event_type", "TARGET_REACHED")
        if evt == "TARGET_REACHED":
            header = f"🎯 <b>FIGYELŐLISTA CÉLÁR ELÉRVE: {escaped_wl}</b>"
        elif evt == "TARGET_DROP":
            header = f"🔥 <b>CÉLÁR ALATTI ÁRESÉS: {escaped_wl}</b>"
        elif evt == "PRICE_DROP":
            header = f"📉 <b>ÁRESÉS (FIGYELŐLISTA): {escaped_wl}</b>"
        elif evt == "PRICE_RISE":
            header = f"📈 <b>DRÁGULÁS (FIGYELŐLISTA): {escaped_wl}</b>"
        elif evt == "FLEX_DEAL":
            header = f"💡 <b>OKOS DÁTUMCSÚSZTATÁS TALÁLAT: {escaped_wl}</b>"
        elif evt == "MANUAL_CHECK":
            header = f"🔎 <b>ÉLŐ KÉZI ELLENŐRZÉS: {escaped_wl}</b>"
        elif evt == "INITIAL":
            header = f"📌 <b>FIGYELŐLISTA AKTÍV (ELSŐ MÉRÉS): {escaped_wl}</b>"
        else:
            header = f"📌 <b>FIGYELŐLISTA FRISSÍTÉS: {escaped_wl}</b>"
    elif is_targeted:
        header = "🎯 <b>CÉLZOTT JÁRAT JELENTÉS</b> 🎯"
    else:
        header = "🚨 <b>OKOS UTAZÁSI RADAR TALÁLAT!</b> 🚨"

    pros_text = html.escape(", ".join(ai_review.get("pros", [])))
    cons_text = html.escape(", ".join(ai_review.get("cons", [])))
    weather_vibe = html.escape(str(ai_review.get("weather_vibe", "")))
    news_alert = html.escape(str(ai_review.get("news_alert", "Nincs rendkívüli esemény.")))
    summary_hu = html.escape(str(ai_review.get("summary_hu", "")))
    reason_text = html.escape(str(analysis.get("reason", "")))
    airline_str = html.escape(str(flight.get("airline", "Ismeretlen")))

    raw_city = f"{flight.get('city_name', '')} ({flight['destination']})".strip()
    city_label = html.escape(raw_city)
    date_label = html.escape(f"{flight['departure_date']} ➡️ {flight.get('return_date') or 'Egyirányú'}")
    duration_info = html.escape(str(flight.get("duration_str", "Ismeretlen menetidő")))

    formatted_price = f"{flight['price']:,}".replace(",", " ")
    formatted_median = f"{analysis['median_price']:,}".replace(",", " ")

    disc = analysis["discount_pct"]
    discount_label = f"-{disc}%" if disc >= 0 else f"+{abs(disc)}%"

    price_change_line = ""
    if watchlist_alert:
        prev_price = watchlist_alert.get("previous_price")
        diff_huf = watchlist_alert.get("diff_huf")
        diff_pct = watchlist_alert.get("diff_pct")
        target_huf = watchlist_alert.get("target_price_huf") or flight.get("target_price_huf")
        target_str = f"{target_huf:,}".replace(",", " ") if target_huf is not None else ""

        if prev_price is not None and diff_huf is not None:
            formatted_prev = f"{prev_price:,}".replace(",", " ")
            formatted_diff = f"{abs(diff_huf):,}".replace(",", " ")
            sign = "+" if diff_huf > 0 else "-"
            trend_emoji = "📈" if diff_huf > 0 else "📉"
            pct_str = f"{sign}{abs(diff_pct)}%" if diff_pct is not None else ""
            target_part = f" | Célár: {target_str} Ft" if target_str else ""
            price_change_line = (
                f"{trend_emoji} <b>Árváltozás:</b> {formatted_prev} Ft ➡️ <b>{formatted_price} Ft</b> "
                f"(<b>{sign}{formatted_diff} Ft / {pct_str}</b>){target_part}\n"
            )
        elif target_huf is not None:
            delta_to_target = flight["price"] - target_huf
            if delta_to_target <= 0:
                status_note = "céláron belül!"
            else:
                formatted_gap = f"{delta_to_target:,}".replace(",", " ")
                status_note = f"+{formatted_gap} Ft a célár felett"
            price_change_line = f"🎯 <b>Figyelt célár:</b> {target_str} Ft <i>({status_note})</i>\n"

    cost = calculate_total_trip_cost(
        flight["price"],
        flight["destination"],
        flight["departure_date"],
        flight.get("return_date", "")
    )
    fx_tag = f"{cost['eur_huf_rate']:.0f} Ft/EUR"

    if cost["nights"] is not None:
        formatted_total = f"{cost['total_cost_huf']:,}".replace(",", " ")
        formatted_stay = f"{cost['stay_cost_huf']:,}".replace(",", " ")
        if cost["is_same_day"]:
            budget_line = (
                f"🧳 <b>Teljes 1 napos becslés:</b> <b>~{formatted_total} Ft</b> "
                f"<i>(kinti nap szállás nélkül: ~{cost['stay_cost_eur']} EUR / {formatted_stay} Ft @ {fx_tag})</i>\n"
            )
        else:
            budget_line = (
                f"🧳 <b>Teljes út ({cost['nights']} éj + repjegy):</b> <b>~{formatted_total} Ft</b> "
                f"<i>(kint: ~{cost['daily_eur']} EUR/nap = {formatted_stay} Ft @ {fx_tag})</i>\n"
            )
    else:
        budget_line = f"🏨 <b>Kinti napi költségindex:</b> ~{cost['daily_eur']} EUR / nap <i>(Numbeo alapú)</i>\n"

    gf_link = (
        f"https://www.google.com/travel/flights?q=Flights%20to%20{flight['destination']}"
        f"%20from%20{flight['origin']}%20on%20{flight['departure_date']}"
        + (f"%20through%20{flight['return_date']}" if flight.get("return_date") else "%20one%20way")
    )

    if ai_review.get("is_fallback", False):
        ai_section = (
            f"⚠️ <b>AI Értékelés:</b> <i>átmenetileg nem elérhető</i>\n"
            f"📰 <b>Hír Radar:</b> {news_alert}\n\n"
        )
    else:
        ai_section = (
            f"{score_emoji} <b>AI Értékelés: {score}/10</b>\n"
            f"🌤 <b>Időjárás:</b> {weather_vibe}\n"
            f"📰 <b>Hír Radar:</b> {news_alert}\n"
            f"👍 <b>Mellette:</b> {pros_text}\n"
            f"👎 <b>Ellene:</b> {cons_text}\n\n"
            f"💬 <i>\"{summary_hu}\"</i>\n\n"
        )

    flex_section = _build_flex_section(flight)

    trip_type_label = "(oda-vissza)" if flight.get("return_date") else "(egyirányú)"

    message = (
        f"{header}\n\n"
        f"✈️ <b>Úti cél:</b> {flight['origin']} ➡️ <b>{city_label}</b> ({airline_str})\n"
        f"⏱ <b>Járat infó:</b> {duration_info}\n"
        f"📅 <b>Időszak:</b> {date_label} <i>({flight['days_left']} nap múlva)</i>\n"
        f"💰 <b>Repjegy {trip_type_label}:</b> <b>{formatted_price} Ft</b> <i>({discount_label} a {formatted_median} Ft mediánhoz képest)</i>\n"
        f"{price_change_line}"
        f"{budget_line}"
        f"📊 <b>Árelemzés:</b> <code>{analysis['recommendation']}</code> – {reason_text}\n\n"
        f"{flex_section}"
        f"{ai_section}"
        f"🔗 <a href='{gf_link}'>Megnyitás Google Flights-on</a>"
    )

    photo_msg_id = None
    chart_path = flight.get("chart_path", "")
    if chart_path and os.path.exists(chart_path):
        photo_url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
        try:
            with open(chart_path, "rb") as photo:
                photo_resp = requests.post(photo_url, files={"photo": photo}, data={"chat_id": target_chat}, timeout=15)
                if photo_resp.status_code == 200:
                    photo_msg_id = (photo_resp.json().get("result") or {}).get("message_id")
                else:
                    print(f"[TELEGRAM KÉP HIBA] {photo_resp.status_code}: {photo_resp.text}")
        except (requests.RequestException, ValueError) as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            detail = f"{type(e).__name__} (HTTP {status})" if status is not None else type(e).__name__
            print(f"[TELEGRAM KÉP HÁLÓZATI HIBA] {detail}")

    text_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": target_chat,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    if photo_msg_id is not None:
        payload["reply_to_message_id"] = photo_msg_id
        payload["allow_sending_without_reply"] = True
    try:
        response = requests.post(text_url, json=payload, timeout=15)
        if response.status_code == 200:
            print(f"[TELEGRAM] Értesítés sikeresen elküldve ide: {flight['destination']}!")
            return True
        print(f"[TELEGRAM HIBA] {response.status_code}: {response.text}")
        return False
    except requests.RequestException as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        detail = f"{type(e).__name__} (HTTP {status})" if status is not None else type(e).__name__
        print(f"[TELEGRAM HÁLÓZATI HIBA] {detail}")
        return False