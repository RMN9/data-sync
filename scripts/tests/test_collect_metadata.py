"""Offline regressions: metadata must never cause a second price-source crawl."""
import collections
import copy
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
spec = importlib.util.spec_from_file_location(
    "price_worker_metadata_test", Path(__file__).resolve().parents[1] / "collect.py")
worker = importlib.util.module_from_spec(spec)
# Loading the worker must not create a real out/ directory in the checkout.
with mock.patch("os.makedirs"):
    spec.loader.exec_module(worker)


class ReferenceMetadataTests(unittest.TestCase):
    def test_reference_merge_preserves_known_fields_without_requests(self):
        old = {"vendor/old": {"created": 123, "tools": None, "custom": "keep"},
               "vendor/missing": {"created": 456, "tools": True}}
        ref = {"vendor/old": {"supported_parameters": ["tools"], "reasoning": True,
                              "reasoning_info": {"levels": ["low", "high"]}},
               "vendor/new": {"supported_parameters": []},
               "bad": None}
        before = copy.deepcopy((old, ref))
        with mock.patch.object(worker, "get_json", side_effect=AssertionError("network")), \
                mock.patch.object(worker, "_detail", side_effect=AssertionError("detail")):
            merged = worker.merge_reference_meta(old, ref)
        self.assertEqual(merged["vendor/old"]["created"], 123)
        self.assertTrue(merged["vendor/old"]["tools"])
        self.assertEqual(merged["vendor/old"]["custom"], "keep")
        self.assertEqual(merged["vendor/old"]["reasoning_info"], {"levels": ["low", "high"]})
        self.assertEqual(merged["vendor/missing"], old["vendor/missing"])
        self.assertFalse(merged["vendor/new"]["tools"])
        self.assertNotIn("bad", merged)
        self.assertEqual((old, ref), before)

    def test_missing_reference_never_discards_existing_metadata(self):
        old = {"vendor/sample": {"created": 123, "tools": True}}
        self.assertEqual(worker.merge_reference_meta(old, {}), old)
        self.assertEqual(worker.merge_reference_meta({}, {}), {})

    def test_each_run_polls_prices_once_and_never_revisits_for_metadata(self):
        requests = collections.Counter()
        output_price = [20]
        source_a = {"data": [{"id": "vendor/sample", "name": "Sample", "type": "text",
            "providers": [{"name": "direct", "pricing": {
                "prompt_per_million": 10, "completion_per_million": 20},
                "max_completion_tokens": 4000}]}]}
        source_b = {"data": [{"id": "vendor/sample", "name": "Sample", "type": "text"}]}

        def get_json(url, **kwargs):
            requests[url] += 1
            if url == worker.SRC_A["list"]:
                return copy.deepcopy(source_a)
            if url == worker.SRC_B["list"]:
                return copy.deepcopy(source_b)
            if url == worker.SRC_B["detail"] % "vendor/sample":
                return {"data": {"endpoints": [{"tag": "route", "pricing": {
                    "prompt": 10, "completion": output_price[0]},
                    "max_completion_tokens": 8000}]}}
            self.fail("Unexpected network request: " + url)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = {"STATE": str(root / "state.json"),
                     "EVENTS": str(root / "events.jsonl"),
                     "OR_REASONING": str(root / "reference.json"),
                     "PLUSVIBE_CONFIG": str(root / "plusvibe.json")}
            (root / "state.json").write_text(json.dumps({"meta": {
                "vendor/sample": {"created": 123}}}), encoding="utf-8")
            (root / "reference.json").write_text(json.dumps({"models": {
                "vendor/sample": {"supported_parameters": ["tools"],
                                  "reasoning": True, "reasoning_info": {"levels": ["high"]}}}}),
                encoding="utf-8")
            (root / "plusvibe.json").write_text("{}", encoding="utf-8")
            with mock.patch.multiple(worker, MIN_EXPECTED=1, **paths), \
                    mock.patch.object(worker, "get_json", side_effect=get_json), \
                    mock.patch.object(worker, "collect_plusvibe",
                                      return_value=({}, {"status": "unavailable"})), \
                    mock.patch.object(worker, "log"):
                self.assertEqual(worker.main(), 0)
                first = json.loads((root / "state.json").read_text(encoding="utf-8"))
                output_price[0] = 25
                self.assertEqual(worker.main(), 0)
                second = json.loads((root / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(requests, {worker.SRC_A["list"]: 2, worker.SRC_B["list"]: 2,
                worker.SRC_B["detail"] % "vendor/sample": 2})
            key = "routerai|vendor/sample|route|tok_out"
            self.assertEqual(first["flat"][key], 20)
            self.assertEqual(second["flat"][key], 25)
            self.assertEqual(second["limits"]["routerai|vendor/sample|route"], 8000)
            self.assertEqual(second["meta"]["vendor/sample"]["created"], 123)
            self.assertTrue(second["meta"]["vendor/sample"]["tools"])
            events = [json.loads(line) for line in (root / "events.jsonl").read_text(
                encoding="utf-8").splitlines() if line.strip()]
            self.assertTrue(any(e["e"] == "v_upd" and e.get("g") == "routerai" for e in events))
            self.assertFalse((root / "meta_cache.json").exists())


if __name__ == "__main__":
    unittest.main()
