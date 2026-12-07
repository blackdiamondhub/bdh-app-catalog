"""M4: the egress baseline, audit exceptions, lock_sha256 and the promotion lock check."""
import copy
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import audit_report  # noqa: E402
import bdhcatalog as bc  # noqa: E402
import builder  # noqa: E402
import egress_names  # noqa: E402
import lock_check  # noqa: E402
import policy  # noqa: E402
import validate  # noqa: E402
from test_images import BASE1, BASE2, catalog_with, image_entry, valid  # noqa: E402

TODAY = dt.date(2026, 12, 5)
# The same module is vendored in bdh-supervisor and BlackDiamondHub; each repo
# pins this hash, so a change in one is a change in all three.
EGRESS_NAMES_SHA = "238e0fb35847146325a97b8390dc2c2da24c0b125df1a189d763280a5c98c938"


def exception(**extra):
    e = {"id": "GHSA-aaaa-bbbb-cccc", "app": "demo", "package": "urllib3", "version": "1.26.4",
         "reason": "Not reachable: the app never follows redirects.", "approved_by": "sslivins",
         "approved": "2026-12-01", "expires": "2027-02-01"}
    e.update(extra)
    return e


class EgressNamesTest(unittest.TestCase):
    def test_vendored_copy_is_the_shared_one(self):
        self.assertEqual(egress_names.digest(), EGRESS_NAMES_SHA)
        self.assertEqual(egress_names.SHA, EGRESS_NAMES_SHA)

    def test_shared_vectors(self):
        vectors = json.loads((Path(egress_names.__file__).with_name("egress_names_vectors.json"))
                             .read_text(encoding="utf-8"))
        for raw, want in vectors["host"]:
            self.assertEqual(egress_names.canonical_host(raw), want, raw)
        for raw, default, want in vectors["authority"]:
            got = egress_names.split_authority(raw, default)
            self.assertEqual(list(got) if got else got, want, raw)


class BaselineTest(unittest.TestCase):
    catalog = catalog_with(demo=[image_entry()], weather=[image_entry("weather")])

    def check(self, apps):
        return policy.check_baseline({"v": 1, "apps": apps}, self.catalog)

    def test_the_repo_files_are_valid(self):
        catalog = bc.load_catalog()
        self.assertEqual(policy.check_all(catalog)[0], [])

    def test_good_baseline(self):
        self.assertEqual(self.check({"demo": {"domains": ["1.2.3.4", "example.com", "xn--bcher-kva.example"],
                                              "note": "API and CDN"},
                                     "weather": {"domains": []}}), [])

    def test_unknown_app(self):
        self.assertIn("not an app", "".join(self.check({"nope": {"domains": ["example.com"]}})))

    def test_domains_must_be_canonical(self):
        for bad in ("Example.com", "example.com.", "bücher.example", "a_b.example", "(other)", "-x.example"):
            errs = self.check({"demo": {"domains": [bad]}})
            self.assertTrue(any("canonical" in e for e in errs), (bad, errs))
        self.assertIn("'example.com'", "".join(self.check({"demo": {"domains": ["EXAMPLE.com"]}})))

    def test_sorted_unique_and_strict(self):
        self.assertIn("sorted", "".join(self.check({"demo": {"domains": ["b.example", "a.example"]}})))
        self.assertTrue(self.check({"demo": {"domains": ["a.example", "a.example"]}}))
        self.assertTrue(self.check({"demo": {"domains": [], "extra": 1}}))
        self.assertIn("sorted by id", "".join(self.check({"weather": {"domains": []}, "demo": {"domains": []}})))

    def test_canonical_file_form(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "egress-baseline.json").write_text(json.dumps({"v": 1, "apps": {}}))
            (Path(tmp) / "audit-exceptions.json").write_text(json.dumps({"v": 1, "exceptions": []}))
            errors, _ = policy.check_all(self.catalog, tmp)
            self.assertEqual(len([e for e in errors if "canonical form" in e]), 2, errors)


class PolicyFileShapeTest(unittest.TestCase):
    """#476: a file that parses but isn't an object (``null`` above all)
    used to skip every check."""

    def test_non_objects_are_invalid(self):
        catalog = catalog_with(demo=[image_entry()])
        good = {policy.BASELINE.name: {"v": 1, "apps": {}}, policy.EXCEPTIONS.name: {"v": 1, "exceptions": []}}
        for name in good:
            for bad in (None, [], "x", 3):
                with self.subTest(file=name, value=bad), tempfile.TemporaryDirectory() as tmp:
                    for n, data in good.items():
                        (Path(tmp) / n).write_text(policy.render(bad if n == name else data))
                    errors, _ = policy.check_all(catalog, tmp)
                    self.assertTrue(any(name in e and "must be a JSON object" in e for e in errors), errors)
        with tempfile.TemporaryDirectory() as tmp:
            for n, data in good.items():
                (Path(tmp) / n).write_text(policy.render(data))
            self.assertEqual(policy.check_all(catalog, tmp), ([], []))


class ExceptionsTest(unittest.TestCase):
    catalog = catalog_with(demo=[image_entry()])

    def check(self, *entries):
        return policy.check_exceptions({"v": 1, "exceptions": list(entries)}, self.catalog, TODAY)

    def test_good(self):
        self.assertEqual(self.check(exception(), exception(app="*", version=["2.0.0", "2.0.1"])), ([], []))

    def test_needs_an_approver_and_exact_versions(self):
        self.assertTrue(self.check(exception(approved_by=""))[0])
        self.assertTrue(self.check(exception(version="*"))[0])
        self.assertTrue(self.check(exception(version=[]))[0])
        e = exception()
        del e["approved_by"]
        self.assertTrue(self.check(e)[0])

    def test_at_most_90_days_and_real_dates(self):
        self.assertIn("at most 90", "".join(self.check(exception(expires="2027-03-15"))[0]))
        self.assertIn("real date", "".join(self.check(exception(expires="2027-02-30"))[0]))
        self.assertIn("before", "".join(self.check(exception(expires="2026-11-01"))[0]))
        self.assertIn("future", "".join(self.check(exception(approved="2026-12-24", expires="2027-01-01"))[0]))

    def test_expired_only_warns(self):
        errors, warnings = self.check(exception(approved="2026-09-01", expires="2026-11-30"))
        self.assertEqual(errors, [])
        self.assertIn("expired 2026-11-30", "".join(warnings))

    def test_unknown_app_and_duplicates(self):
        self.assertIn("not in catalog", "".join(self.check(exception(app="nope"))[0]))
        self.assertIn("duplicate", "".join(self.check(exception(), exception(reason="Same again, ten chars"))[0]))


class LockShaTest(unittest.TestCase):
    def artifacts(self, tmp, lock=b"requests==2.32.3 --hash=sha256:" + b"0" * 64 + b"\n"):
        d = Path(tmp)
        (d / "bdh_app_demo-2.0.0-py3-none-any.whl").write_bytes(b"not really a wheel")
        (d / "bdh-lock.txt").write_bytes(lock)
        (d / "bdh-app.json").write_text(json.dumps({
            "id": "demo", "distribution": "bdh-app-demo", "version": "2.0.0",
            "wheel": "bdh_app_demo-2.0.0-py3-none-any.whl", "custom_base": False,
            "manifest": {"id": "demo", "api_version": 2, "permissions": [], "network": "outbound",
                         "lifecycle": "always", "memory_mb": 96, "companions": [], "provides": []}}))
        return SimpleNamespace(artifacts=tmp, repo=f"{bc.ORG}/bdh-app-demo", tag="v2.0.0",
                               image=f"{bc.image_repo('demo')}@sha256:{'a' * 64}", base=BASE1,
                               build="gh-5.1", attestation_url=f"https://github.com/{bc.CATALOG_REPO}/attestations/7",
                               changelog="", released_at="2026-01-01T00:00:00Z", image_lock=None)

    def test_recorded_from_the_image_copy(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as other:
            args = self.artifacts(tmp)
            self.assertNotIn("lock_sha256", builder.make_entry(args)["entry"])
            copy_ = Path(other) / "image-lock.txt"
            copy_.write_bytes((Path(tmp) / "bdh-lock.txt").read_bytes())
            args.image_lock = str(copy_)
            entry = builder.make_entry(args)["entry"]
            self.assertEqual(entry["lock_sha256"], hashlib.sha256(copy_.read_bytes()).hexdigest())
            self.assertEqual(valid(catalog_with(demo=[entry])), [])
            self.assertEqual(list(entry), [k for k in builder.ENTRY_KEYS if k in entry])
            copy_.write_bytes(b"something else\n")
            with self.assertRaises(SystemExit):
                builder.make_entry(args)

    def test_a_rebuild_replaces_or_drops_it(self):
        catalog = catalog_with(demo=[image_entry(lock_sha256="1" * 64)])
        app = {"name": "Demo", "description": "", "repo": f"{bc.ORG}/bdh-app-demo"}
        before = copy.deepcopy(catalog)
        builder.apply(catalog, [{"app_id": "demo", "app": app,
                                 "entry": image_entry(digest="b", base=BASE2, lock_sha256="2" * 64)}])
        self.assertEqual(catalog["apps"]["demo"]["versions"][0]["lock_sha256"], "2" * 64)
        self.assertEqual(validate.check_immutable(catalog, before), [])
        before = copy.deepcopy(catalog)
        builder.apply(catalog, [{"app_id": "demo", "app": app, "entry": image_entry(digest="c")}])
        self.assertNotIn("lock_sha256", catalog["apps"]["demo"]["versions"][0])
        self.assertEqual(validate.check_immutable(catalog, before), [])

    def test_only_changes_with_a_new_image(self):
        before = catalog_with(demo=[image_entry()])
        after = catalog_with(demo=[image_entry(lock_sha256="1" * 64)])
        self.assertIn("without a new image", "".join(validate.check_immutable(after, before)))
        self.assertTrue(valid(catalog_with(demo=[image_entry(lock_sha256="XYZ")])))


class FakeDocker:
    """Stands in for ``docker``: ``files`` is what the image holds."""

    def __init__(self, files=None, pull_ok=True, create_ok=True, cp_error=None, missing=False):
        self.files, self.pull_ok, self.create_ok, self.calls = files or {}, pull_ok, create_ok, []
        self.cp_error, self.missing = cp_error, missing

    def __call__(self, cmd, capture_output, text):
        if self.missing:
            raise FileNotFoundError("docker")
        self.calls.append(cmd[1:])
        verb = cmd[1]
        if verb == "pull":
            return SimpleNamespace(returncode=0 if self.pull_ok else 1, stdout="", stderr="denied")
        if verb == "create":
            return SimpleNamespace(returncode=0 if self.create_ok else 1, stdout="cid123\n" if self.create_ok else "",
                                   stderr="" if self.create_ok else "Cannot connect to the Docker daemon")
        if verb == "cp":
            if self.cp_error:
                return SimpleNamespace(returncode=1, stdout="", stderr=self.cp_error)
            src = cmd[2].split(":", 1)[1]
            if src not in self.files:
                return SimpleNamespace(returncode=1, stdout="", stderr=(
                    f"Error response from daemon: Could not find the file {src} in container cid123"))
            Path(cmd[3]).write_bytes(self.files[src])
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class LockCheckTest(unittest.TestCase):
    LOCK = b"urllib3==1.26.4 --hash=sha256:" + b"0" * 64 + b"\n"

    def run_check(self, entry, docker):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "lock.txt"
            code, msg = lock_check.check(entry, out, run=docker)
            return code, msg, (out.read_bytes() if out.exists() else None)

    def test_matching_lock_is_the_one_audited(self):
        entry = image_entry(lock_sha256=hashlib.sha256(self.LOCK).hexdigest())
        docker = FakeDocker({lock_check.LOCK_PATH: self.LOCK})
        code, _, got = self.run_check(entry, docker)
        self.assertEqual((code, got), (lock_check.OK, self.LOCK))
        # It reads the image by its digest and never a release asset.
        self.assertEqual(docker.calls[0], ["pull", "-q", entry["image"]])
        self.assertEqual(docker.calls[-1], ["rm", "-f", "cid123"])
        self.assertFalse(any("release" in " ".join(c) for c in docker.calls))

    def test_tampered_entry_hash_fails(self):
        entry = image_entry(lock_sha256="0" * 64)
        code, msg, _ = self.run_check(entry, FakeDocker({lock_check.LOCK_PATH: self.LOCK}))
        self.assertEqual(code, lock_check.MISMATCH, msg)

    def test_missing_file_with_a_recorded_hash_fails(self):
        code, _, _ = self.run_check(image_entry(lock_sha256="0" * 64), FakeDocker({}))
        self.assertEqual(code, lock_check.MISMATCH)

    def test_old_images_have_nothing_to_check(self):
        self.assertEqual(self.run_check(image_entry(), FakeDocker({}))[0], lock_check.ABSENT)
        self.assertEqual(self.run_check(image_entry(), FakeDocker({lock_check.LOCK_PATH: self.LOCK}))[0],
                         lock_check.ABSENT)

    def test_no_lock_sha256_never_touches_the_registry(self):
        # #476: a legacy entry is ABSENT whatever the registry does; it isn't pulled at all.
        for docker in (FakeDocker(pull_ok=False), FakeDocker(missing=True), FakeDocker()):
            code, _, _ = self.run_check(image_entry(), docker)
            self.assertEqual(code, lock_check.ABSENT)
            self.assertEqual(docker.calls, [])

    def test_registry_and_docker_errors_are_unavailable_not_a_mismatch(self):
        entry = image_entry(lock_sha256="0" * 64)
        for why, docker in [("pull", FakeDocker(pull_ok=False)), ("create", FakeDocker(create_ok=False)),
                            ("cp", FakeDocker(cp_error="Error response from daemon: i/o timeout")),
                            ("no docker", FakeDocker(missing=True))]:
            with self.subTest(why=why):
                code, msg, _ = self.run_check(entry, docker)
                self.assertEqual(code, lock_check.UNAVAILABLE, msg)
                self.assertIn("audit unavailable", msg)

    def test_a_verified_absence_or_difference_is_a_mismatch(self):
        entry = image_entry(lock_sha256=hashlib.sha256(self.LOCK).hexdigest())
        for docker in (FakeDocker({}), FakeDocker(cp_error="Error: No such container:path: cid123:/opt/bdh/x"),
                       FakeDocker({lock_check.LOCK_PATH: b"other==1.0\n"})):
            self.assertEqual(self.run_check(entry, docker)[0], lock_check.MISMATCH)

    def test_main_finds_the_version(self):
        lock_sha = hashlib.sha256(self.LOCK).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json"
            bc.dump_catalog(catalog_with(demo=[image_entry(version="2.0.0b1", channel="beta",
                                                           lock_sha256=lock_sha)]), path)
            code = lock_check.main(["demo", "v2.0.0b1", "-o", str(Path(tmp) / "l"), "--catalog", str(path)],
                                   run=FakeDocker({lock_check.LOCK_PATH: self.LOCK}))
            self.assertEqual(code, 0)
            # --digest-out: the digest promote.py records as promoted_digest, whatever the outcome.
            for docker in (FakeDocker({lock_check.LOCK_PATH: self.LOCK}), FakeDocker(pull_ok=False)):
                out = Path(tmp) / "digest"
                out.unlink(missing_ok=True)
                lock_check.main(["demo", "2.0.0b1", "-o", str(Path(tmp) / "l"), "--catalog", str(path),
                                 "--digest-out", str(out)], run=docker)
                self.assertEqual(out.read_text(), f"sha256:{'a' * 64}\n")
            with self.assertRaises(SystemExit):
                lock_check.main(["demo", "9.9", "-o", "x", "--catalog", str(path)], run=FakeDocker())


class AuditReportTest(unittest.TestCase):
    def test_newest_live_version_per_channel(self):
        catalog = catalog_with(
            demo=[image_entry(version="2.1.0b2", channel="beta"), image_entry(version="2.1.0b1", channel="beta"),
                  image_entry(version="2.0.0"), image_entry(version="1.9.0")],
            gone=[image_entry("gone", yanked=True)],
            newb=[image_entry("newb", version="0.1.0b1", channel="beta", yanked=True),
                  image_entry("newb", version="0.0.9")])
        picked = [(a, ch, e["version"]) for a, ch, e in audit_report.pick_entries(catalog)]
        self.assertEqual(picked, [("demo", "stable", "2.0.0"), ("demo", "beta", "2.1.0b2"),
                                  ("newb", "stable", "0.0.9")])

    def test_table(self):
        rows = [audit_report.row("demo", "beta", "2.1.0b2", {"status": "vulnerable", "findings": [
                    {"package": "urllib3", "version": "1.26.4", "id": "PYSEC-1"}], "excepted": []}),
                audit_report.row("x", "stable", "1.0", {"status": "clean", "fail": False, "excepted": [{}]}),
                audit_report.row("y", "stable", "1.0", {"status": "scan failed", "error": "OSV | down"})]
        md = audit_report.render(rows)
        self.assertIn("**1 of 3 locks clean**", md)
        self.assertIn("| demo | beta | 2.1.0b2 | vulnerable | 0 | urllib3 1.26.4 PYSEC-1 |", md)
        self.assertIn("OSV / down", md)


def fake_run(files=None, rc=0, calls=None):
    """Stands in for run_bounded: ``gh release download`` writes ``files``
    into its -D directory; ``gh api`` prints ``files['api']``."""
    def run(cmd, timeout, **kw):
        if calls is not None:
            calls.append(cmd)
        if cmd[:3] == ["gh", "release", "download"] and files and not rc:
            dest = Path(cmd[cmd.index("-D") + 1])
            for name, data in files.items():
                (dest / name).write_bytes(data)
        out = (files or {}).get("api", b"").decode()
        return subprocess.CompletedProcess(cmd, rc, out, "boom" if rc else "")
    return run


class AuditReportLocksTest(unittest.TestCase):
    """#476: the report audits the lock the catalogued image holds, and the
    runtime lock that built the base, never a mutable asset or main."""

    LOCK = b"urllib3==1.26.4 --hash=sha256:" + b"0" * 64 + b"\n"

    def entry(self, **kw):
        return image_entry(version="2.0.0", lock_sha256=hashlib.sha256(self.LOCK).hexdigest(), **kw)

    def test_a_matching_release_asset_is_used_without_the_image(self):
        docker = FakeDocker()
        with tempfile.TemporaryDirectory() as tmp:
            path, problem = audit_report.app_lock("o/r", self.entry(), tmp, 60,
                                                  run=fake_run({"bdh-lock.txt": self.LOCK}), docker=docker)
            self.assertEqual((path.read_bytes(), problem), (self.LOCK, None))
        self.assertEqual(docker.calls, [])

    def test_a_replaced_release_asset_is_not_audited(self):
        for files, rc in (({"bdh-lock.txt": b"urllib3==2.2.2 --hash=sha256:" + b"1" * 64 + b"\n"}, 0), ({}, 1)):
            with self.subTest(rc=rc), tempfile.TemporaryDirectory() as tmp:
                docker = FakeDocker({lock_check.LOCK_PATH: self.LOCK})
                path, problem = audit_report.app_lock("o/r", self.entry(), tmp, 60, run=fake_run(files, rc),
                                                      docker=docker)
                self.assertEqual(path.read_bytes(), self.LOCK, problem)
                self.assertEqual(docker.calls[0], ["pull", "-q", self.entry()["image"]])

    def test_no_authenticated_lock_is_not_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, problem = audit_report.app_lock("o/r", image_entry(), tmp, 60,
                                                  run=fake_run({"bdh-lock.txt": self.LOCK}), docker=FakeDocker())
            self.assertIsNone(path)
            self.assertIn("no authenticated lock", problem)
            # The image doesn't hold the recorded lock either: not clean.
            path, problem = audit_report.app_lock("o/r", self.entry(), tmp, 60, run=fake_run({}, 1),
                                                  docker=FakeDocker({lock_check.LOCK_PATH: b"x==1\n"}))
            self.assertIsNone(path)
            rows = audit_report.run_report([("demo", "stable", "1.0", lambda w, t: (None, "no authenticated lock"))],
                                           lambda *a: self.fail("scanned"), Path(tmp) / "out", 10, 5, 1)
        self.assertEqual(rows[0]["status"], "scan failed")

    def test_runtime_lock_is_the_one_that_built_the_base(self):
        pages = [[{"name": bc.digest(BASE1), "metadata": {"container": {"tags": ["hub-api-2", "sha-" + "c" * 40]}}},
                  {"name": bc.digest(BASE2), "metadata": {"container": {"tags": ["latest"]}}}]]
        commits = audit_report.runtime_commits(lambda path: pages)
        self.assertEqual(commits, {bc.digest(BASE1): "c" * 40})
        catalog = catalog_with(demo=[image_entry(base=BASE1)], other=[image_entry("other", base=BASE2)])
        jobs = audit_report.plan(catalog, commits)
        runtime = [j for j in jobs if j[0] == "(runtime base)"]
        self.assertEqual([j[2] for j in runtime], [f"sha-{'c' * 12}", bc.digest(BASE2)[7:19]])
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            path, _ = audit_report.runtime_lock("c" * 40, tmp, 60, run=fake_run({"api": b"x==1\n"}, calls=calls))
            self.assertEqual(path.read_text(), "x==1\n")
            self.assertTrue(calls[0][-1].endswith(f"runtime/requirements.txt?ref={'c' * 40}"), calls)
            # A base without a sha-<commit> tag can't be traced: not clean.
            self.assertEqual(runtime[1][3](Path(tmp), 60)[0], None)

    def stub_sdk(self, tmp, result):
        d = Path(tmp) / "sdk" / "builder"
        d.mkdir(parents=True)
        (d / "audit.py").write_text(
            "import json, sys\n"
            f"open({str(Path(tmp) / 'args')!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
            "out = sys.argv[sys.argv.index('--json-out') + 1]\n"
            f"open(out, 'w').write(json.dumps({result!r}))\n"
            f"sys.exit(1 if {result!r}.get('fail') else 0)\n")
        return d.parent

    def test_clean_means_it_would_pass_in_fail_mode(self):
        cases = [({"status": "clean", "fail": False, "excepted": []}, "clean"),
                 ({"status": "clean", "fail": True, "excepted": [],
                   "exception_problems": [{"problem": "expired"}]}, "bad exception"),
                 ({"status": "scan failed", "fail": True, "error": "OSV down"}, "scan failed")]
        for result, want in cases:
            with self.subTest(want=want), tempfile.TemporaryDirectory() as tmp:
                sdk = self.stub_sdk(tmp, result)
                lock = Path(tmp) / "lock.txt"
                lock.write_bytes(self.LOCK)
                got = audit_report.audit(sdk, "pip-audit", lock, "demo", "ex.json", tmp, 30)
                args = json.loads((Path(tmp) / "args").read_text())
                self.assertEqual(args[args.index("--mode") + 1], "fail")
                self.assertNotEqual(args[args.index("--context") + 1], "pr")
                self.assertEqual(audit_report.row("demo", "beta", "1", got)["status"], want)


@unittest.skipUnless(hasattr(os, "killpg"), "needs POSIX process groups")
class AuditReportBudgetTest(unittest.TestCase):
    """#476: bounded scans, a partial report after every row, unfinished rows failed."""

    def test_a_partial_report_is_written_after_every_row(self):
        snapshots = []
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"

            def scan(app, lock, work, timeout):
                snapshots.append(json.loads((out / "audit-report.json").read_text()))
                return {"status": "clean", "fail": False, "excepted": []}

            jobs = [(f"app{i}", "beta", "1", lambda w, t: (Path(__file__), None)) for i in range(3)]
            audit_report.run_report(jobs, scan, out, 30, 10, 1)
            final = (out / "audit-report.md").read_text()
        self.assertEqual([r["status"] for r in snapshots[0]], [audit_report.NOT_FINISHED] * 3)
        self.assertEqual([r["status"] for r in snapshots[2]], ["clean", "clean", audit_report.NOT_FINISHED])
        self.assertIn("**3 of 3 locks clean**", final)

    def test_scans_are_bounded_and_the_rest_fail_at_the_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdk = Path(tmp) / "sdk" / "builder"
            sdk.mkdir(parents=True)
            pids = Path(tmp) / "pids"
            (sdk / "audit.py").write_text(
                "import json, subprocess, sys, time\n"
                "app = sys.argv[sys.argv.index('--app') + 1]\n"
                "out = sys.argv[sys.argv.index('--json-out') + 1]\n"
                "if app.startswith('slow'):\n"
                "    child = subprocess.Popen(['sleep', '60'])\n"
                f"    open({str(pids)!r}, 'a').write(f'{{child.pid}}\\n')\n"
                "    time.sleep(60)\n"
                "open(out, 'w').write(json.dumps({'status': 'clean', 'fail': False, 'excepted': []}))\n")
            lock = Path(tmp) / "lock.txt"
            lock.write_text("x==1\n")

            def scan(app, path, work, timeout):
                return audit_report.audit(sdk.parent, "pip-audit", path, app, "ex.json", work, timeout)

            names = ["fast1", "slow1", "slow2", "slow3", "fast2"]
            jobs = [(n, "beta", "1", lambda w, t: (lock, None)) for n in names]
            started = time.monotonic()
            rows = audit_report.run_report(jobs, scan, Path(tmp) / "out", 3, 1, 1)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 6)
            status = {r["app"]: (r["status"], r["detail"]) for r in rows}
            self.assertEqual(status["fast1"][0], "clean")
            for n in ("slow1", "slow2", "slow3"):
                self.assertEqual(status[n][0], "scan failed")
                self.assertIn("timed out", status[n][1])
            self.assertEqual(status["fast2"][0], "scan failed")
            self.assertIn("budget ran out", status["fast2"][1])
            self.assertIn("**1 of 5 locks clean**", (Path(tmp) / "out" / "audit-report.md").read_text())
            # The scanner's own children die with it.
            time.sleep(0.2)
            for pid in pids.read_text().split():
                state = Path(f"/proc/{pid}/status")
                if state.exists():
                    self.assertIn("zombie", state.read_text())


if __name__ == "__main__":
    unittest.main()
