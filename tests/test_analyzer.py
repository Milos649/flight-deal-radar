import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT_DIR))
sys.path.append(str(ROOT_DIR / "src"))

import database
from analyzer import evaluate_price_deal
from database import get_deterministic_daily_cost, DEFAULT_DAILY_COST_EUR
from fx_rates import calculate_total_trip_cost
from main import resolve_target_months, filter_by_date_window, load_active_watchlist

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

if __name__ == "__main__":
    unittest.main()