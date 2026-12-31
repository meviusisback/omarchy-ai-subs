"""Offline tests of the MartLLM balance: available now, held apart."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import fetch_usage as usage


class MartLLMTests(unittest.TestCase):
    def setUp(self):
        self.provider = next(spec for spec in usage.PROVIDER_SPECS if spec["id"] == "martllm")

    def test_selectable_with_a_dedicated_key(self):
        self.assertEqual(self.provider["key_envs"], ["MARTLLM_API_KEY"])
        manifest = json.loads(Path(usage.__file__).with_name("manifest.json").read_text())
        selector = next(item for item in manifest["barWidget"]["schema"] if item["key"] == "defaultSub")
        self.assertIn("martllm", selector["options"])
        self.assertEqual(selector["defaultValue"], "opencode")

    def read(self, payload):
        with patch.object(usage, "_request_json", return_value=payload) as get:
            result = self.provider["fetch"]("test")
        get.assert_called_once_with("https://api.martllm.com/v1/balance", "test")
        return result

    def test_available_is_the_label_and_held_is_apart(self):
        result = self.read({"object": "balance", "balance_usd": 12.5, "held_usd": 0.34,
                            "available_usd": 12.16, "saved_24h_usd": 3.1})
        self.assertEqual(result["label"], "$12.16")
        self.assertEqual(result["value"], 12.16)
        self.assertIsNone(result["ratio"])
        self.assertEqual(result["detail"], "$12.16 available, $0.34 held for running jobs")

    def test_nothing_held_says_nothing_about_it(self):
        result = self.read({"object": "balance", "balance_usd": 5, "held_usd": 0, "available_usd": 5})
        self.assertEqual(result["detail"], "$5.00 available")

    def test_minus_zero_and_rounding_edges(self):
        result = self.read({"object": "balance", "available_usd": -0.0, "held_usd": 0.004})
        self.assertEqual(result["label"], "$0.00")
        self.assertEqual(result["detail"], "$0.00 available")
        result = self.read({"object": "balance", "available_usd": 1, "held_usd": 0.005})
        self.assertEqual(result["detail"], "$1.00 available, $0.01 held for running jobs")

    def test_invalid_amount_never_turns_into_a_number(self):
        for body in (None, {}, {"object": "balance"}, {"error": {"code": "invalid_api_key"}},
                     *({"object": "balance", "available_usd": v, "held_usd": 0}
                       for v in (True, "50", None, float("nan"), float("inf"))),
                     {"object": "balance", "available_usd": 1, "held_usd": "x"},
                     {"object": "balance", "available_usd": 1},
                     {"object": "credit", "available_usd": 1, "held_usd": 0},
                     {"object": "balance", "available_usd": 10**400, "held_usd": 0},
                     {"object": "balance", "available_usd": 1, "held_usd": 10**400},
                     {"object": "balance", "available_usd": -0.01, "held_usd": 0},
                     {"object": "balance", "available_usd": 1, "held_usd": -1}):
            self.assertEqual(self.read(body), {"error": "unexpected-response"})


if __name__ == "__main__":
    unittest.main()
