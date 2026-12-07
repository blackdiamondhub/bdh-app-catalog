"""M4 C2: proposing egress-baseline.json entries from the hubs' connection reports."""
import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import bdhcatalog as bc  # noqa: E402
import egress_seed as S  # noqa: E402
import policy  # noqa: E402

NOW = dt.datetime(2026, 12, 9, 22, 0, tzinfo=dt.timezone.utc)
CATALOG = {"apps": {a: {} for a in ("weather", "flights", "wifi", "timers", "cameras", "radiant")}}
EMPTY = {"v": 1, "apps": {}}


def row(domain, conns=5, mismatch=0, last="2026-12-09T21:00:00+00:00"):
    return {"domain": domain, "status": "unseeded", "connections": conns, "sent_bytes": 1000 * conns,
            "received_bytes": 50000 * conns, "last_seen": last, "mismatch_rows": mismatch}


def app(app_id, network="outbound", domains=(), total=None):
    if network == "lan":
        return {"app": app_id, "network": "lan", "visible": False}
    domains = list(domains)
    return {"app": app_id, "network": network, "visible": True, "domains": domains,
            "domains_total": len(domains) if total is None else total, "didnt_connect": 0, "slowed_down": 0,
            "open_checks": {"new_names": 0, "mismatches": 0}}


def report(*apps, days=7, reporting="on", last="2026-12-09T21:55:00+00:00", dns="ok"):
    return {"reporting": reporting, "last_report": last, "name_lookup_check": dns, "days": days,
            "apps": list(apps)}


def decisions(review):
    return {(r["app"], r["domain"]): (r["decision"], r["why"]) for r in review}


class ProposeTests(unittest.TestCase):
    def test_union_of_both_hubs_per_app_sorted(self):
        mi = report(app("weather", domains=[row("open-meteo.com"), row("weather.gov")]))
        sp = report(app("weather", domains=[row("open-meteo.com"), row("weather.gc.ca")]),
                    app("flights", domains=[row("flightaware.com")]))
        out, review = S.propose({"mi": mi, "sp": sp}, EMPTY, CATALOG, today=NOW.date())
        self.assertEqual(list(out["apps"]), ["flights", "weather"])
        self.assertEqual(out["apps"]["weather"]["domains"], ["open-meteo.com", "weather.gc.ca", "weather.gov"])
        self.assertEqual(set(decisions(review)[("weather", "open-meteo.com")]), {"add", ""})
        both = next(r for r in review if r["domain"] == "open-meteo.com")
        self.assertEqual(set(both["sites"]), {"mi", "sp"})
        self.assertEqual(policy.check_baseline(out, CATALOG), [])

    def test_held_domains_are_reviewed_not_seeded(self):
        """A mismatch, an address, a placeholder or a non-canonical name never
        enters the baseline: seeding one would silence its notice for good."""
        mi = report(app("weather", domains=[row("open-meteo.com"), row("cdn.example", mismatch=1),
                                            row("203.0.113.7"), row("(other)"), row("Weather.GOV")]))
        sp = report(app("weather", domains=[row("cdn.example")]))  # clean at SP, mismatched at MI
        out, review = S.propose({"mi": mi, "sp": sp}, EMPTY, CATALOG, today=NOW.date())
        self.assertEqual(out["apps"]["weather"]["domains"], ["open-meteo.com"])
        d = decisions(review)
        self.assertEqual(d[("weather", "cdn.example")], ("held", "asked-for name and TLS name differed"))
        self.assertEqual(d[("weather", "203.0.113.7")], ("held", "an address, not a name"))
        self.assertEqual(d[("weather", "(other)")], ("held", "a placeholder, not a name"))
        self.assertEqual(d[("weather", "Weather.GOV")], ("held", "not a canonical name"))

    def test_apps_without_a_seedable_domain_stay_unseeded(self):
        mi = report(app("wifi", network="lan"), app("timers", network="none"), app("cameras", domains=[]),
                    app("radiant", domains=[row("evil.example", mismatch=2)]))
        out, review = S.propose({"mi": mi}, EMPTY, CATALOG, today=NOW.date())
        self.assertEqual(out["apps"], {})
        d = decisions(review)
        self.assertEqual(d[("wifi", "")], ("unseeded", "not visible (local network access bypasses the gateway)"))
        self.assertEqual(d[("timers", "")], ("unseeded", "no internet access"))
        self.assertEqual(d[("cameras", "")], ("unseeded", "no connections seen"))
        self.assertEqual(d[("radiant", "")], ("unseeded", "no connections seen (some held)"))

    def test_empty_seeds_on_request(self):
        out, review = S.propose({"mi": report(app("timers", network="none"))}, EMPTY, CATALOG,
                                empty=["timers"], today=NOW.date())
        self.assertEqual(out["apps"]["timers"]["domains"], [])
        self.assertEqual(decisions(review)[("timers", "")][0], "empty")
        with self.assertRaises(S.SeedError):
            S.propose({"mi": report()}, EMPTY, CATALOG, empty=["nope"])

    def test_never_removes_and_keeps_the_note(self):
        base = {"v": 1, "apps": {"weather": {"domains": ["met.no", "open-meteo.com"], "note": "hand-written"}}}
        mi = report(app("weather", domains=[row("open-meteo.com"), row("weather.gov")]))
        out, review = S.propose({"mi": mi}, base, CATALOG, today=NOW.date())
        self.assertEqual(out["apps"]["weather"], {"domains": ["met.no", "open-meteo.com", "weather.gov"],
                                                  "note": "hand-written"})
        self.assertEqual(decisions(review)[("weather", "open-meteo.com")][0], "listed")
        self.assertEqual(base["apps"]["weather"]["domains"], ["met.no", "open-meteo.com"])  # input untouched

    def test_unknown_apps_are_skipped_and_app_filter_applies(self):
        mi = report(app("ghost", domains=[row("x.example")]), app("weather", domains=[row("a.example")]),
                    app("flights", domains=[row("b.example")]))
        out, review = S.propose({"mi": mi}, EMPTY, CATALOG, apps=["weather", "ghost"], today=NOW.date())
        self.assertEqual(list(out["apps"]), ["weather"])
        self.assertEqual(decisions(review)[("ghost", "")][0], "skip")

    def test_too_many_domains_refused(self):
        mi = report(app("weather", domains=[row(f"d{i}.example") for i in range(S.MAX_DOMAINS + 1)]))
        with self.assertRaises(S.SeedError):
            S.propose({"mi": mi}, EMPTY, CATALOG)


class ReportCheckTests(unittest.TestCase):
    def test_reports_that_cannot_seed(self):
        cases = {
            "reporting off": report(reporting="off"),
            "short window": report(days=3),
            "no report yet": report(last=None),
            "truncated": report(app("weather", domains=[row("a.example")], total=150)),
        }
        for what, r in cases.items():
            with self.subTest(what):
                errors, _ = S.check_report("mi", r, 7, NOW)
                self.assertTrue(errors, what)
        errors, warnings = S.check_report("mi", report(last="2026-12-09T12:00:00+00:00", dns="unknown"), 7, NOW)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 2)

    def test_load_report_unwraps_mcp_envelopes(self):
        r = report(app("weather", domains=[row("a.example")]))
        shapes = [r, {"result": r}, {"structuredContent": r}, {"result": {"structuredContent": r}},
                  {"result": {"content": [{"type": "text", "text": json.dumps(r)}]}}]
        with tempfile.TemporaryDirectory() as tmp:
            for i, shape in enumerate(shapes):
                p = Path(tmp, f"{i}.json")
                p.write_text(json.dumps(shape))
                self.assertEqual(S.load_report(p), r, shape.keys())
            Path(tmp, "bad.json").write_text("{}")
            with self.assertRaises(S.SeedError):
                S.load_report(Path(tmp, "bad.json"))


class MainTests(unittest.TestCase):
    """End to end against the repo's catalog.json, in a temporary baseline."""

    def _run(self, reports, *extra, baseline=EMPTY):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp, "egress-baseline.json")
            base.write_text(policy.render(baseline))
            args = ["--baseline", str(base), "--catalog", str(bc.CATALOG), "--review", str(Path(tmp, "r.md"))]
            for site, r in reports.items():
                p = Path(tmp, f"{site}.json")
                p.write_text(json.dumps(r))
                args += ["--report", f"{site}={p}"]
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = S.main(args + list(extra), now=NOW)
            return code, base.read_text(), buf.getvalue(), Path(tmp, "r.md").read_text()

    def test_dry_run_changes_nothing_and_write_is_canonical(self):
        reports = {"mi": report(app("weather", domains=[row("open-meteo.com")])),
                   "sp": report(app("weather", domains=[row("weather.gc.ca")]), app("wifi", network="lan"))}
        code, text, out, md = self._run(reports)
        self.assertEqual((code, text), (0, policy.render(EMPTY)))
        self.assertEqual(out, md)
        self.assertIn("| weather | weather.gc.ca | add |", md)
        code, text, _, _ = self._run(reports, "--write")
        self.assertEqual(code, 0)
        data = json.loads(text)
        self.assertEqual(text, policy.render(data))
        self.assertEqual(data["apps"]["weather"]["domains"], ["open-meteo.com", "weather.gc.ca"])
        self.assertEqual(data["apps"]["weather"]["note"], "Seeded 2026-12-09 from mi, sp connection reports (7 days).")
        self.assertEqual(policy.check_baseline(data, bc.load_catalog()), [])

    def test_a_bad_report_writes_nothing(self):
        reports = {"mi": report(app("weather", domains=[row("open-meteo.com")]), reporting="off")}
        code, text, out, _ = self._run(reports, "--write")
        self.assertEqual(code, 1)
        self.assertEqual(text, policy.render(EMPTY))
        self.assertIn("ERROR: mi: connection reports are 'off'", out)


if __name__ == "__main__":
    unittest.main()
