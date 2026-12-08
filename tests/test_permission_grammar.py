"""The catalog schema's permission pattern and bdh-sdk's permission grammar agree.

The hub grants what ``bdh_sdk.plugins.valid_permission`` accepts (the broker
and ``appliances.control.access`` import it), and an app's PluginSpec is
checked by the same function. The catalog keeps its own copy of the grammar
as a JSON-schema pattern, so when the SDK gained ``appliances.read`` /
``history`` / ``control`` / ``register`` the catalog build rejected an app
that the SDK and hub accept (home_appliances 0.1.0b2). These tests run the
same samples, plus deterministic mutations of them, through both.

validate.yml installs the hub's bdh-sdk pin and sets
BDH_SDK_GRAMMAR_REQUIRED=1, so the SDK side can't silently skip in CI.
"""
import functools
import json
import os
import random
import unittest
from pathlib import Path

import jsonschema

SCHEMA = Path(__file__).resolve().parents[1] / "schema" / "catalog.schema.json"

# Valid in both: one or more per permission family, and the appliance edge cases.
VALID = [
    "ha.read:sensor.*", "ha.read:*", "ha.read:sensor.outdoor_temp",
    "ha.call:light.turn_on", "ha.call:light.*",
    "events.publish:bdh/doorbell", "events.subscribe:appliances/#",
    "alerts", "speakers", "media", "displays.read", "stays.read", "tools", "assistant.control",
    "notify.phone", "prefs.read",
    "reads:calendar.upcoming/1", "reads:a.b_c.d/0",
    "appliances.report", "appliances.register",
    "appliances.read:*", "appliances.history:*",
    "appliances.read:water_heater/1", "appliances.history:heat_pump/1",
    "appliances.read:gemstone.lights/1", "appliances.history:gemstone.lights/9999",
    "appliances.control:heat_pump/1", "appliances.control:lights/1", "appliances.control:pet_feeder/1",
    "appliances.control:water_heater/1", "appliances.control:heat_pump/1.mode",
    "appliances.control:heat_pump/1.*", "appliances.control:gemstone.lights/12.power_on",
    "appliances.read:" + "a" * 40 + "/1", "appliances.control:a/1." + "c" * 40,
]

# Invalid in both.
INVALID = [
    "", "foo", "alerts ", " alerts", "Alerts", "ha.read:Sensor.x", "reads:calendar/1",
    "appliances", "appliances.", "appliances.reports", "appliances.register:x/1", "appliances.report:*",
    "appliances.write:heat_pump/1", "appliances.read", "appliances.read:", "appliances.read:**",
    "appliances.control:*", "appliances.control:*.mode", "appliances.control:heat_pump",
    "appliances.read:water_heater", "appliances.read:water_heater/0", "appliances.read:water_heater/01",
    "appliances.read:water_heater/10000", "appliances.read:Water_heater/1", "appliances.read:1water/1",
    "appliances.read:water-heater/1", "appliances.read:a.b.c/1", "appliances.read:a._b/1",
    "appliances.read:" + "a" * 41 + "/1", "appliances.read:water_heater/1.mode",
    "appliances.history:heat_pump/1.*", "appliances.read:*/1",
    "appliances.control:heat_pump/1.Mode", "appliances.control:heat_pump/1.1mode",
    "appliances.control:heat_pump/1.mode.x", "appliances.control:heat_pump/1.",
    "appliances.control:a/1." + "c" * 41, "appliances.control:heat_pump/1.**",
]

# Where they disagree today, and which way. Each is checked as it is, so a
# fix on either side fails here until the entry is removed.
#   ha.ws: the SDK stopped accepting it (raw WebSocket commands); the catalog still does.
#   scoped ha.call (@<target>): the SDK checks it against its service table
#   (bdh_sdk.ha_scope); the catalog pattern predates it.
KNOWN_DIFFERENCES = {
    # permission: (catalog accepts, SDK accepts)
    "ha.ws": (True, False),
    "ha.call:light.turn_on@light.kitchen": (False, True),
}


def known(perm):
    return perm in KNOWN_DIFFERENCES or (perm.startswith("ha.call:") and "@" in perm)


def schema_patterns():
    patterns = []

    def walk(node):
        if isinstance(node, dict):
            perms = node.get("permissions")
            if isinstance(perms, dict) and "pattern" in perms.get("items", {}):
                patterns.append(perms["items"]["pattern"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(json.loads(SCHEMA.read_text(encoding="utf-8")))
    return patterns


@functools.lru_cache(maxsize=None)
def _validator():
    return jsonschema.Draft202012Validator({"type": "string", "pattern": schema_patterns()[0]})


def catalog_accepts(perm):
    return _validator().is_valid(perm)


def mutations(seed=129, per_sample=60):
    """Near-misses of every sample: single-character edits from the grammar's alphabet."""
    rng = random.Random(seed)
    alphabet = "abz_09./*#:-+@A " + "acdeghilmnoprstuwy"
    out = set()
    for perm in VALID + INVALID:
        for _ in range(per_sample):
            i = rng.randrange(len(perm) + 1)
            c = rng.choice(alphabet)
            op = rng.randrange(3)
            if op == 0:
                out.add(perm[:i] + c + perm[i:])
            elif op == 1 and perm:
                out.add(perm[:i] + perm[i + 1:])
            elif perm:
                out.add(perm[:i] + c + perm[i + 1:])
    return sorted(out)


class CatalogSchemaTests(unittest.TestCase):
    """Runs without the SDK."""

    def test_every_permissions_pattern_is_the_same(self):
        patterns = schema_patterns()
        self.assertGreaterEqual(len(patterns), 2)  # image and wheel versions
        self.assertEqual(len(set(patterns)), 1, "the schema's permissions patterns differ")

    def test_valid_samples_pass(self):
        for perm in VALID:
            with self.subTest(perm=perm):
                self.assertTrue(catalog_accepts(perm))

    def test_invalid_samples_fail(self):
        for perm in INVALID:
            with self.subTest(perm=perm):
                self.assertFalse(catalog_accepts(perm))

    def test_known_differences_on_the_catalog_side(self):
        for perm, (catalog, _sdk) in KNOWN_DIFFERENCES.items():
            with self.subTest(perm=perm):
                self.assertEqual(catalog_accepts(perm), catalog)

    def test_home_appliances_permissions(self):
        # bdh-app-appliances 0.1.0b2, rejected by catalog build run 47972335163.
        for perm in ("appliances.control:heat_pump/1", "appliances.control:lights/1",
                     "appliances.control:pet_feeder/1", "appliances.control:water_heater/1",
                     "appliances.history:*", "appliances.read:*"):
            with self.subTest(perm=perm):
                self.assertTrue(catalog_accepts(perm))


class SdkParityTests(unittest.TestCase):
    """The same verdicts from bdh_sdk.plugins.valid_permission."""

    @classmethod
    def setUpClass(cls):
        try:
            from bdh_sdk import __version__
            from bdh_sdk.plugins import valid_permission
        except ImportError:
            if os.environ.get("BDH_SDK_GRAMMAR_REQUIRED") == "1":
                raise
            raise unittest.SkipTest("bdh-sdk isn't installed (CI installs the hub's pin)")
        cls.sdk_version = __version__
        cls.sdk_accepts = staticmethod(valid_permission)

    def test_valid_samples_pass(self):
        for perm in VALID:
            with self.subTest(perm=perm, sdk=self.sdk_version):
                self.assertTrue(self.sdk_accepts(perm))

    def test_invalid_samples_fail(self):
        for perm in INVALID:
            with self.subTest(perm=perm, sdk=self.sdk_version):
                self.assertFalse(self.sdk_accepts(perm))

    def test_known_differences_on_the_sdk_side(self):
        for perm, (_catalog, sdk) in KNOWN_DIFFERENCES.items():
            with self.subTest(perm=perm, sdk=self.sdk_version):
                self.assertEqual(self.sdk_accepts(perm), sdk)

    def test_catalog_and_sdk_agree_on_near_misses(self):
        candidates = [p for p in mutations() if not known(p)]
        self.assertGreater(len(candidates), 2000)
        disagree = [(p, catalog_accepts(p), self.sdk_accepts(p)) for p in candidates
                    if catalog_accepts(p) != self.sdk_accepts(p)]
        self.assertEqual(disagree, [], f"catalog vs bdh-sdk {self.sdk_version}: (perm, catalog, sdk)")


if __name__ == "__main__":
    unittest.main()
