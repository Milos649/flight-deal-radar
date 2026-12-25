# ✈️ Flight Deal Radar – Automated ETL, FinOps & AI Travel Decision Pipeline

Kétfázisú, adatvezérelt repülőjegy-kutató és döntéstámogató ETL pipeline. Régiós szinten (hónap-, évszak- vagy pontos dátumablakkal), valamint deklaratív figyelőlistán (`watchlist.json`) keresztül keresi a legjobb ajánlatokat, hibrid historikus medián alapján dönt, élő EUR/HUF árfolyammal teljes utazási költséget számol, élő Google News RSS hírekkel és strukturált Gemini AI-val értékel, majd 60 napos ártrend-grafikonnal riaszt Telegramon.

---

## 🎯 Főbb Mérnöki Megoldások

1. **Kétlépcsős API Optimalizáció & FinOps Kvóta-őr (`explorer.py`, `database.py`):**
   - Az 1. fázis 1etlen `google_travel_explore` hívással (Google Knowledge Graph ID alapján) lehúzza egy teljes ország legolcsóbb közvetlen járatait, majd `IATA` kód szerint deduplikálja őket.
   - Az `AUTO_ROTATE` mód napi ciklusban forgatja a régiókat (`ITALY`, `GREECE`, `SPAIN`), a beépített SQLite **`api_usage` FinOps vészfék** pedig valós időben számolja a havi SerpApi fogyasztást és megállítja a hívásokat a havi keret (`MONTHLY_API_LIMIT=95`) elérésekor.
2. **Egynapos (Reggel oda – Este vissza), Egyéni Hosszúságú és Rugalmas Fesztivál/Árváltozás Figyelő Mód (`ingestion.py`, `flex_optimizer.py`, `watchlist.json`):**
   - `CUSTOM_STAY_DAYS=0` esetén automatikusan aktív a reggeli indulási (`04:00–12:00`) és esti visszaút (`17:00–24:00`) idősáv-szűrő.
   - A `watchlist.json` segítségével konkrét események (pl. nyári fesztiválok) napi automatikus követése, árváltozás-riasztása (`min_change_huf`, `min_change_pct`) és céláras figyelése is megoldott anélkül, hogy kódot kellene módosítani.
   - **Rugalmas Dátumablak Optimalizáló (`flex_mode`: `both` / `extend` / `shift`):** Konfigurálható időközönként (`flex_check_every_n_days`, FinOps kvótatartalék-védelemmel és 0 kredites lokális cache-visszaolvasással) ellenőrzi a ±1–2 napos korábbi/későbbi ki- és hazautazási alternatívákat (rövidebb, eltolt és hosszabb nyaralásokat is), majd az éjszakák EUR/HUF költségét is beleszámolva kiszámítja a **valós összmegtakarítást**. `SEARCH_REGION=WATCHLIST_ONLY` esetén kizárólag a figyelőlista fut.
3. **Cold-Start Hibrid Árelemző & Élő Teljes Költségkalkulátor (`analyzer.py`, `fx_rates.py`):**
   - Összefésüli a Google Flights 60 napos ártörténetét (`price_insights`) a lokális SQLite idősorral (`price_history`), így az 1. naptól megbízható mediánt számol.
   - Ingyenes ECB/Frankfurter árfolyam-API segítségével a repjegyhez hozzáadja a Numbeo-alapú kinti napi költségindexet a pontos éjszakák számára vetítve, megadva a **teljes becsült utazási büdzsét forintban**.
4. **Strukturált AI Értékelő + Élő Hír Radar (`news_radar.py`, `ai_evaluator.py`):**
   - Elmúlt 14 napi Google News RSS szalagcímek (sztrájkok, viharok) + Pydantic (`DestinationReview`) validált Gemini kimenet 24 órás SQLite Cache TTL-lel és biztonságos `score=0.0` fallbackkel.
5. **CI/CD Automatizálás & Állapotmegőrzés (`.github/workflows/radar.yml`):**
   - Napi ütemezett futás (08:00 CET) + interaktív, 10 paraméteres `workflow_dispatch` vezérlőpult, minden futás előtt automatikus mockolt unit tesztekkel (`38 tests`), hibatűrő `actions/cache/save@v4` SQLite adatbázis-átörökítéssel és 30 napos artifact biztonsági mentéssel.
6. **Kétirányú Interaktív Telegram Bot (`telegram_bot.py`, `src/bot_handler.py`):**
   - Telefonról, kódszerkesztés nélkül kezelhető figyelőlista (`/watchlist`, `/add`, `/flex`, `/toggle`, `/remove`), havi FinOps kvóta-lekérdezés (`/quota`) és azonnali élő járategyenleg + AI + grafikon lekérdezés (`/check`), szigorú `TELEGRAM_CHAT_ID` jogosultság-szűréssel.

---

## 🏗 Rendszerarchitektúra

```mermaid
flowchart TD
    A[GitHub Actions Cron / Manual UI] --> B{Mód választás}
    B -->|Célzott / Watchlist| C[watchlist.json / TARGET_AIRPORT]
    B -->|Régiós Keresés| D[Stage 1: explorer.py + Évszak/Ablak Szűrő]
    D -->|IATA Deduplikáció + Top N| E(Stage 2: ingestion.py)
    C --> E
    E <-->|FinOps Kvóta-őr| Q[(SQLite: api_usage)]
    E -->|google_flights + 60d insights| F[(SQLite: price_history UPSERT)]
    F --> G(Stage 3: analyzer.py + fx_rates.py)
    G -->|Hibrid Medián + Élő EUR/HUF Teljes Költség| H{is_deal / Célár elérve?}
    H -->|Nem| I[Pass / Wait / Kiszűrve]
    H -->|Igen| J(Stage 4: news_radar.py + ai_evaluator.py)
    J -->|Google News RSS + Pydantic Schema| K[(SQLite: 24h AI Cache)]
    K --> L{AI Score >= 7.0 & !is_fallback?}
    L -->|Igen| M{Spam-szűrő: sent_alerts}
    M -->|Új / -10% áresés / >7 nap| N(Stage 5: visualizer.py + notifier.py)
    N -->|60 napos Matplotlib Chart + HTML Escaped Alert| O((Telegram Bot))
```

---

## 🚀 Telepítés és Futtatás

```bash
git clone [https://github.com/Milos649/flight-deal-radar.git](https://github.com/Milos649/flight-deal-radar.git)
cd flight-deal-radar
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

### Környezeti változók (`.env`)
```env
SERPAPI_KEY=your_serpapi_key
GEMINI_API_KEY=your_gemini_api_key
TELEGRAM_TOKEN=your_telegram_bot_token
TELEGRAM_CHAT_ID=your_telegram_chat_id

# Opcionális szűrők és kvóta
SEARCH_ORIGIN=BUD
SEARCH_REGION=WATCHLIST_ONLY
SEARCH_PERIOD=ANY
DATE_FROM=
DATE_TO=
SEARCH_DURATION=1
CUSTOM_STAY_DAYS=AUTO
MAX_BUDGET_HUF=55000
TOP_N_VERIFY=2
MONTHLY_API_LIMIT=95
# GEMINI_MODELS=gemini-3.1-flash-lite,gemini-3.8-flash
# ALLOW_AI_FALLBACK_ALERTS=false
# FETCH_RETURN_SCHEDULE=false
```

### Tesztek és indítás
```bash
python -m unittest discover -s tests -v
python main.py

# Interaktív kétirányú Telegram Bot indítása (folyamatos vagy egyszeri mód):
python telegram_bot.py
python telegram_bot.py --once
```