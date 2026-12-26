import os
import json
import time
from datetime import datetime
from dotenv import load_dotenv
from pydantic import BaseModel, Field
from google import genai
from google.genai import types, errors
from database import get_db, get_deterministic_daily_cost
from news_radar import fetch_destination_news

load_dotenv()

class DestinationReview(BaseModel):
    score: float = Field(ge=1.0, le=10.0, description="Pontszám 1.0-tól 10.0-ig (időjárás, élmény és aktuális hírek alapján).")
    weather_vibe: str = Field(description="Rövid, 3-5 szavas összegzés a várható időjárásról.")
    news_alert: str = Field(description="1 mondatos összegzés az aktuális hírekről (van-e sztrájk, vihar, vagy minden nyugodt).")
    pros: list[str] = Field(description="Top 2-3 érv az utazás mellett.")
    cons: list[str] = Field(description="1-2 esetleges hátrány.")
    summary_hu: str = Field(description="Tömör, 2 mondatos magyar ajánló a Telegram üzenetbe.")

DEFAULT_GEMINI_MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-flash-lite-latest",
    "gemini-2.5-flash",
]

def get_configured_models() -> list[str]:
    env_models = (os.getenv("GEMINI_MODELS") or "").strip()
    if env_models:
        parsed = [m.strip() for m in env_models.split(",") if m.strip()]
        if parsed:
            return parsed
    return list(DEFAULT_GEMINI_MODELS)

def normalize_airline_key(airline: str) -> str:
    cleaned = (airline or "").strip()
    return "" if cleaned.lower() in ("", "ismeretlen", "unknown") else cleaned.upper()

def evaluate_destination(destination_code: str, departure_date: str, city_name: str = "", airline: str = "") -> dict:
    travel_month = datetime.strptime(departure_date, "%Y-%m-%d").month
    target_name = (city_name or "").strip() or destination_code
    deterministic_eur = get_deterministic_daily_cost(destination_code)
    airline_key = normalize_airline_key(airline)

    cached = get_cached_evaluation(destination_code, travel_month, airline_key)
    if cached and "news_alert" in cached:
        airline_tag = f", {airline}" if airline_key else ""
        print(f"[CACHE HIT - <24h] AI értékelés betöltve innen: {target_name} ({travel_month}. hó{airline_tag})")
        cached["daily_budget_eur"] = deterministic_eur
        cached["is_fallback"] = False
        return cached

    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        print("[KRITIKUS] Hiányzó GEMINI_API_KEY! Fallback aktiválva (score=0.0).")
        return _build_fallback_review(deterministic_eur)

    headlines = fetch_destination_news(target_name, airline)
    news_context = "\n".join(f"- {h}" for h in headlines) if headlines else "Nincs különösebb rendkívüli hír."

    client = genai.Client(
        api_key=api_key,
        http_options={"timeout": 15000}
    )

    prompt = f"""
    Egy utazó olcsó repülőjegyet talált ide: {target_name} ({destination_code}),
    légitársaság: {airline or 'Ismeretlen'}, az utazás hónapja: {travel_month}. hónap.
    A város determinisztikus napi költségindexe: ~{deterministic_eur} EUR/nap.

    FRISS HÍREK A TÉRSÉGBŐL ÉS A LÉGITÁRSASÁGRÓL (elmúlt 14 nap):
    {news_context}

    Értékeld kritikusan:
    1. Mennyire jó ötlet ide utazni ebben a hónapban (időjárás, nyitvatartás, tömeg)?
    2. A fenti friss hírek alapján van-e bármilyen veszély (sztrájk, lezárás, rossz idő) vagy pozitívum?
    """

    models_to_try = get_configured_models()

    for idx, model_name in enumerate(models_to_try):
        try:
            print(f"[AI + HÍR RADAR] Elemzés futtatása ({model_name})...")
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=DestinationReview,
                    temperature=0.3
                )
            )
            result_dict = DestinationReview.model_validate_json(response.text).model_dump()
            result_dict["daily_budget_eur"] = deterministic_eur
            result_dict["is_fallback"] = False
            save_evaluation_to_cache(destination_code, travel_month, result_dict, airline_key)
            print(f"[AI SIKER] Valódi LLM válasz érkezett ({model_name} -> {result_dict['score']}/10)")
            return result_dict

        except errors.APIError as e:
            print(f"[AI API HIBA] {model_name} ({e.code}): {e.message}")
            if idx < len(models_to_try) - 1 and e.code != 404:
                time.sleep(1.0)
        except Exception as e:
            print(f"[AI HÁLÓZATI HIBA] {model_name} ({type(e).__name__}): {e}")
            if idx < len(models_to_try) - 1:
                time.sleep(1.0)

    print("[KRITIKUS] Minden AI modell elbukott! Fallback aktiválva (score=0.0, riasztás letiltva).")
    return _build_fallback_review(deterministic_eur)

def _build_fallback_review(deterministic_eur: int) -> dict:
    return {
        "score": 0.0,
        "is_fallback": True,
        "weather_vibe": "Nem elérhető (AI hiba)",
        "daily_budget_eur": deterministic_eur,
        "news_alert": "AI elemzés nem volt elérhető, ellenőrizd a híreket manuálisan!",
        "pros": [],
        "cons": ["AI szolgáltatás átmenetileg nem elérhető"],
        "summary_hu": "Az AI értékelő nem tudta ellenőrizni a célállomást."
    }

def get_cached_evaluation(dest: str, month: int, airline_key: str = ""):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT ai_score, ai_summary FROM destination_evaluations
            WHERE destination = ? AND travel_month = ? AND airline = ?
              AND (JULIANDAY('now') - JULIANDAY(updated_at)) < 1.0
        """, (dest, month, airline_key))
        row = cursor.fetchone()
    return json.loads(row[1]) if row else None

def save_evaluation_to_cache(dest: str, month: int, data: dict, airline_key: str = ""):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR REPLACE INTO destination_evaluations (destination, travel_month, airline, ai_score, ai_summary, updated_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """, (dest, month, airline_key, data["score"], json.dumps(data, ensure_ascii=False)))