import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT_DIR))
sys.path.append(str(ROOT_DIR / "src"))

from analyzer import evaluate_price_deal
from database import get_deterministic_daily_cost, DEFAULT_DAILY_COST_EUR
from main import resolve_target_months, filter_by_date_window

class TestFlightAnalyzer(unittest.TestCase):

    @patch("analyzer.get_local_price_history")
    def test_buy_now_high_discount(self, mock_local_history):
        """Ha az ár >20%-kal a kombinált medián alatt van, BUY_NOW és is_deal=True kell legyen."""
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
        """Ha a jelenlegi ár a medián FELETT van, még magas typical_price_range mellett sem lehet BUY_NOW."""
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
        """Márciusban a NYAR (6,7,8) teljesen benne van a 6 hónapos ablakban; novemberben nem."""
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
        self.assertEqual(get_deterministic_daily_cost("ATH"), 65)
        self.assertEqual(get_deterministic_daily_cost("UNKNOWN_CODE"), DEFAULT_DAILY_COST_EUR)

if __name__ == "__main__":
    unittest.main()