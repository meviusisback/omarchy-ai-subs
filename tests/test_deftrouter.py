"""Offline tests of the key's spendable Credits, including restricted keys."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import fetch_usage as usage


class DeftrouterTests(unittest.TestCase):
    def setUp(self):
        self.provider = next(spec for spec in usage.PROVIDER_SPECS if spec["id"] == "deftrouter")

    def test_selectable_with_a_dedicated_key(self):
        self.assertEqual(self.provider["key_envs"], ["DEFTROUTER_API_KEY"])
        manifest = json.loads(Path(usage.__file__).with_name("manifest.json").read_text())
        settings = manifest["barWidget"]
        selector = next(item for item in settings["schema"] if item["key"] == "defaultSub")
        self.assertIn("deftrouter", selector["options"])
        self.assertEqual(selector["defaultValue"], "opencode")

    def read(self, payload):
        with patch.object(usage, "_request_json", return_value=payload) as get:
            result = self.provider["fetch"]("test")
        get.assert_called_once_with("https://api.deftrouter.com/v1/balance", "test")
        return result

    def test_available_is_authoritative(self):
        for wallet, remaining, available, label in (
            (50, 12.5, 12.5, "12.5 Cr"), (2, 9, 2, "2 Cr"),
            (50, 0, 0, "0 Cr"), (0.00002, None, 0.00002, "0.00002 Cr"),
        ):
            with self.subTest(label=label):
                result = self.read({"object": "balance", "available_credits": available,
                                    "wallet_credits": wallet, "key_remaining_credits": remaining,
                                    "key_unlimited": remaining is None})
                self.assertEqual(result["label"], label)
                self.assertEqual(result["value"], available)
                self.assertIsNone(result["ratio"])

    def test_hidden_is_not_empty(self):
        result = self.read({"object": "balance", "available_credits": None,
                            "wallet_credits": None, "key_remaining_credits": 10})
        self.assertEqual(result["label"], "Private")
        self.assertIsNone(result["value"])

    def test_invalid_amount_never_turns_into_a_number(self):
        for body in (None, {}, {"object": "balance"}, {"error": "denied", "available_credits": 20},
                     *({"object": "balance", "available_credits": v}
                       for v in (True, "50", -1, float("nan"), float("inf"), 10**400))):
             self.assertEqual(self.read(body), {"error": "unexpected-response"})

    def test_negative_zero_is_plain_zero(self):
        result = self.read({"object": "balance", "available_credits": -0.0})
        self.assertEqual(result["label"], "0 Cr")
        self.assertEqual(result["value"], 0.0)
