import copy
import json
from pathlib import Path
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plusvibe_collect import collect, parse_catalog


def sample():
    variant = {"pinAs": "sample:yellow", "addressAs": "sample",
               "providerAlias": "yellow", "label": "Yellow",
               "inputRub": 10, "outputRub": 30, "cachedInputRub": 1,
               "cachedWriteInputRub": 12.5, "maxOutput": 4000,
               "requestFeePerRequest": 0.6, "requestFeeCurrency": "RUB",
               "minChargePerRequest": 0.01, "minChargeCurrency": "RUB"}
    return [{"model": "sample", "apiModel": "sample", "displayLabel": "Sample",
             "caps": {"modalitiesIn": ["текст", "изображение"],
                      "modalitiesOut": ["текст"], "contextWindow": 100000},
             "variants": [variant]}]


def config():
    return {"aliases": {"sample": "vendor/sample"},
            "catalog_url": "https://plusvibeapi.ru/api/catalog", "min_text_models": 1}


def state(blocks, details):
    return {"fields": {"plusvibe|" + cid: m["f"] for cid, m in blocks.items()},
            "prov": {"plusvibe": {cid: m["p"] for cid, m in blocks.items()}},
            "limits": {"plusvibe|%s|%s" % (cid, name): value
                       for cid, m in blocks.items() for name, value in m["m"].items()},
            "source_details": {"plusvibe": details}}


class PlusVibeCollectorTests(unittest.TestCase):
    def test_rub_prices_are_not_multiplied_again(self):
        blocks, details = parse_catalog(sample(), config())
        prices = blocks["vendor/sample"]["p"]["yellow"]
        self.assertEqual(prices["tok_in"], 10)
        self.assertEqual(prices["req"], 0.6)
        bill = details["models"]["vendor/sample"]["providers"]["yellow"]["billing"]
        self.assertEqual(bill["minimum_charge_rub"], 0.01)
        self.assertEqual(bill["cache_write_rub"], 12.5)
        self.assertEqual(blocks["vendor/sample"]["f"]["i"], "image,text")

    def test_default_and_pinned_alias_are_one_channel(self):
        raw = sample()
        duplicate = copy.deepcopy(raw[0]["variants"][0])
        duplicate["addressAs"] = duplicate["pinAs"]
        raw[0]["variants"].append(duplicate)
        blocks, _ = parse_catalog(raw, config())
        self.assertEqual(len(blocks["vendor/sample"]["p"]), 1)

    def test_conflicting_duplicate_is_rejected(self):
        raw = sample()
        raw[0]["variants"].append({**raw[0]["variants"][0], "inputRub": 99})
        with self.assertRaises(ValueError):
            parse_catalog(raw, config())

    def test_unmapped_name_is_quarantined_not_guessed(self):
        raw = sample()
        raw.append({**copy.deepcopy(raw[0]), "model": "other", "apiModel": "other"})
        blocks, details = parse_catalog(raw, config())
        self.assertEqual(list(blocks), ["vendor/sample"])
        self.assertEqual(details["pending"][0]["apiModel"], "other")

    def test_model_alias_can_survive_api_id_spelling_change(self):
        raw = sample()
        raw[0]["apiModel"] = "vendor/sample"
        blocks, _ = parse_catalog(raw, config())
        self.assertEqual(list(blocks), ["vendor/sample"])

    def test_conflicting_explicit_id_mappings_are_rejected(self):
        raw = sample()
        raw[0]["apiModel"] = "different"
        cfg = config()
        cfg["aliases"]["different"] = "vendor/different"
        with self.assertRaises(ValueError):
            parse_catalog(raw, cfg)

    def test_audio_is_not_a_token_model(self):
        raw = sample() + [{"model": "speech", "kind": "audio", "perMinuteRub": 1}]
        blocks, details = parse_catalog(raw, config())
        self.assertEqual(len(blocks), 1)
        self.assertEqual(details["text_count"], 1)

    def test_zero_is_a_real_price(self):
        raw = sample()
        raw[0]["variants"][0].update(inputRub=0, outputRub=0)
        blocks, _ = parse_catalog(raw, config())
        self.assertEqual(blocks["vendor/sample"]["p"]["yellow"]["tok_in"], 0)

    def test_invalid_or_infinite_token_prices_are_rejected(self):
        for value in (-1, float("nan"), float("inf"), True, None):
            with self.subTest(value=value):
                raw = sample()
                raw[0]["variants"][0]["inputRub"] = value
                with self.assertRaises(ValueError):
                    parse_catalog(raw, config())

    def test_unsupported_currency_is_rejected(self):
        raw = sample()
        raw[0]["variants"][0]["requestFeeCurrency"] = "USD"
        with self.assertRaises(ValueError):
            parse_catalog(raw, config())

    def test_context_tiers_and_restrictions_are_retained(self):
        raw = sample()
        tiers = [{"minContextTokens": 100001, "inputRub": 20, "outputRub": 60}]
        raw[0]["variants"][0].update(contextTiers=tiers, claudeCodeOnly=True)
        _, details = parse_catalog(raw, config())
        bill = details["models"]["vendor/sample"]["providers"]["yellow"]["billing"]
        self.assertEqual(bill["context_tiers"], tiers)
        self.assertTrue(bill["claude_code_only"])

    def test_timeout_keeps_complete_previous_slice(self):
        blocks, details = collect(lambda *a, **kw: sample(), config(), {}, now=100)
        previous = state(blocks, details)
        def fail(*a, **kw):
            raise TimeoutError()
        kept, status = collect(fail, config(), previous, now=200)
        self.assertEqual(kept, blocks)
        self.assertEqual(status["status"], "stale")
        self.assertEqual(status["last_success"], 100)
        self.assertEqual(status["revision"], details["revision"])

    def test_first_failure_does_not_poison_other_sources(self):
        blocks, details = collect(lambda *a, **kw: {}, config(), {}, now=100)
        self.assertEqual(blocks, {})
        self.assertEqual(details["status"], "unavailable")

    def test_coverage_drop_keeps_previous_slice(self):
        raw = sample()
        raw.append({**copy.deepcopy(raw[0]), "model": "second", "apiModel": "second"})
        cfg = config()
        cfg["aliases"]["second"] = "vendor/second"
        blocks, details = collect(lambda *a, **kw: raw, cfg, {}, now=100)
        kept, status = collect(lambda *a, **kw: sample(), cfg, state(blocks, details), now=200)
        self.assertEqual(kept, blocks)
        self.assertEqual(status["status"], "stale")

    def test_metrics_do_not_change_revision_but_prices_do(self):
        raw = sample()
        _, first = parse_catalog(raw, config())
        raw[0]["variants"][0]["uptimePct"] = 42
        _, second = parse_catalog(raw, config())
        self.assertEqual(first["revision"], second["revision"])
        raw[0]["variants"][0]["inputRub"] = 10.01
        _, third = parse_catalog(raw, config())
        self.assertNotEqual(first["revision"], third["revision"])


if __name__ == "__main__":
    unittest.main()
