import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT_DIR))
sys.path.append(str(ROOT_DIR / "src"))

import ai_evaluator
import bot_handler
import database
import explorer
import flex_optimizer
import fx_rates
import ingestion
import main
import news_radar
import notifier
import visualizer
from analyzer import evaluate_price_deal
from database import get_deterministic_daily_cost, DEFAULT_DAILY_COST_EUR
from fx_rates import calculate_total_trip_cost
from main import (
    filter_by_date_window,
    load_active_watchlist,
    process_verified_flights,
    resolve_target_months,
    resolve_target_regions,
)

class TestFlightRadarPipeline(unittest.TestCase):

    @patch("analyzer.get_local_price_history")
    def test_buy_now_high_discount(self, mock_local_history):
        mock_local_history.return_value = [30000, 32000]
        flight_data = {
            "origin": "BUD",
            "destination": "ATH",
            "departure_date": "2027-02-26",
            "return_date": "2027-03-05",
            "price": 18000,
            "days_left": 60,
            "price_insights": {
                "price_history": [[1700000000, 28000], [1700086400, 30000]],
                "typical_price_range": [25000, 35000]
            }
        }
        result = evaluate_price_deal(flight_data)
        self.assertTrue(result["is_deal"])
        self.assertEqual(result["recommendation"], "BUY_NOW")
        self.assertGreaterEqual(result["discount_pct"], 20.0)

    @patch("analyzer.get_local_price_history")
    def test_no_false_buy_when_above_median(self, mock_local_history):
        mock_local_history.return_value = [18000]
        flight_data = {
            "origin": "BUD",
            "destination": "MAD",
            "departure_date": "2027-01-15",
            "return_date": "2027-01-20",
            "price": 22500,
            "days_left": 55,
            "price_insights": {
                "price_history": [[1700000000, 18500], [1700086400, 18800]],
                "typical_price_range": [30000, 45000]
            }
        }
        result = evaluate_price_deal(flight_data)
        self.assertFalse(result["is_deal"])
        self.assertEqual(result["recommendation"], "WAIT")
        self.assertLess(result["discount_pct"], 0.0)

    @patch("analyzer.get_local_price_history")
    def test_wait_when_expensive_and_far_out(self, mock_local_history):
        mock_local_history.return_value = [20000]
        flight_data = {
            "origin": "BUD",
            "destination": "BCN",
            "departure_date": "2027-04-10",
            "return_date": "2027-04-17",
            "price": 35000,
            "days_left": 90,
            "price_insights": {
                "price_history": [[1700000000, 22000], [1700086400, 24000]],
                "typical_price_range": [21000, 28000]
            }
        }
        result = evaluate_price_deal(flight_data)
        self.assertFalse(result["is_deal"])
        self.assertEqual(result["recommendation"], "WAIT")

    @patch("analyzer.get_local_price_history")
    def test_pass_when_expensive_and_close(self, mock_local_history):
        mock_local_history.return_value = [15000]
        flight_data = {
            "origin": "BUD",
            "destination": "BGY",
            "departure_date": "2026-11-20",
            "return_date": "2026-11-25",
            "price": 29000,
            "days_left": 10,
            "price_insights": {
                "price_history": [[1700000000, 15000], [1700086400, 16000]],
                "typical_price_range": [14000, 19000]
            }
        }
        result = evaluate_price_deal(flight_data)
        self.assertFalse(result["is_deal"])
        self.assertEqual(result["recommendation"], "PASS")

    def test_resolve_target_months_seasons_and_window(self):
        march_now = datetime(2027, 3, 10)
        self.assertEqual(resolve_target_months("NYAR", now=march_now), [6, 7, 8])
        self.assertEqual(resolve_target_months("6,7", now=march_now), [6, 7])

        nov_now = datetime(2026, 11, 20)
        self.assertEqual(resolve_target_months("NYAR", now=nov_now), [])
        self.assertEqual(resolve_target_months("TAVASZ", now=nov_now), [3, 4, 5])

    def test_filter_by_date_window(self):
        sample = [
            {"destination": "BGY", "departure_date": "2027-03-10"},
            {"destination": "CTA", "departure_date": "2027-04-05"},
            {"destination": "NAP", "departure_date": "2027-05-01"},
        ]
        filtered = filter_by_date_window(sample, "2027-03-15", "2027-04-20")
        self.assertEqual([c["destination"] for c in filtered], ["CTA"])

    def test_deterministic_daily_cost(self):
        self.assertEqual(get_deterministic_daily_cost("BGY"), 90)
        self.assertEqual(get_deterministic_daily_cost("OTP"), 55)
        self.assertEqual(get_deterministic_daily_cost("UNKNOWN_CODE"), DEFAULT_DAILY_COST_EUR)

    @patch("fx_rates.get_eur_huf_rate", return_value=(400.0, True))
    def test_total_trip_cost_multiday(self, _mock_fx):
        # OTP = 55 EUR/nap * 5 éj = 275 EUR = 110 000 Ft + 30 000 Ft repjegy = 140 000 Ft
        cost = calculate_total_trip_cost(30000, "OTP", "2027-07-07", "2027-07-12")
        self.assertEqual(cost["nights"], 5)
        self.assertFalse(cost["is_same_day"])
        self.assertEqual(cost["total_cost_huf"], 140000)

    @patch("fx_rates.get_eur_huf_rate", return_value=(400.0, True))
    def test_total_trip_cost_same_day(self, _mock_fx):
        # BGY = 90 EUR/nap * 0.45 = 40 EUR = 16 000 Ft + 15 000 Ft repjegy = 31 000 Ft
        cost = calculate_total_trip_cost(15000, "BGY", "2027-02-10", "2027-02-10")
        self.assertEqual(cost["nights"], 0)
        self.assertTrue(cost["is_same_day"])
        self.assertEqual(cost["total_cost_huf"], 31000)

    def test_finops_quota_guard(self):
        """Izolált temp SQLite adatbázison teszteli a havi kvóta-vészféket."""
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_db = Path(tmpdir) / "test_flights.db"
            with patch.object(database, "DB_PATH", temp_db):
                database.init_db()
                self.assertTrue(database.can_make_api_call(limit=2))
                database.log_api_call("google_travel_explore")
                database.log_api_call("google_flights")
                self.assertEqual(database.get_monthly_api_usage(), 2)
                self.assertFalse(database.can_make_api_call(limit=2))

    def test_load_active_watchlist(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wl_path = Path(tmpdir) / "watchlist.json"
            wl_path.write_text(json.dumps([
                {"name": "Aktiv Jovo", "destination": "OTP", "departure_date": "2099-07-07", "active": True},
                {"name": "Inaktiv", "destination": "BGY", "departure_date": "2099-07-07", "active": False},
                {"name": "Multbeli", "destination": "MAD", "departure_date": "2020-01-01", "active": True},
            ]), encoding="utf-8")
            active = load_active_watchlist(wl_path)
            self.assertEqual(len(active), 1)
            self.assertEqual(active[0]["name"], "Aktiv Jovo")

    def test_resolve_target_regions_watchlist_only(self):
        self.assertEqual(resolve_target_regions("WATCHLIST_ONLY"), [])
        self.assertEqual(resolve_target_regions("NONE"), [])
        self.assertEqual(resolve_target_regions("OFF"), [])
        self.assertEqual(resolve_target_regions("ITALY,SPAIN"), ["ITALY", "SPAIN"])

    def test_watchlist_price_change_alert_lifecycle(self):
        """Teszteli az első mérést, kis ingadozást, esést, drágulást és célár-átlépést."""
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_db = Path(tmpdir) / "test_wl.db"
            with patch.object(database, "DB_PATH", temp_db):
                database.init_db()
                args = ("BUD", "OTP", "2027-07-07", "2027-07-12")

                # 1. Első mérés célár felett -> INITIAL riasztás
                r1 = database.evaluate_watchlist_alert(*args, current_price=60000, target_price=45000)
                self.assertTrue(r1["should_notify"])
                self.assertEqual(r1["event_type"], "INITIAL")
                database.record_alert_sent(*args, 60000)

                # 2. Kis ingadozás (-1000 Ft / -1.7%) -> nincs riasztás
                r2 = database.evaluate_watchlist_alert(*args, current_price=59000, target_price=45000)
                self.assertFalse(r2["should_notify"])
                self.assertEqual(r2["event_type"], "UNCHANGED")

                # 3. Lényeges áresés (-3000 Ft az utolsó riasztáshoz képest) -> PRICE_DROP
                r3 = database.evaluate_watchlist_alert(*args, current_price=57000, target_price=45000)
                self.assertTrue(r3["should_notify"])
                self.assertEqual(r3["event_type"], "PRICE_DROP")
                self.assertEqual(r3["diff_huf"], -3000)
                database.record_alert_sent(*args, 57000)

                # 4. Lényeges drágulás (+4000 Ft) -> PRICE_RISE
                r4 = database.evaluate_watchlist_alert(*args, current_price=61000, target_price=45000)
                self.assertTrue(r4["should_notify"])
                self.assertEqual(r4["event_type"], "PRICE_RISE")
                self.assertEqual(r4["diff_huf"], 4000)
                database.record_alert_sent(*args, 46000)

                # 5. Célár átlépése kisebb (-1500 Ft) eséssel is -> TARGET_REACHED
                r5 = database.evaluate_watchlist_alert(*args, current_price=44500, target_price=45000)
                self.assertTrue(r5["should_notify"])
                self.assertEqual(r5["event_type"], "TARGET_REACHED")
                database.record_alert_sent(*args, 44500)

                # 6. Változatlan ár célár alatt -> nincs spam
                r6 = database.evaluate_watchlist_alert(*args, current_price=44500, target_price=45000)
                self.assertFalse(r6["should_notify"])

                # 7. További jelentős esés célár alatt -> TARGET_DROP
                r7 = database.evaluate_watchlist_alert(*args, current_price=40000, target_price=45000)
                self.assertTrue(r7["should_notify"])
                self.assertEqual(r7["event_type"], "TARGET_DROP")

    def test_days_since_last_check_uses_calendar_date(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_db = Path(tmpdir) / "test_days.db"
            with patch.object(database, "DB_PATH", temp_db):
                database.init_db()
                with database.get_db() as conn:
                    conn.execute("""
                        INSERT INTO price_history
                        (origin, destination, departure_date, return_date, airline, price_huf, days_before_departure, scraped_date)
                        VALUES ('BUD', 'OTP', '2027-07-07', '2027-07-12', 'Wizz Air', 52000, 200, DATE('now', '-1 day'))
                    """)
                self.assertEqual(database.days_since_last_check("BUD", "OTP", "2027-07-07", "2027-07-12"), 1)

    def test_project_watchlist_has_active_bud_otp(self):
        items = load_active_watchlist(ROOT_DIR / "watchlist.json")
        self.assertTrue(any(
            i["origin"] == "BUD"
            and i["destination"] == "OTP"
            and i["departure_date"] == "2027-07-07"
            and i["return_date"] == "2027-07-12"
            and i["check_every_n_days"] == 1
            for i in items
        ))

    @patch("analyzer.get_local_price_history")
    def test_no_false_buy_on_cold_start_without_insights(self, mock_local_history):
        """Ha nincs Google price_insights és korábbi napokról sincs lokális mérés, ne adjon téves BUY_NOW-t."""
        mock_local_history.return_value = []
        flight_data = {
            "origin": "BUD",
            "destination": "OTP",
            "departure_date": "2027-07-07",
            "return_date": "2027-07-12",
            "price": 52000,
            "days_left": 190,
            "price_insights": {},
        }
        result = evaluate_price_deal(flight_data)
        self.assertFalse(result["is_deal"])
        self.assertEqual(result["recommendation"], "WAIT")

    @patch("analyzer.get_local_price_history")
    def test_buy_now_from_accumulated_local_history_without_insights(self, mock_local_history):
        """Több napnyi lokális mérés után Google price_insights nélkül is felismeri a valódi áresést."""
        mock_local_history.return_value = [60000, 58000, 48000]
        flight_data = {
            "origin": "BUD",
            "destination": "OTP",
            "departure_date": "2027-07-07",
            "return_date": "2027-07-12",
            "price": 48000,
            "days_left": 120,
            "price_insights": {},
        }
        result = evaluate_price_deal(flight_data)
        self.assertTrue(result["is_deal"])
        self.assertEqual(result["recommendation"], "BUY_NOW")
        self.assertGreaterEqual(result["discount_pct"], 15.0)

    def test_resolve_target_months_far_future_date_range_skipped(self):
        """13 hónappal későbbi DATE_FROM/DATE_TO ne tévessze össze a jövő évi hónapot az ideivel."""
        aug_2026 = datetime(2026, 8, 1)
        self.assertEqual(
            resolve_target_months("ANY", date_from="2027-09-01", date_to="2027-09-15", now=aug_2026),
            [],
        )
        self.assertEqual(
            resolve_target_months("ANY", date_from="2026-10-01", date_to="2026-11-10", now=aug_2026),
            [10, 11],
        )

    def test_ai_cache_isolated_by_airline_and_legacy_db_migrated(self):
        """Régi (2 kulcsos) destination_evaluations tábla automatikus migrációja és légitársaság-izoláció."""
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_db = Path(tmpdir) / "legacy_flights.db"
            conn = sqlite3.connect(temp_db)
            conn.execute("""
                CREATE TABLE destination_evaluations (
                    destination TEXT NOT NULL,
                    travel_month INTEGER NOT NULL,
                    ai_score REAL NOT NULL,
                    ai_summary TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (destination, travel_month)
                )
            """)
            conn.execute(
                "INSERT INTO destination_evaluations (destination, travel_month, ai_score, ai_summary) VALUES (?, ?, ?, ?)",
                ("BCN", 7, 8.0, json.dumps({"score": 8.0, "news_alert": "Legacy OK"})),
            )
            conn.commit()
            conn.close()

            with patch.object(database, "DB_PATH", temp_db):
                database.init_db()
                ai_evaluator.save_evaluation_to_cache(
                    "BCN", 7, {"score": 4.0, "news_alert": "Wizz sztrájk"}, airline_key="WIZZ AIR"
                )
                ai_evaluator.save_evaluation_to_cache(
                    "BCN", 7, {"score": 8.5, "news_alert": "Ryanair zavartalan"}, airline_key="RYANAIR"
                )

                wizz_cached = ai_evaluator.get_cached_evaluation("BCN", 7, "WIZZ AIR")
                ryan_cached = ai_evaluator.get_cached_evaluation("BCN", 7, "RYANAIR")
                legacy_cached = ai_evaluator.get_cached_evaluation("BCN", 7, "")

                self.assertEqual(wizz_cached["score"], 4.0)
                self.assertEqual(ryan_cached["score"], 8.5)
                self.assertEqual(legacy_cached["score"], 8.0)

    def test_ai_configured_models_env_override_and_missing_key_fast_fallback(self):
        with patch.dict(os.environ, {"GEMINI_MODELS": "gemini-custom-1, gemini-custom-2", "GEMINI_API_KEY": ""}, clear=False):
            self.assertEqual(ai_evaluator.get_configured_models(), ["gemini-custom-1", "gemini-custom-2"])
            with tempfile.TemporaryDirectory() as tmpdir:
                with patch.object(database, "DB_PATH", Path(tmpdir) / "ai_test.db"):
                    database.init_db()
                    res = ai_evaluator.evaluate_destination("OTP", "2027-07-07", city_name="Bukarest", airline="Wizz Air")
                    self.assertTrue(res["is_fallback"])
                    self.assertEqual(res["score"], 0.0)

    @patch("ingestion.requests.get")
    def test_ingestion_days_left_calendar_date_and_outbound_schedule(self, mock_get):
        tomorrow_str = (datetime.now(timezone.utc).date() + timedelta(days=1)).strftime("%Y-%m-%d")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "best_flights": [{
                "price": 19900,
                "total_duration": 95,
                "flights": [{
                    "airline": "Wizz Air",
                    "departure_airport": {"time": f"{tomorrow_str} 06:15"},
                    "arrival_airport": {"time": f"{tomorrow_str} 08:50"},
                }],
            }],
            "price_insights": {},
        }
        mock_get.return_value = mock_resp

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(os.environ, {"SERPAPI_KEY": "test-serp-key"}, clear=False):
            with patch.object(database, "DB_PATH", Path(tmpdir) / "ing_test.db"):
                database.init_db()
                flight = ingestion.fetch_flight_price("BUD", "OTP", tomorrow_str)
                self.assertIsNotNone(flight)
                self.assertEqual(flight["days_left"], 1)
                self.assertIn("06:15->08:50", flight["duration_str"])

    def test_visualizer_date_specific_filename_and_current_price(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            with patch.object(database, "DB_PATH", tmp_path / "data" / "vis_test.db"), \
                 patch.object(visualizer, "BASE_DIR", tmp_path):
                database.init_db()
                chart_file = visualizer.generate_price_chart({
                    "origin": "BUD",
                    "destination": "OTP",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "price": 43500,
                    "median_price": 50000,
                    "target_price_huf": 45000,
                    "price_insights": {"price_history": [[1700000000, 52000], [1700086400, 49000]]},
                })
                self.assertTrue(os.path.exists(chart_file))
                self.assertTrue(chart_file.endswith("chart_BUD_OTP_2027-07-07_2027-07-12.png"))

    @patch("notifier.requests.post")
    def test_notifier_links_photo_reply_and_one_way_url(self, mock_post):
        with tempfile.TemporaryDirectory() as tmpdir:
            dummy_chart = Path(tmpdir) / "dummy.png"
            dummy_chart.write_bytes(b"PNGDATA")

            photo_resp = MagicMock()
            photo_resp.status_code = 200
            photo_resp.json.return_value = {"ok": True, "result": {"message_id": 777}}

            text_resp = MagicMock()
            text_resp.status_code = 200

            mock_post.side_effect = [photo_resp, text_resp]

            with patch.dict(os.environ, {"TELEGRAM_TOKEN": "test_token", "TELEGRAM_CHAT_ID": "12345"}, clear=False), \
                 patch("notifier.calculate_total_trip_cost", return_value={
                     "nights": None, "is_same_day": False, "daily_eur": 55,
                     "eur_huf_rate": 400.0, "is_live_fx": True,
                     "stay_cost_eur": None, "stay_cost_huf": None, "total_cost_huf": 18000,
                 }):
                ok = notifier.send_telegram_alert(
                    flight={
                        "origin": "BUD",
                        "destination": "OTP",
                        "city_name": "Bukarest",
                        "departure_date": "2027-07-07",
                        "return_date": "",
                        "price": 18000,
                        "airline": "Wizz Air",
                        "duration_str": "1ó 35p (Odaút: 06:15->08:50, Közvetlen)",
                        "days_left": 100,
                        "chart_path": str(dummy_chart),
                    },
                    analysis={"median_price": 24000, "discount_pct": 25.0, "recommendation": "BUY_NOW", "reason": "Teszt"},
                    ai_review={"score": 8.5, "is_fallback": False, "weather_vibe": "Napos", "news_alert": "OK", "pros": ["Olcsó"], "cons": ["Nincs"], "summary_hu": "Ajánlott."},
                )
                self.assertTrue(ok)
                self.assertEqual(mock_post.call_count, 2)
                sent_payload = mock_post.call_args_list[1].kwargs["json"]
                self.assertEqual(sent_payload["reply_to_message_id"], 777)
                self.assertIn("%20one%20way", sent_payload["text"])
                self.assertIn("Repjegy (egyirányú):", sent_payload["text"])

    def test_generate_flex_date_pairs_extend_shift_and_cutoff(self):
        # Fesztivál 'extend' mód: soha nem vág bele a 07-07 .. 07-12 eseménybe
        extend_pairs = flex_optimizer.generate_flex_date_pairs(
            "2027-07-07", "2027-07-12", flex_mode="extend", flex_days_before=1, flex_days_after=1, today_str="2027-01-01"
        )
        coords = [(d, r) for d, r, _ in extend_pairs]
        self.assertEqual(
            coords,
            [("2027-07-06", "2027-07-12"), ("2027-07-07", "2027-07-13"), ("2027-07-06", "2027-07-13")],
        )

        # 'shift' mód: azonos éjszakaszámmal (5 éj) tolja el az utat ±1 nappal
        shift_pairs = flex_optimizer.generate_flex_date_pairs(
            "2027-07-07", "2027-07-12", flex_mode="shift", flex_days=1, today_str="2027-01-01"
        )
        self.assertEqual(
            [(d, r) for d, r, _ in shift_pairs],
            [("2027-07-06", "2027-07-11"), ("2027-07-08", "2027-07-13")],
        )

        # Múltbeli dátumok kiszűrése (ha holnap indulna, a -1 nap ma van -> ok, a -2 nap tegnap -> kiszűrve)
        cutoff_pairs = flex_optimizer.generate_flex_date_pairs(
            "2027-07-07", "2027-07-12", flex_mode="extend", flex_days_before=2, flex_days_after=0, today_str="2027-07-06"
        )
        self.assertEqual([(d, r) for d, r, _ in cutoff_pairs], [("2027-07-06", "2027-07-12")])

    @patch("fx_rates.get_eur_huf_rate", return_value=(400.0, True))
    @patch("flex_optimizer.fetch_flight_price")
    def test_evaluate_flex_alternatives_net_total_saving_with_extra_night(self, mock_fetch, _mock_fx):
        """
        Alap út (5 éj @ 55 EUR * 400 = 110k + 65k jegy = 175k Ft).
        1 nappal korábbi kiutazás (6 éj = 132k + 34k jegy = 166k Ft) -> +1 éjjel együtt is 9 000 Ft nettó megtakarítás!
        """
        def fake_fetch(origin, destination, departure_date, return_date=None):
            prices = {
                ("2027-07-06", "2027-07-12"): 34000,
                ("2027-07-07", "2027-07-13"): 62000,
                ("2027-07-06", "2027-07-13"): 58000,
            }
            p = prices[(departure_date, return_date)]
            return {
                "origin": origin,
                "destination": destination,
                "departure_date": departure_date,
                "return_date": return_date,
                "price": p,
                "airline": "Wizz Air",
                "duration_str": "1ó 35p",
            }

        mock_fetch.side_effect = fake_fetch

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(database, "DB_PATH", Path(tmpdir) / "flex_test.db"):
                database.init_db()
                item = {
                    "destination": "OTP",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "target_price_huf": 45000,
                    "flex_mode": "extend",
                    "flex_days_before": 1,
                    "flex_days_after": 1,
                    "flex_check_every_n_days": 7,
                    "flex_min_saving_huf": 5000,
                }
                base_flight = {
                    "origin": "BUD",
                    "destination": "OTP",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "price": 65000,
                }
                summary = flex_optimizer.evaluate_flex_alternatives(item, base_flight, origin="BUD")
                self.assertIsNotNone(summary)
                self.assertTrue(summary["is_recommended"])
                self.assertTrue(summary["should_trigger_flex_alert"])
                best = summary["best_alternative"]
                self.assertEqual(best["departure_date"], "2027-07-06")
                self.assertEqual(best["return_date"], "2027-07-12")
                self.assertEqual(best["extra_nights"], 1)
                self.assertEqual(best["flight_saving_huf"], 31000)
                self.assertEqual(best["net_total_saving_huf"], 9000)

    @patch("fx_rates.get_eur_huf_rate", return_value=(400.0, True))
    @patch("flex_optimizer.fetch_flight_price")
    def test_evaluate_flex_alternatives_uses_zero_credit_cache_between_weekly_checks(self, mock_fetch, _mock_fx):
        """Ha 2 napja már mértük az alternatív dátumot (gyakoriság: 7 nap), 0 API hívással lokális cache-ből dolgozik."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(database, "DB_PATH", Path(tmpdir) / "flex_cache.db"):
                database.init_db()
                with database.get_db() as conn:
                    conn.execute("""
                        INSERT INTO price_history
                        (origin, destination, departure_date, return_date, airline, price_huf, days_before_departure, scraped_date)
                        VALUES ('BUD', 'OTP', '2027-07-06', '2027-07-12', 'Wizz Air', 35000, 190, DATE('now', '-2 days'))
                    """)

                item = {
                    "destination": "OTP",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "target_price_huf": 45000,
                    "flex_mode": "extend",
                    "flex_days_before": 1,
                    "flex_days_after": 0,
                    "flex_check_every_n_days": 7,
                    "flex_min_saving_huf": 5000,
                }
                base_flight = {
                    "origin": "BUD",
                    "destination": "OTP",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "price": 65000,
                }
                summary = flex_optimizer.evaluate_flex_alternatives(item, base_flight, origin="BUD")
                mock_fetch.assert_not_called()
                self.assertIsNotNone(summary)
                self.assertTrue(summary["best_alternative"]["is_cached"])
                self.assertEqual(summary["best_alternative"]["cached_days_ago"], 2)
                self.assertFalse(summary["should_trigger_flex_alert"])

    @patch("flex_optimizer.fetch_flight_price")
    def test_evaluate_flex_alternatives_respects_finops_quota_buffer(self, mock_fetch):
        """Ha a fennmaradó havi kvóta a tartalékhatár alatt van, nem indít élő flex API hívást."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(database, "DB_PATH", Path(tmpdir) / "flex_quota.db"), \
                 patch.dict(os.environ, {"MONTHLY_API_LIMIT": "20"}, clear=False):
                database.init_db()
                for _ in range(10):
                    database.log_api_call("google_flights")
                # Maradt 10 kredit, de a tartalék 15 -> élő flex hívás tiltva!
                item = {
                    "destination": "OTP",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "flex_days_before": 1,
                    "flex_days_after": 0,
                    "flex_min_quota_buffer": 15,
                }
                base_flight = {
                    "origin": "BUD",
                    "destination": "OTP",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "price": 60000,
                }
                summary = flex_optimizer.evaluate_flex_alternatives(item, base_flight, origin="BUD")
                mock_fetch.assert_not_called()
                self.assertIsNone(summary)

    @patch("notifier.requests.post")
    def test_notifier_renders_flex_deal_section(self, mock_post):
        text_resp = MagicMock()
        text_resp.status_code = 200
        mock_post.return_value = text_resp

        with patch.dict(os.environ, {"TELEGRAM_TOKEN": "test_token", "TELEGRAM_CHAT_ID": "12345"}, clear=False), \
             patch("notifier.calculate_total_trip_cost", return_value={
                 "nights": 5, "is_same_day": False, "daily_eur": 55,
                 "eur_huf_rate": 400.0, "is_live_fx": True,
                 "stay_cost_eur": 275, "stay_cost_huf": 110000, "total_cost_huf": 175000,
             }):
            ok = notifier.send_telegram_alert(
                flight={
                    "origin": "BUD",
                    "destination": "OTP",
                    "city_name": "Bukarest",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "price": 65000,
                    "airline": "Wizz Air",
                    "duration_str": "1ó 35p",
                    "days_left": 190,
                    "watchlist_name": "Beach, Please! 2027",
                    "watchlist_alert": {"event_type": "FLEX_DEAL", "target_price_huf": 45000},
                    "flex_comparison": {
                        "is_recommended": True,
                        "best_alternative": {
                            "departure_date": "2027-07-06",
                            "return_date": "2027-07-12",
                            "offset_label": "1 nappal korábbi indulás",
                            "price": 34000,
                            "nights": 6,
                            "extra_nights": 1,
                            "total_cost_huf": 166000,
                            "flight_saving_huf": 31000,
                            "net_total_saving_huf": 9000,
                            "is_cached": False,
                            "cached_days_ago": 0,
                        },
                    },
                },
                analysis={"median_price": 65000, "discount_pct": 0.0, "recommendation": "WAIT", "reason": "Teszt"},
                ai_review={"score": 8.5, "is_fallback": False, "weather_vibe": "Napos", "news_alert": "OK", "pros": ["Fesztivál"], "cons": ["Meleg"], "summary_hu": "Szuper."},
                is_targeted=True,
            )
            self.assertTrue(ok)
            sent_html = mock_post.call_args.kwargs["json"]["text"]
            self.assertIn("OKOS DÁTUMCSÚSZTATÁS TALÁLAT", sent_html)
            self.assertIn("Repjegy (oda-vissza):", sent_html)
            self.assertIn("-9 000 Ft összmegtakarítás", sent_html)
            self.assertIn("2027-07-06", sent_html)

    def test_bot_offset_persistence_in_sqlite(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(database, "DB_PATH", Path(tmpdir) / "bot_offset.db"):
                database.init_db()
                self.assertEqual(database.get_bot_offset(), 0)
                database.set_bot_offset(105)
                self.assertEqual(database.get_bot_offset(), 105)
                database.set_bot_offset(106)
                self.assertEqual(database.get_bot_offset(), 106)

    @patch("bot_handler.get_eur_huf_rate", return_value=(402.5, True))
    def test_bot_help_and_quota_commands(self, _mock_fx):
        with tempfile.TemporaryDirectory() as tmpdir:
            wl_file = Path(tmpdir) / "watchlist.json"
            wl_file.write_text(json.dumps([
                {"name": "Teszt", "destination": "OTP", "departure_date": "2099-07-07", "active": True}
            ]), encoding="utf-8")
            with patch.object(database, "DB_PATH", Path(tmpdir) / "bot_quota.db"):
                database.init_db()
                database.log_api_call("google_flights")
                help_txt = bot_handler.dispatch_command("/help", watchlist_path=wl_file)
                self.assertIn("/watchlist", help_txt)
                self.assertIn("/check", help_txt)

                quota_txt = bot_handler.dispatch_command("/quota@MyRadarBot", watchlist_path=wl_file)
                self.assertIn("1 /", quota_txt)
                self.assertIn("1 aktív", quota_txt)
                self.assertIn("402.5 Ft/EUR", quota_txt)

    def test_bot_add_roundtrip_and_oneway_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wl_file = Path(tmpdir) / "watchlist.json"
            wl_file.write_text("[]", encoding="utf-8")

            # Hibás IATA kód
            err1 = bot_handler.dispatch_command("/add INVALID 2099-07-07 2099-07-12 45000", watchlist_path=wl_file)
            self.assertIn("Érvénytelen reptér IATA", err1)

            # Visszaút korábbi az indulásnál
            err2 = bot_handler.dispatch_command("/add OTP 2099-07-12 2099-07-07 45000", watchlist_path=wl_file)
            self.assertIn("nem lehet korábbi", err2)

            # Oda-vissza út sikeres felvétele
            ok1 = bot_handler.dispatch_command("/add OTP 2099-07-07 2099-07-12 45000 Beach Please", watchlist_path=wl_file)
            self.assertIn("Hozzáadva a figyelőlistához (#1)", ok1)

            # Egyirányú út sikeres felvétele '-' jellel
            ok2 = bot_handler.dispatch_command("/add LTN 2099-05-15 - 15000 London Egyirányú", watchlist_path=wl_file)
            self.assertIn("Hozzáadva a figyelőlistához (#2)", ok2)

            saved = json.loads(wl_file.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 2)
            self.assertEqual(saved[0]["destination"], "OTP")
            self.assertEqual(saved[0]["target_price_huf"], 45000)
            self.assertEqual(saved[1]["destination"], "LTN")
            self.assertEqual(saved[1]["return_date"], "")

    def test_bot_watchlist_flex_toggle_and_remove_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wl_file = Path(tmpdir) / "watchlist.json"
            wl_file.write_text(json.dumps([{
                "name": "Milánó Hétvége",
                "origin": "BUD",
                "destination": "BGY",
                "departure_date": "2099-04-10",
                "return_date": "2099-04-12",
                "target_price_huf": 25000,
                "active": True,
            }]), encoding="utf-8")

            with patch.object(database, "DB_PATH", Path(tmpdir) / "bot_wl.db"):
                database.init_db()
                with database.get_db() as conn:
                    conn.execute("""
                        INSERT INTO price_history
                        (origin, destination, departure_date, return_date, airline, price_huf, days_before_departure, scraped_date)
                        VALUES ('BUD', 'BGY', '2099-04-10', '2099-04-12', 'Ryanair', 21900, 100, DATE('now'))
                    """)

                wl_txt = bot_handler.dispatch_command("/watchlist", watchlist_path=wl_file)
                self.assertIn("Milánó Hétvége", wl_txt)
                self.assertIn("21 900 Ft", wl_txt)

                flex_txt = bot_handler.dispatch_command("/flex 1 1 2 shift", watchlist_path=wl_file)
                self.assertIn("-1 / +2 nap", flex_txt)

                toggle_txt = bot_handler.dispatch_command("/toggle 1", watchlist_path=wl_file)
                self.assertIn("SZÜNETELTETVE", toggle_txt)
                self.assertFalse(json.loads(wl_file.read_text(encoding="utf-8"))[0]["active"])

                rm_txt = bot_handler.dispatch_command("/remove 1", watchlist_path=wl_file)
                self.assertIn("Törölve", rm_txt)
                self.assertEqual(json.loads(wl_file.read_text(encoding="utf-8")), [])

    @patch("bot_handler.send_telegram_alert", return_value=True)
    @patch("bot_handler.generate_price_chart", return_value="")
    @patch("bot_handler.evaluate_destination", return_value={"score": 8.0, "is_fallback": False})
    @patch("bot_handler.fetch_flight_price")
    @patch("bot_handler.send_bot_text", return_value=True)
    def test_bot_check_by_watchlist_index_and_direct_route(self, _mock_txt, mock_fetch, _mock_ai, _mock_chart, mock_alert):
        mock_fetch.return_value = {
            "origin": "BUD",
            "destination": "BGY",
            "departure_date": "2099-03-15",
            "return_date": "2099-03-17",
            "price": 19500,
            "airline": "Ryanair",
            "duration_str": "1ó 35p",
            "days_left": 90,
            "price_insights": {},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            wl_file = Path(tmpdir) / "watchlist.json"
            wl_file.write_text(json.dumps([{
                "name": "Milánó Teszt",
                "origin": "BUD",
                "destination": "BGY",
                "city_name": "Milánó",
                "departure_date": "2099-03-15",
                "return_date": "2099-03-17",
                "target_price_huf": 25000,
                "active": True,
            }]), encoding="utf-8")
            with patch.object(database, "DB_PATH", Path(tmpdir) / "bot_chk.db"):
                database.init_db()
                res1 = bot_handler.dispatch_command("/check 1", chat_id="111", token="tok", watchlist_path=wl_file)
                self.assertIsNone(res1)
                self.assertEqual(mock_alert.call_count, 1)
                self.assertEqual(mock_alert.call_args.kwargs["chat_id"], "111")
                self.assertEqual(mock_alert.call_args.kwargs["token"], "tok")

                res2 = bot_handler.dispatch_command("/check BGY 2099-03-15 2099-03-17 Milánó", chat_id="222", token="tok2", watchlist_path=wl_file)
                self.assertIsNone(res2)
                self.assertEqual(mock_alert.call_count, 2)
                self.assertEqual(mock_alert.call_args.kwargs["chat_id"], "222")
                self.assertEqual(mock_alert.call_args.kwargs["token"], "tok2")

    def test_bot_check_blocked_by_finops_quota_guard(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wl_file = Path(tmpdir) / "watchlist.json"
            wl_file.write_text("[]", encoding="utf-8")
            with patch.object(database, "DB_PATH", Path(tmpdir) / "bot_qblock.db"), \
                 patch.dict(os.environ, {"MONTHLY_API_LIMIT": "1"}, clear=False):
                database.init_db()
                database.log_api_call("google_flights")
                res = bot_handler.dispatch_command("/check BGY 2099-03-15", watchlist_path=wl_file)
                self.assertIn("FinOps Kvóta Vészfék", res)

    @patch("bot_handler.send_bot_text", return_value=True)
    @patch("bot_handler.requests.get")
    def test_bot_process_pending_updates_rejects_unauthorized_chat_id(self, mock_get, mock_send):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "ok": True,
            "result": [
                {"update_id": 500, "message": {"chat": {"id": 999999}, "text": "/remove 1"}},
                {"update_id": 501, "message": {"chat": {"id": 12345}, "text": "/help"}},
            ],
        }
        mock_get.return_value = mock_resp

        with tempfile.TemporaryDirectory() as tmpdir:
            wl_file = Path(tmpdir) / "watchlist.json"
            wl_file.write_text(json.dumps([
                {"name": "Védett Út", "destination": "OTP", "departure_date": "2099-07-07", "active": True}
            ]), encoding="utf-8")
            with patch.object(database, "DB_PATH", Path(tmpdir) / "bot_sec.db"):
                database.init_db()
                count = bot_handler.process_pending_updates(
                    poll_timeout=0,
                    token="tok",
                    allowed_chat_id="12345",
                    watchlist_path=wl_file,
                )
                self.assertEqual(count, 1)
                self.assertEqual(database.get_bot_offset(), 502)
                # Az idegen (999999) /remove 1 parancsa NEM törölhette a watchlist tételt!
                self.assertEqual(len(json.loads(wl_file.read_text(encoding="utf-8"))), 1)
                self.assertEqual(mock_send.call_count, 1)

    def test_generate_flex_date_pairs_both_mode_includes_later_arrival_and_earlier_return(self):
        """A 'both' alapértelmezett mód mind a 8 db ±1 napos kombinációt előállítja (későbbi indulás, korábbi hazaút is)."""
        pairs = flex_optimizer.generate_flex_date_pairs(
            "2027-07-07", "2027-07-12", flex_days_before=1, flex_days_after=1, today_str="2027-01-01"
        )
        coords = {(d, r) for d, r, _ in pairs}
        self.assertEqual(len(pairs), 8)
        # 1 nappal későbbi lemenetel és 1 nappal korábbi hazajövetel is benne van
        self.assertIn(("2027-07-08", "2027-07-12"), coords)
        self.assertIn(("2027-07-07", "2027-07-11"), coords)
        self.assertIn(("2027-07-08", "2027-07-11"), coords)
        self.assertIn(("2027-07-06", "2027-07-12"), coords)

    @patch("fx_rates.get_eur_huf_rate", return_value=(400.0, True))
    @patch("flex_optimizer.fetch_flight_price")
    def test_evaluate_flex_shorter_trip_cheaper_flight_and_vacation(self, mock_fetch, _mock_fx):
        """
        Ha 1 nappal később megyünk le (07-08 -> 07-12, 4 éj) és a repjegy is olcsóbb (45k vs 65k = -20k),
        akkor a teljes nyaralás -20k (jegy) + -22k (-1 éj) = -42 000 Ft-tal olcsóbb, és ez nyer!
        """
        def fake_fetch(origin, destination, departure_date, return_date=None):
            price = 45000 if (departure_date, return_date) == ("2027-07-08", "2027-07-12") else 64000
            return {
                "origin": origin,
                "destination": destination,
                "departure_date": departure_date,
                "return_date": return_date,
                "price": price,
                "airline": "Wizz Air",
                "duration_str": "1ó 35p",
            }

        mock_fetch.side_effect = fake_fetch

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(database, "DB_PATH", Path(tmpdir) / "flex_short.db"):
                database.init_db()
                item = {
                    "destination": "OTP",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "target_price_huf": 45000,
                    "flex_mode": "both",
                    "flex_days_before": 1,
                    "flex_days_after": 1,
                    "flex_min_saving_huf": 5000,
                }
                base_flight = {
                    "origin": "BUD",
                    "destination": "OTP",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "price": 65000,
                }
                summary = flex_optimizer.evaluate_flex_alternatives(item, base_flight, origin="BUD")
                self.assertIsNotNone(summary)
                self.assertTrue(summary["is_recommended"])
                best = summary["best_alternative"]
                self.assertEqual((best["departure_date"], best["return_date"]), ("2027-07-08", "2027-07-12"))
                self.assertEqual(best["extra_nights"], -1)
                self.assertEqual(best["flight_saving_huf"], 20000)
                self.assertEqual(best["net_total_saving_huf"], 42000)

    @patch("fx_rates.get_eur_huf_rate", return_value=(400.0, True))
    @patch("flex_optimizer.fetch_flight_price")
    def test_evaluate_flex_shorter_trip_not_falsely_recommended_when_flight_not_cheaper(self, mock_fetch, _mock_fx):
        """Ha a rövidebb út repjegye NEM olcsóbb (pl. 66k vs 65k), nem riaszthat tévesen csak a kevesebb éjszaka miatt."""
        mock_fetch.side_effect = lambda origin, destination, departure_date, return_date=None: {
            "origin": origin,
            "destination": destination,
            "departure_date": departure_date,
            "return_date": return_date,
            "price": 66000,
            "airline": "Wizz Air",
            "duration_str": "1ó 35p",
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(database, "DB_PATH", Path(tmpdir) / "flex_nofalse.db"):
                database.init_db()
                item = {
                    "destination": "OTP",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "target_price_huf": 45000,
                    "flex_mode": "both",
                    "flex_days_before": 1,
                    "flex_days_after": 1,
                    "flex_min_saving_huf": 5000,
                }
                base_flight = {
                    "origin": "BUD",
                    "destination": "OTP",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "price": 65000,
                }
                summary = flex_optimizer.evaluate_flex_alternatives(item, base_flight, origin="BUD")
                self.assertIsNotNone(summary)
                self.assertFalse(summary["is_recommended"])
                self.assertFalse(summary["should_trigger_flex_alert"])

    @patch("main.record_alert_sent")
    @patch("main.send_telegram_alert", return_value=True)
    @patch("main.generate_price_chart", return_value="")
    @patch("main.should_send_alert", return_value=True)
    @patch("main.evaluate_destination")
    @patch("main.evaluate_price_deal")
    def test_allow_ai_fallback_alerts_does_not_bypass_min_ai_score(
        self, mock_deal, mock_ai, _mock_spam, _mock_chart, mock_send, _mock_rec
    ):
        mock_deal.return_value = {
            "is_deal": True,
            "recommendation": "BUY_NOW",
            "median_price": 40000,
            "discount_pct": 50.0,
            "reason": "Teszt",
        }
        flight = {
            "origin": "BUD",
            "destination": "BCN",
            "city_name": "Barcelona",
            "departure_date": "2027-05-10",
            "return_date": "2027-05-14",
            "price": 20000,
            "airline": "Wizz Air",
        }

        with patch.dict(os.environ, {"ALLOW_AI_FALLBACK_ALERTS": "true"}, clear=False):
            # Valódi, de alacsony AI pontszám (pl. sztrájk) -> NEM mehet ki riasztás
            mock_ai.return_value = {"score": 3.0, "is_fallback": False, "news_alert": "Sztrájk"}
            ranked = []
            process_verified_flights([dict(flight)], ranked, is_targeted=False)
            self.assertEqual(mock_send.call_count, 0)
            self.assertEqual(len(ranked), 1)

            # Tényleges AI fallback -> ALLOW_AI_FALLBACK_ALERTS=true mellett kimehet
            mock_ai.return_value = {"score": 0.0, "is_fallback": True, "news_alert": "AI hiba"}
            process_verified_flights([dict(flight)], [], is_targeted=False)
            self.assertEqual(mock_send.call_count, 1)

            # Valódi, magas AI pontszám (>= 7.0) -> továbbra is rendben kimegy
            mock_ai.return_value = {"score": 8.0, "is_fallback": False, "news_alert": "Minden rendben"}
            process_verified_flights([dict(flight)], [], is_targeted=False)
            self.assertEqual(mock_send.call_count, 2)

    def test_resolve_target_months_invalid_period_returns_empty(self):
        march_now = datetime(2027, 3, 10)
        self.assertEqual(resolve_target_months("SUMMR", now=march_now), [])
        self.assertEqual(resolve_target_months("13", now=march_now), [])
        self.assertEqual(resolve_target_months("6,13", now=march_now), [])
        self.assertEqual(resolve_target_months("JUNIUS,JULIS", now=march_now), [])
        self.assertEqual(resolve_target_months(",,,", now=march_now), [])
        self.assertEqual(resolve_target_months("", now=march_now), [0])
        self.assertEqual(resolve_target_months("   ", now=march_now), [0])

    @patch("ingestion.requests.get")
    @patch("explorer.requests.get")
    def test_invalid_json_on_http_200_does_not_crash_or_log_quota(self, mock_exp_get, mock_ing_get):
        bad_resp = MagicMock()
        bad_resp.status_code = 200
        bad_resp.raise_for_status.return_value = None
        bad_resp.json.side_effect = ValueError("Invalid JSON")
        mock_exp_get.return_value = bad_resp
        mock_ing_get.return_value = bad_resp

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(os.environ, {"SERPAPI_KEY": "test-serp-key"}, clear=False):
            with patch.object(database, "DB_PATH", Path(tmpdir) / "bad_json.db"):
                database.init_db()
                self.assertEqual(explorer.discover_cheapest_destinations("BUD", "ITALY"), [])
                self.assertIsNone(ingestion.fetch_flight_price("BUD", "BGY", "2027-05-10"))
                self.assertEqual(ingestion._fetch_return_leg_schedule({"engine": "google_flights"}, "tok"), "")
                self.assertEqual(database.get_monthly_api_usage(), 0)

    def test_radar_workflow_has_concurrency_guard(self):
        wf_text = (ROOT_DIR / ".github" / "workflows" / "radar.yml").read_text(encoding="utf-8")
        self.assertIn("\nconcurrency:\n  group: flight-deal-radar\n  cancel-in-progress: false\n", wf_text)

    def test_corrupt_watchlist_not_overwritten_and_atomic_save_leaves_no_tmp(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            wl_file = tmp_path / "watchlist.json"
            corrupt_raw = '[{"name": "Meglévő fontos út", "destination": "OTP",]'
            wl_file.write_text(corrupt_raw, encoding="utf-8")

            with self.assertRaises(bot_handler.WatchlistFileError):
                bot_handler._load_all_watchlist_items(wl_file)

            reply = bot_handler.dispatch_command(
                "/add BGY 2099-04-10 2099-04-12 25000 Milánó",
                watchlist_path=wl_file,
            )
            self.assertIn("Hibás watchlist.json", reply)
            self.assertEqual(wl_file.read_text(encoding="utf-8"), corrupt_raw)

            valid_file = tmp_path / "valid_watchlist.json"
            bot_handler._save_all_watchlist_items([{"destination": "BGY", "active": True}], valid_file)
            self.assertEqual(json.loads(valid_file.read_text(encoding="utf-8"))[0]["destination"], "BGY")
            self.assertEqual(list(tmp_path.glob("*.tmp")), [])

            # Egy nem-watchlist eredetű OSError (pl. grafikon mentésnél) nem állíthatja, hogy a watchlist.json hibás
            with patch("bot_handler.execute_live_check", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    bot_handler.dispatch_command("/check BGY 2099-04-10", watchlist_path=valid_file)

    @patch("bot_handler.send_bot_text", return_value=True)
    @patch("bot_handler.requests.get")
    def test_unicode_digits_and_dispatch_exception_do_not_stop_polling(self, mock_get, mock_send):
        with tempfile.TemporaryDirectory() as tmpdir:
            wl_file = Path(tmpdir) / "watchlist.json"
            wl_file.write_text("[]", encoding="utf-8")

            for bad_cmd in (
                "/toggle ²",
                "/remove ²",
                "/flex 1 ² 1",
                "/add OTP 2099-07-07 2099-07-12 ²",
                "/add OTP 2099-07-07 ²",
                "/check ²",
            ):
                reply = bot_handler.dispatch_command(bad_cmd, watchlist_path=wl_file)
                self.assertTrue(reply.startswith("⚠️"), msg=bad_cmd)

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                "ok": True,
                "result": [
                    {"update_id": 10, "message": {"chat": {"id": 12345}, "text": "/boom"}},
                    {"update_id": 11, "message": {"chat": {"id": 12345}, "text": "/help"}},
                ],
            }
            mock_get.return_value = mock_resp

            with patch.object(database, "DB_PATH", Path(tmpdir) / "poll_exc.db"), \
                 patch("bot_handler.dispatch_command", side_effect=[RuntimeError("teszt hiba"), "Súgó OK"]):
                database.init_db()
                processed = bot_handler.process_pending_updates(
                    poll_timeout=0,
                    token="tok",
                    allowed_chat_id="12345",
                    watchlist_path=wl_file,
                )
                self.assertEqual(processed, 1)
                self.assertEqual(database.get_bot_offset(), 12)
                self.assertEqual(mock_send.call_count, 2)
                self.assertIn("Váratlan hiba", mock_send.call_args_list[0].args[0])
                self.assertEqual(mock_send.call_args_list[1].args[0], "Súgó OK")

    @patch("fx_rates.requests.get")
    @patch("fx_rates.time.monotonic")
    def test_fx_rate_cache_refreshes_after_ttl(self, mock_mono, mock_get):
        resp1 = MagicMock(status_code=200)
        resp1.json.return_value = {"rates": {"HUF": 401.0}}
        resp2 = MagicMock(status_code=200)
        resp2.json.return_value = {"rates": {"HUF": 412.5}}
        mock_get.side_effect = [resp1, resp2, fx_rates.requests.RequestException("timeout")]

        orig_rate, orig_at = fx_rates._cached_eur_huf, fx_rates._cached_eur_huf_at
        try:
            fx_rates._cached_eur_huf = None
            fx_rates._cached_eur_huf_at = None

            mock_mono.return_value = 1000.0
            self.assertEqual(fx_rates.get_eur_huf_rate(), (401.0, True))
            self.assertEqual(mock_get.call_count, 1)

            # TTL-en belül (1 óra múlva) cache-ből szolgál ki
            mock_mono.return_value = 1000.0 + 3600.0
            self.assertEqual(fx_rates.get_eur_huf_rate(), (401.0, True))
            self.assertEqual(mock_get.call_count, 1)

            # TTL lejárta után (>6 óra) újrakéri az árfolyamot
            mock_mono.return_value = 1000.0 + fx_rates.FX_CACHE_TTL_SECONDS + 1.0
            self.assertEqual(fx_rates.get_eur_huf_rate(), (412.5, True))
            self.assertEqual(mock_get.call_count, 2)

            # Átmeneti API hiba esetén a legutóbbi valós árfolyamot tartja meg (is_live=False)
            mock_mono.return_value = 1000.0 + 2 * fx_rates.FX_CACHE_TTL_SECONDS + 2.0
            self.assertEqual(fx_rates.get_eur_huf_rate(), (412.5, False))
            self.assertEqual(mock_get.call_count, 3)
        finally:
            fx_rates._cached_eur_huf, fx_rates._cached_eur_huf_at = orig_rate, orig_at

    def test_flex_help_and_watchlist_labels_distinguish_both_and_shift(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wl_file = Path(tmpdir) / "watchlist.json"
            wl_file.write_text(json.dumps([
                {
                    "name": "Both Út",
                    "destination": "OTP",
                    "departure_date": "2099-07-07",
                    "return_date": "2099-07-12",
                    "target_price_huf": 45000,
                    "flex_mode": "both",
                    "flex_days_before": 1,
                    "flex_days_after": 2,
                    "active": True,
                },
                {
                    "name": "Shift Út",
                    "destination": "BGY",
                    "departure_date": "2099-08-10",
                    "return_date": "2099-08-14",
                    "target_price_huf": 30000,
                    "flex_mode": "shift",
                    "flex_days_before": 1,
                    "flex_days_after": 2,
                    "active": True,
                },
                {
                    "name": "Egyirányú Út",
                    "destination": "LTN",
                    "departure_date": "2099-05-15",
                    "return_date": "",
                    "target_price_huf": 15000,
                    "active": True,
                },
            ]), encoding="utf-8")
            with patch.object(database, "DB_PATH", Path(tmpdir) / "flex_lbl.db"):
                database.init_db()
                usage = bot_handler.dispatch_command("/flex", watchlist_path=wl_file)
                self.assertIn("indulás <b>±N1</b>", usage)
                self.assertIn("eltolása <b>-N1 / +N2</b>", usage)

                oneway_flex = bot_handler.dispatch_command("/flex 3 1 2", watchlist_path=wl_file)
                self.assertIn("indulás -1 / +2 nap (egyirányú)", oneway_flex)
                self.assertNotIn("hazaút", oneway_flex)

                wl_txt = bot_handler.dispatch_command("/watchlist", watchlist_path=wl_file)
                self.assertIn("indulás ±1, vissza ±2 nap (both)", wl_txt)
                self.assertIn("eltolás -1 / +2 nap (shift)", wl_txt)
                self.assertIn("indulás -1 / +2 nap (egyirányú)", wl_txt)

    @patch("bot_handler.fetch_flight_price")
    def test_bot_check_rejects_past_departure_dates_without_api_call(self, mock_fetch):
        with tempfile.TemporaryDirectory() as tmpdir:
            wl_file = Path(tmpdir) / "watchlist.json"
            wl_file.write_text(json.dumps([{
                "name": "Lejárt Út",
                "destination": "BGY",
                "departure_date": "2020-03-15",
                "return_date": "2020-03-17",
                "target_price_huf": 25000,
                "active": True,
            }]), encoding="utf-8")

            r_direct = bot_handler.dispatch_command("/check BGY 2020-03-15", watchlist_path=wl_file)
            r_index = bot_handler.dispatch_command("/check 1", watchlist_path=wl_file)
            self.assertIn("múltbeli indulási dátum", r_direct)
            self.assertIn("múltbeli indulási dátum", r_index)
            mock_fetch.assert_not_called()

    @patch("ai_evaluator.time.sleep")
    @patch("ai_evaluator.fetch_destination_news", return_value=["Calm weather"])
    @patch("ai_evaluator.genai.Client")
    def test_ai_evaluator_validates_gemini_json_with_pydantic_schema(self, mock_client_cls, _mock_news, _mock_sleep):
        bad_schema_resp = MagicMock(text='{"score": 8.0}')  # hiányzó kötelező mezők
        valid_resp = MagicMock(text=json.dumps({
            "score": 8.5,
            "weather_vibe": "Napos, kellemes tavasz",
            "news_alert": "Minden nyugodt.",
            "pros": ["Olcsó", "Jó idő"],
            "cons": ["Hétvégi tömeg"],
            "summary_hu": "Kiváló ár-érték arányú út. Érdemes foglalni.",
        }))

        mock_generate = mock_client_cls.return_value.models.generate_content
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(database, "DB_PATH", Path(tmpdir) / "ai_pydantic.db"), \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GEMINI_MODELS": "m1,m2"}, clear=False):
            database.init_db()

            # 1. eset: m1 hiányos JSON-t ad -> Pydantic elutasítja, m2 érvényes választ ad
            mock_generate.side_effect = [bad_schema_resp, valid_resp]
            res = ai_evaluator.evaluate_destination("BCN", "2027-05-10", city_name="Barcelona", airline="Wizz Air")
            self.assertFalse(res["is_fallback"])
            self.assertEqual(res["score"], 8.5)
            self.assertEqual(mock_generate.call_count, 2)

            # 2. eset: minden modell érvénytelen sémájú (vagy 1..10 tartományon kívüli / NaN) JSON-t ad -> fallback, nincs hibás cache
            out_of_range_resp = MagicMock(text=json.dumps({
                "score": 85.0,
                "weather_vibe": "Napos",
                "news_alert": "OK",
                "pros": ["Olcsó"],
                "cons": ["Nincs"],
                "summary_hu": "Teszt.",
            }))
            nan_resp = MagicMock(text=json.dumps({
                "score": "NaN",
                "weather_vibe": "Napos",
                "news_alert": "OK",
                "pros": ["Olcsó"],
                "cons": ["Nincs"],
                "summary_hu": "Teszt.",
            }))
            mock_generate.reset_mock()
            mock_generate.side_effect = [out_of_range_resp, nan_resp]
            fallback = ai_evaluator.evaluate_destination("MAD", "2027-05-10", city_name="Madrid", airline="Ryanair")
            self.assertTrue(fallback["is_fallback"])
            self.assertEqual(fallback["score"], 0.0)
            self.assertIsNone(ai_evaluator.get_cached_evaluation("MAD", 5, "RYANAIR"))

    @patch("explorer.fetch_flight_price")
    def test_deep_check_same_day_empty_hub_list_returns_empty(self, mock_fetch):
        non_hub_candidates = [
            {
                "origin": "BUD",
                "destination": "JTR",
                "city_name": "Szantorini",
                "departure_date": "2027-06-10",
                "return_date": "2027-06-15",
                "explore_price": 22000,
            },
            {
                "origin": "BUD",
                "destination": "CFU",
                "city_name": "Korfu",
                "departure_date": "2027-06-12",
                "return_date": "2027-06-17",
                "explore_price": 19000,
            },
        ]
        result = explorer.deep_check_top_candidates(non_hub_candidates, top_n=2, custom_stay_days=0)
        self.assertEqual(result, [])
        mock_fetch.assert_not_called()

        # Egyirányú Explore találatnál (return_date=None, custom_stay_days=None) nem írja felül None-ra az "" értéket
        mock_fetch.return_value = {
            "origin": "BUD",
            "destination": "JTR",
            "departure_date": "2027-06-10",
            "return_date": "",
            "price": 21500,
        }
        one_way = [{**non_hub_candidates[0], "return_date": None}]
        verified = explorer.deep_check_top_candidates(one_way, top_n=1, custom_stay_days=None)
        self.assertEqual(verified[0]["return_date"], "")

    def test_visualizer_normalizes_none_return_date_and_closes_figure_on_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            with patch.object(database, "DB_PATH", tmp_path / "data" / "vis_none.db"), \
                 patch.object(visualizer, "BASE_DIR", tmp_path):
                database.init_db()
                with database.get_db() as conn:
                    conn.execute("""
                        INSERT INTO price_history
                        (origin, destination, departure_date, return_date, airline, price_huf, days_before_departure, scraped_date, scraped_at)
                        VALUES ('BUD', 'LTN', '2027-05-15', '', 'Wizz Air', 19000, 120, '2026-12-20', '2026-12-20 10:00:00')
                    """)

                flight_payload = {
                    "origin": "BUD",
                    "destination": "LTN",
                    "departure_date": "2027-05-15",
                    "return_date": None,
                    "price": 15000,
                    "price_insights": {},
                }
                series = visualizer.prepare_price_series(flight_payload)
                self.assertEqual([p[1] for p in series], [19000, 15000])

                chart_file = visualizer.generate_price_chart(flight_payload)
                self.assertTrue(os.path.exists(chart_file))
                self.assertTrue(chart_file.endswith("chart_BUD_LTN_2027-05-15.png"))
                self.assertEqual(visualizer.plt.get_fignums(), [])

                # Hiba esetén is garantáltan lefut a plt.close(), nem marad nyitott ábra a memóriában
                visualizer.plt.close("all")
                with patch("visualizer.plt.savefig", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        visualizer.generate_price_chart(flight_payload)
                self.assertEqual(visualizer.plt.get_fignums(), [])

    @patch("news_radar.requests.get")
    def test_news_radar_rss_query_groups_or_terms_in_parentheses(self, mock_get):
        rss_resp = MagicMock(
            status_code=200,
            content=b"<rss><channel><item><title>Test Headline</title></item></channel></rss>",
        )
        mock_get.return_value = rss_resp

        headlines = news_radar.fetch_destination_news("Palma de Mallorca", "Ismeretlen")
        self.assertEqual(headlines, ["Test Headline"])
        first_url = mock_get.call_args.args[0]
        decoded_first = urllib.parse.unquote(first_url)
        self.assertIn('q="Palma de Mallorca" (travel OR flights OR weather OR strike)+when:14d', decoded_first)

        news_radar.fetch_destination_news('Barcelona "El Prat"', 'Wizz "Air"')
        second_url = mock_get.call_args.args[0]
        decoded_second = urllib.parse.unquote(second_url)
        self.assertIn('q="Barcelona El Prat" (travel OR flights OR weather OR strike OR "Wizz Air")+when:14d', decoded_second)

        mock_get.reset_mock()
        self.assertEqual(news_radar.fetch_destination_news('  ""  ', "Wizz Air"), [])
        mock_get.assert_not_called()

    def test_visualizer_stdlib_series_merges_deduplicates_and_sorts_utc(self):
        self.assertNotIn("pd", vars(visualizer))
        reqs = (ROOT_DIR / "requirements.txt").read_text(encoding="utf-8").lower()
        self.assertNotIn("pandas", reqs)

        t_mid = 1700086400  # 2023-11-15 22:13:20 UTC
        t_late = 1700172800  # 2023-11-16 22:13:20 UTC
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            with patch.object(database, "DB_PATH", tmp_path / "data" / "vis_series.db"):
                database.init_db()
                with database.get_db() as conn:
                    # Korábbi mérés + t_mid-del azonos másodpercű lokális mérés (deduplikáció)
                    conn.execute("""
                        INSERT INTO price_history
                        (origin, destination, departure_date, return_date, airline, price_huf, days_before_departure, scraped_date, scraped_at)
                        VALUES
                        ('BUD', 'BCN', '2027-05-10', '2027-05-14', 'Wizz Air', 31000, 100, '2023-11-14', '2023-11-14 08:00:00'),
                        ('BUD', 'BCN', '2027-05-10', '2027-05-14', 'Wizz Air', 27500, 99, '2023-11-15', '2023-11-15 22:13:20')
                    """)

                points = visualizer.prepare_price_series({
                    "origin": "BUD",
                    "destination": "BCN",
                    "departure_date": "2027-05-10",
                    "return_date": "2027-05-14",
                    "price": 24000,
                    "price_insights": {
                        "price_history": [
                            [t_late, 26000],
                            [t_mid, 29000],
                        ]
                    },
                })
                self.assertEqual([p[1] for p in points], [31000, 27500, 26000, 24000])
                self.assertEqual([p[0] for p in points], sorted(p[0] for p in points))
                self.assertTrue(all(p[0].tzinfo == timezone.utc for p in points))

                # Jövőbeli / azonos másodpercű utolsó mérés esetén sem írja felül az előző pontot
                with database.get_db() as conn:
                    conn.execute("""
                        INSERT INTO price_history
                        (origin, destination, departure_date, return_date, airline, price_huf, days_before_departure, scraped_date, scraped_at)
                        VALUES ('BUD', 'BCN', '2027-05-10', '2027-05-14', 'Wizz Air', 25000, 10, '2099-01-01', '2099-01-01 12:00:00')
                    """)
                skew_points = visualizer.prepare_price_series({
                    "origin": "BUD",
                    "destination": "BCN",
                    "departure_date": "2027-05-10",
                    "return_date": "2027-05-14",
                    "price": 22000,
                    "price_insights": {},
                })
                self.assertEqual([p[1] for p in skew_points][-2:], [25000, 22000])

    @patch("notifier.requests.post")
    def test_notifier_custom_chat_id_and_token_override_and_shared_helpers(self, mock_post):
        photo_resp = MagicMock(status_code=200)
        photo_resp.json.return_value = {"ok": True, "result": {"message_id": 42}}
        text_resp = MagicMock(status_code=200)
        mock_post.side_effect = [photo_resp, text_resp]

        with tempfile.TemporaryDirectory() as tmpdir:
            chart = Path(tmpdir) / "c.png"
            chart.write_bytes(b"PNG")
            with patch.dict(os.environ, {"TELEGRAM_TOKEN": "default_tok", "TELEGRAM_CHAT_ID": "000"}, clear=False), \
                 patch("notifier.calculate_total_trip_cost", return_value={
                     "nights": None, "is_same_day": False, "daily_eur": 75,
                     "eur_huf_rate": 400.0, "is_live_fx": True,
                     "stay_cost_eur": None, "stay_cost_huf": None, "total_cost_huf": 15000,
                 }):
                ok = notifier.send_telegram_alert(
                    flight={
                        "origin": "BUD",
                        "destination": "LTN",
                        "city_name": "London",
                        "departure_date": "2027-05-15",
                        "return_date": "",
                        "price": 15000,
                        "airline": "Wizz Air",
                        "duration_str": "2ó 35p",
                        "days_left": 80,
                        "chart_path": str(chart),
                    },
                    analysis={"median_price": 20000, "discount_pct": 25.0, "recommendation": "BUY_NOW", "reason": "Teszt"},
                    ai_review={"score": 8.0, "is_fallback": False, "weather_vibe": "Jó", "news_alert": "OK", "pros": ["A"], "cons": ["B"], "summary_hu": "OK."},
                    is_targeted=True,
                    chat_id="override_chat_99",
                    token="override_tok_abc",
                )
                self.assertTrue(ok)
                self.assertEqual(mock_post.call_count, 2)
                self.assertIn("botoverride_tok_abc/sendPhoto", mock_post.call_args_list[0].args[0])
                self.assertEqual(mock_post.call_args_list[0].kwargs["data"]["chat_id"], "override_chat_99")
                self.assertIn("botoverride_tok_abc/sendMessage", mock_post.call_args_list[1].args[0])
                self.assertEqual(mock_post.call_args_list[1].kwargs["json"]["chat_id"], "override_chat_99")

        self.assertTrue(database.is_valid_date("2027-07-07"))
        self.assertFalse(database.is_valid_date("2027-7-7"))
        self.assertFalse(database.is_valid_date("2027-02-30"))
        self.assertFalse(database.is_valid_date(None))

        deduped = explorer.deduplicate_by_airport([
            {"destination": "BGY", "explore_price": 24000},
            {"destination": "OTP", "explore_price": 19000},
            {"destination": "BGY", "explore_price": 16000},
        ])
        self.assertEqual(deduped, [
            {"destination": "BGY", "explore_price": 16000},
            {"destination": "OTP", "explore_price": 19000},
        ])

    def test_day2_local_price_history_excludes_today_and_detects_deal(self):
        today_utc = datetime.now(timezone.utc).date()
        yesterday_str = (today_utc - timedelta(days=1)).isoformat()
        today_str = today_utc.isoformat()

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(database, "DB_PATH", Path(tmpdir) / "day2.db"):
                database.init_db()
                flight_data = {
                    "origin": "BUD",
                    "destination": "OTP",
                    "departure_date": "2027-07-07",
                    "return_date": "2027-07-12",
                    "price": 45500,
                    "days_left": 120,
                    "price_insights": {},
                }

                # 1. nap: csak a mai mérés van a DB-ben -> nincs korábbi bázis -> WAIT
                ingestion.save_price("BUD", "OTP", "2027-07-07", "2027-07-12", "Wizz Air", 45500, 120)
                day1 = evaluate_price_deal(flight_data)
                self.assertFalse(day1["is_deal"])
                self.assertEqual(day1["recommendation"], "WAIT")

                # 2. nap: tegnapi 50 000 Ft mellé mentett mai 45 500 Ft (-9%) -> valódi BUY_NOW
                with database.get_db() as conn:
                    conn.execute("""
                        INSERT INTO price_history
                        (origin, destination, departure_date, return_date, airline, price_huf, days_before_departure, scraped_date)
                        VALUES ('BUD', 'OTP', '2027-07-07', '2027-07-12', 'Wizz Air', 50000, 121, ?)
                    """, (yesterday_str,))
                    conn.execute("""
                        UPDATE price_history SET scraped_date = ? WHERE price_huf = 45500
                    """, (today_str,))

                day2 = evaluate_price_deal(flight_data)
                self.assertTrue(day2["is_deal"])
                self.assertEqual(day2["recommendation"], "BUY_NOW")
                self.assertEqual(day2["median_price"], 50000)
                self.assertEqual(day2["discount_pct"], 9.0)

    @patch("bot_handler.send_bot_text", return_value=True)
    @patch("bot_handler.fetch_flight_price", return_value=None)
    def test_watchlist_null_return_date_and_non_list_root(self, mock_fetch, _mock_txt):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            wl_null = tmp_path / "wl_null.json"
            wl_null.write_text(json.dumps([{
                "name": "London Null",
                "origin": "BUD",
                "destination": "LTN",
                "departure_date": "2099-05-15",
                "return_date": None,
                "target_price_huf": 15000,
                "active": True,
            }]), encoding="utf-8")

            with patch.object(database, "DB_PATH", tmp_path / "wl_null.db"):
                database.init_db()
                wl_txt = bot_handler.dispatch_command("/watchlist", watchlist_path=wl_null)
                self.assertIn("(Egyirányú)", wl_txt)
                self.assertNotIn("None", wl_txt)

                bot_handler.dispatch_command("/check 1", chat_id="111", token="tok", watchlist_path=wl_null)
                self.assertIsNone(mock_fetch.call_args.kwargs["return_date"])

            wl_obj = tmp_path / "wl_obj.json"
            wl_obj.write_text('{"destination": "OTP", "active": true}', encoding="utf-8")
            self.assertEqual(load_active_watchlist(wl_obj), [])

    @patch("bot_handler.requests.post")
    @patch("ingestion.requests.get")
    def test_network_error_logs_do_not_leak_secrets(self, mock_ing_get, mock_bot_post):
        err_resp = ingestion.requests.Response()
        err_resp.status_code = 500
        err_resp.url = "https://serpapi.com/search.json?api_key=SUPER_SECRET_SERP_KEY"
        mock_ing_get.return_value = err_resp

        mock_bot_post.side_effect = bot_handler.requests.ConnectionError(
            "Failed for https://api.telegram.org/bot12345:SUPER_SECRET_TG_TOKEN/sendMessage"
        )

        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(os.environ, {"SERPAPI_KEY": "test-serp-key"}, clear=False), \
             patch.object(database, "DB_PATH", Path(tmpdir) / "sec_log.db"), \
             redirect_stdout(buf):
            database.init_db()
            self.assertIsNone(ingestion.fetch_flight_price("BUD", "OTP", "2099-07-07"))
            self.assertFalse(bot_handler.send_bot_text("Teszt", chat_id="1", token="12345:SUPER_SECRET_TG_TOKEN"))

        logs = buf.getvalue()
        self.assertIn("HTTPError (HTTP 500)", logs)
        self.assertIn("ConnectionError", logs)
        self.assertNotIn("SUPER_SECRET_SERP_KEY", logs)
        self.assertNotIn("SUPER_SECRET_TG_TOKEN", logs)

    @patch("ingestion.requests.get")
    @patch("explorer.requests.get")
    def test_missing_serpapi_key_skips_http_and_default_gemini_models_clean(self, mock_exp_get, mock_ing_get):
        for dead_model in ("gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash"):
            self.assertNotIn(dead_model, ai_evaluator.DEFAULT_GEMINI_MODELS)

        with patch.dict(os.environ, {"SERPAPI_KEY": "   "}, clear=False):
            self.assertEqual(explorer.discover_cheapest_destinations("BUD", "ITALY"), [])
            self.assertIsNone(ingestion.fetch_flight_price("BUD", "OTP", "2099-07-07"))
            mock_exp_get.assert_not_called()
            mock_ing_get.assert_not_called()

    @patch("main.fetch_flight_price")
    @patch("main.print_quota_status")
    @patch("main.init_db")
    def test_targeted_mode_rejects_past_and_reversed_dates_and_partial_date_window(self, _mock_init, _mock_q, mock_fetch):
        jan_2027 = datetime(2027, 1, 1)
        self.assertEqual(resolve_target_months("ANY", date_from="rossz", date_to="", now=jan_2027), [])
        self.assertEqual(resolve_target_months("ANY", date_from="", date_to="2027-02-30", now=jan_2027), [])
        self.assertEqual(resolve_target_months("ANY", date_from="2028-05-01", date_to="", now=jan_2027), [])
        self.assertEqual(resolve_target_months("ANY", date_from="", date_to="2026-12-01", now=jan_2027), [])
        self.assertEqual(resolve_target_months("ANY", date_from="", date_to="2027-01-05", now=datetime(2027, 1, 20)), [])
        self.assertEqual(resolve_target_months("ANY", date_from="2027-03-15", date_to="", now=jan_2027), [0])

        with patch.dict(main.SEARCH_CONFIG, {
            "target_airport": "OTP",
            "target_city": "Bukarest",
            "target_dep_date": "2020-07-07",
            "target_ret_date": "",
        }, clear=False):
            main.run_flexible_pipeline()
            mock_fetch.assert_not_called()

        with patch.dict(main.SEARCH_CONFIG, {
            "target_airport": "OTP",
            "target_city": "Bukarest",
            "target_dep_date": "2099-07-12",
            "target_ret_date": "2099-07-07",
        }, clear=False):
            main.run_flexible_pipeline()
            mock_fetch.assert_not_called()

    @patch("bot_handler.send_telegram_alert", return_value=True)
    @patch("bot_handler.generate_price_chart", side_effect=OSError("read-only fs"))
    @patch("bot_handler.evaluate_destination", return_value={"score": 8.5, "is_fallback": False})
    @patch("bot_handler.fetch_flight_price")
    @patch("bot_handler.send_bot_text", return_value=True)
    @patch("main.record_alert_sent")
    @patch("main.send_telegram_alert", return_value=True)
    @patch("main.generate_price_chart", side_effect=OSError("disk full"))
    @patch("main.should_send_alert", return_value=True)
    @patch("main.evaluate_destination", return_value={"score": 8.5, "is_fallback": False, "news_alert": "OK"})
    @patch("main.evaluate_price_deal")
    def test_chart_oserror_falls_back_to_text_only_telegram_alert(
        self,
        mock_deal,
        _mock_main_ai,
        _mock_spam,
        _mock_main_chart,
        mock_main_send,
        _mock_rec,
        _mock_bot_txt,
        mock_bot_fetch,
        _mock_bot_ai,
        _mock_bot_chart,
        mock_bot_send,
    ):
        mock_deal.return_value = {
            "is_deal": True,
            "recommendation": "BUY_NOW",
            "median_price": 40000,
            "discount_pct": 25.0,
            "reason": "Teszt",
        }
        flight = {
            "origin": "BUD",
            "destination": "OTP",
            "city_name": "Bukarest",
            "departure_date": "2099-07-07",
            "return_date": "2099-07-12",
            "price": 30000,
            "airline": "Wizz Air",
            "duration_str": "1ó 35p",
            "days_left": 100,
            "price_insights": {},
        }
        process_verified_flights([dict(flight)], [], is_targeted=True)
        self.assertEqual(mock_main_send.call_count, 1)
        self.assertEqual(mock_main_send.call_args.args[0]["chart_path"], "")

        mock_bot_fetch.return_value = dict(flight)
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(database, "DB_PATH", Path(tmpdir) / "chart_err.db"):
            database.init_db()
            wl_file = Path(tmpdir) / "wl.json"
            wl_file.write_text("[]", encoding="utf-8")
            bot_handler.dispatch_command("/check OTP 2099-07-07 2099-07-12", chat_id="1", token="t", watchlist_path=wl_file)
            self.assertEqual(mock_bot_send.call_count, 1)
            self.assertEqual(mock_bot_send.call_args.args[0]["chart_path"], "")

if __name__ == "__main__":
    unittest.main()