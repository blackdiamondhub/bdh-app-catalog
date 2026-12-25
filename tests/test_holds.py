"""holds.json: a held app's releases stay out of the catalog until a tested
version is admitted by its exact image digest (plan v16.3 section 5.3).

Planner: every run drops a held app, new versions and rebuilds alike, unless
admit names the version; only a hold dispatch naming exactly that app plans
it, and that run publishes as a manual handoff. validate.py enforces the
holds of the PR's base SHA (never the head's, never the merge ref's), and a
PR may not change holds.json and catalog.json together.
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import bdhcatalog as bc  # noqa: E402
import builder  # noqa: E402
import holds_at  # noqa: E402
import policy  # noqa: E402
import validate  # noqa: E402
from test_audit_workflows import step  # noqa: E402
from test_images import BASE1, BASE2, catalog_with, image_entry  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
REPO = f"{bc.ORG}/bdh-connector-smarthq"
D1, D2, DX = (f"sha256:{c * 64}" for c in "dea")
REASON = "M4: only the gated digest reaches beta"
HAS_BASH = shutil.which("bash") is not None
HAS_JQ = shutil.which("jq") is not None


def held(**admit):
    return {"smarthq": {"reason": REASON, "admit": dict(admit)}}


def smarthq(version="0.1.0b1", digest="d", **extra):
    entry = image_entry("smarthq", version=version, digest=digest, channel="beta", **extra)
    entry["wheel_url"] = (f"https://github.com/{REPO}/releases/download/v{version}/"
                          f"bdh_app_smarthq-{version}-py3-none-any.whl")
    return entry


def with_smarthq(catalog, *entries):
    out = json.loads(json.dumps(catalog))
    out["apps"]["smarthq"] = {"name": "GE SmartHQ", "description": "", "repo": REPO, "versions": list(entries)}
    return out


def named_base():
    """A catalog validate.main accepts as is (catalog_with's "Demo" is an id-derived name)."""
    catalog = catalog_with(demo=[image_entry()])
    catalog["apps"]["demo"]["name"] = "Demo Widgets"
    return catalog


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


class PlannerHoldTest(unittest.TestCase):
    """The plan with a held release present (smarthq v0.1.0b1, no admit row)."""

    def setUp(self):
        self.catalog = catalog_with(demo=[image_entry()])
        self.releases = {REPO: ["v0.1.0b1"], f"{bc.ORG}/bdh-app-demo": ["v2.1.0"]}

    def plan(self, apps=None, hold=False, holds=None, releases=None, catalog=None):
        return builder.plan(catalog or self.catalog, BASE1, releases or self.releases, apps,
                            holds=held() if holds is None else holds, hold=hold)

    def apps_in(self, items):
        return sorted((i["app"], i["tag"]) for i in items)

    def test_scheduled_run_drops_the_held_app(self):
        self.assertEqual(self.apps_in(self.plan()), [("demo", "v2.1.0")])

    def test_ordinary_dispatch_drops_the_held_app(self):
        self.assertEqual(self.apps_in(self.plan(apps=["demo"])), [("demo", "v2.1.0")])

    def test_dispatch_naming_the_app_without_hold_plans_nothing(self):
        for name in ("smarthq", "bdh-connector-smarthq", "bdh_connector_smarthq"):
            with self.subTest(name=name):
                self.assertEqual(self.plan(apps=[name]), [])

    def test_hold_dispatch_plans_it(self):
        items = self.plan(apps=["smarthq"], hold=True)
        self.assertEqual(self.apps_in(items), [("smarthq", "v0.1.0b1")])
        self.assertEqual(items[0]["reason"], "new")

    def test_without_holds_it_is_planned_as_before(self):
        self.assertEqual(self.apps_in(self.plan(holds={})), [("demo", "v2.1.0"), ("smarthq", "v0.1.0b1")])

    def test_hold_needs_exactly_one_held_app(self):
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.plan(hold=True)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.plan(apps=["smarthq", "demo"], hold=True)
        with self.assertRaisesRegex(ValueError, "not held"):
            self.plan(apps=["demo"], hold=True)

    def test_held_rebuilds_are_dropped_too(self):
        catalog = with_smarthq(self.catalog, smarthq())
        releases = {REPO: ["v0.1.0b1"]}
        # The base moved (BASE2): demo rebuilds, smarthq stays held.
        items = builder.plan(catalog, BASE2, releases, holds=held())
        self.assertEqual(self.apps_in(items), [("demo", "v2.0.0")])
        items = builder.plan(catalog, BASE2, releases, holds=held(**{"0.1.0b1": D1}))
        self.assertEqual(self.apps_in(items), [("demo", "v2.0.0"), ("smarthq", "v0.1.0b1")])
        items = builder.plan(catalog, BASE2, releases, ["smarthq"], holds=held(), hold=True)
        self.assertEqual([(i["app"], i["reason"]) for i in items], [("smarthq", "rebuild")])


class BetweenVersionsTest(unittest.TestCase):
    """R5-2: the hold is on the app; admission is per version and digest."""

    def setUp(self):
        self.catalog = catalog_with(demo=[image_entry()])

    def scheduled(self, tags, holds):
        return [(i["app"], i["tag"]) for i in builder.plan(self.catalog, BASE1, {REPO: tags}, holds=holds)]

    def test_rejected_b1_then_b2_then_admit_b2(self):
        # 0.1.0b1 failed its gates: no admit row, and it is the latest release.
        self.assertEqual(self.scheduled(["v0.1.0b1"], held()), [])
        # 0.1.0b2 is released: still held the moment it exists.
        self.assertEqual(self.scheduled(["v0.1.0b2"], held()), [])
        # Only 0.1.0b2 is admitted: an ordinary run plans 0.1.0b2 only.
        self.assertEqual(self.scheduled(["v0.1.0b2"], held(**{"0.1.0b2": D2})), [("smarthq", "v0.1.0b2")])
        self.assertEqual(self.scheduled(["v0.1.0b1"], held(**{"0.1.0b2": D2})), [])


class PlanCommandTest(unittest.TestCase):
    """builder.py plan reads --holds, records "hold", and fails closed on a bad file."""

    def run_plan(self, holds_text, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            cat = Path(tmp) / "catalog.json"
            bc.dump_catalog(catalog_with(demo=[image_entry()]), cat)
            hp = Path(tmp) / "holds.json"
            if holds_text is not None:
                hp.write_text(holds_text, encoding="utf-8")
            out = io.StringIO()
            with mock.patch.object(builder, "current_bases", return_value={bc.STABLE: BASE1, bc.BETA: BASE1}), \
                    mock.patch.object(builder, "app_repos", return_value=[REPO]), \
                    mock.patch.object(builder, "latest_releases", return_value=["v0.1.0b1"]), \
                    contextlib.redirect_stdout(out):
                builder.main(["plan", "--catalog", str(cat), "--holds", str(hp), *extra])
            return json.loads(out.getvalue())

    def test_plan_output(self):
        holds = policy.render(held())
        self.assertEqual(self.run_plan(holds)["include"], [])
        self.assertIs(self.run_plan(holds)["hold"], False)
        out = self.run_plan(holds, "--apps", "smarthq", "--hold")
        self.assertIs(out["hold"], True)
        self.assertEqual([i["app"] for i in out["include"]], ["smarthq"])
        self.assertEqual([i["app"] for i in self.run_plan(None)["include"]], ["smarthq"])  # no file: no holds

    def test_unreadable_holds_fail_closed(self):
        for bad in ("{", "[]\n", '{"smarthq": {"admit": {}}}\n', policy.render(held())[:-1]):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                self.run_plan(bad)


class ValidateHoldsTest(unittest.TestCase):
    def setUp(self):
        self.base = catalog_with(demo=[image_entry()])
        self.head = with_smarthq(self.base, smarthq())

    def errors(self, holds, head=None):
        return validate.check_holds(head or self.head, self.base, holds)

    def test_only_the_matching_admit_row_passes(self):
        self.assertIn("no admit row", "".join(self.errors(held())))
        self.assertIn("admit allows", "".join(self.errors(held(**{"0.1.0b1": DX}))))
        self.assertIn("no admit row", "".join(self.errors(held(**{"0.1.0b2": D1}))))
        self.assertEqual(self.errors(held(**{"0.1.0b1": D1})), [])

    def test_unheld_apps_and_untouched_versions_pass(self):
        self.assertEqual(self.errors({}), [])
        base = with_smarthq(self.base, smarthq())
        yanked = with_smarthq(self.base, smarthq(yanked=True))
        self.assertEqual(validate.check_holds(yanked, base, held()), [])
        rebuilt = with_smarthq(self.base, smarthq(digest="e", base=BASE2))
        self.assertTrue(validate.check_holds(rebuilt, base, held()))
        self.assertTrue(validate.check_holds(rebuilt, base, held(**{"0.1.0b1": D1})))
        self.assertEqual(validate.check_holds(rebuilt, base, held(**{"0.1.0b1": D2})), [])

    def test_promotion_needs_admission(self):
        # promote.py flips only the channel of the same image: that makes it installable on stable hubs.
        base = with_smarthq(self.base, smarthq())
        stable = smarthq()
        stable["channel"] = "stable"
        promoted = with_smarthq(self.base, stable)
        self.assertIn("no admit row", "".join(validate.check_holds(promoted, base, held())))
        self.assertIn("admit allows", "".join(validate.check_holds(promoted, base, held(**{"0.1.0b1": DX}))))
        self.assertIn("no admit row",
                      "".join(validate.check_holds(promoted, base, held(**{"0.1.0b2": D1}))))
        self.assertEqual(validate.check_holds(promoted, base, held(**{"0.1.0b1": D1})), [])

    def test_unyank_needs_admission_yank_and_metadata_do_not(self):
        yanked = with_smarthq(self.base, smarthq(yanked=True))
        live = with_smarthq(self.base, smarthq())
        self.assertIn("no admit row", "".join(validate.check_holds(live, yanked, held())))
        self.assertIn("admit allows", "".join(validate.check_holds(live, yanked, held(**{"0.1.0b1": DX}))))
        self.assertEqual(validate.check_holds(live, yanked, held(**{"0.1.0b1": D1})), [])
        # Safety yanks and metadata-only edits stay free.
        self.assertEqual(validate.check_holds(yanked, live, held()), [])
        noted = smarthq()
        noted["changelog"] = "Fixes a crash."
        self.assertEqual(validate.check_holds(with_smarthq(self.base, noted), live, held()), [])
        still_yanked = smarthq(yanked=True)
        still_yanked["changelog"] = "Yanked: crash on start."
        self.assertEqual(validate.check_holds(with_smarthq(self.base, still_yanked), yanked, held()), [])

    def test_both_files_in_one_change_fail(self):
        self.assertTrue(validate.check_holds_unchanged(self.head, self.base, {}, held()))
        self.assertEqual(validate.check_holds_unchanged(self.base, self.base, {}, held()), [])
        self.assertEqual(validate.check_holds_unchanged(self.head, self.base, held(), held()), [])

    def test_schema(self):
        for good in ({}, held(), held(**{"0.1.0b1": D1, "0.1.0b2": D2})):
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "holds.json"
                p.write_text(policy.render(good), encoding="utf-8")
                self.assertEqual(policy.load_holds(p), (good, []))
        bad = [
            {"smarthq": {"reason": REASON}},
            {"smarthq": {"reason": "short", "admit": {}}},
            {"smarthq": {"reason": REASON, "admit": {"0.1.0b1": "d" * 64}}},
            {"smarthq": {"reason": REASON, "admit": {"latest": D1}}},
            {"smarthq": {"reason": REASON, "admit": {}, "lifted": True}},
            {"Bad-Id": {"reason": REASON, "admit": {}}},
            {"zeta": {"reason": REASON, "admit": {}}, "alpha": {"reason": REASON, "admit": {}}},
            {"smarthq": {"reason": REASON, "admit": {"0.1.0b2": D2, "0.1.0b1": D1}}},
        ]
        for data in bad:
            with self.subTest(data=data), tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "holds.json"
                p.write_text(policy.render(data), encoding="utf-8")
                self.assertTrue(policy.load_holds(p)[1])

    def test_repo_file_is_valid_and_checked_with_the_policy_files(self):
        self.assertEqual(policy.load_holds(policy.HOLDS)[1], [])
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("egress-baseline.json", "audit-exceptions.json"):
                shutil.copy(ROOT / name, Path(tmp) / name)
            (Path(tmp) / "holds.json").write_text("[]\n", encoding="utf-8")
            self.assertTrue(any("holds.json" in e for e in policy.check_all(self.base, tmp)[0]))


class ValidateCommandTest(unittest.TestCase):
    """validate.py main: --holds from the base decides; the head's holds.json never does."""

    def run_validate(self, head_holds, base_holds, head=None, base_holds_prev=None):
        base = named_base()
        head = head or with_smarthq(base, smarthq())
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            bc.dump_catalog(head, t / "catalog.json")
            bc.dump_catalog(base, t / "base.json")
            (t / "holds.json").write_text(policy.render(head_holds), encoding="utf-8")
            (t / "base-holds.json").write_text(policy.render(base_holds), encoding="utf-8")
            args = [str(t / "catalog.json"), "--base", str(t / "base.json"), "--holds", str(t / "base-holds.json")]
            if base_holds_prev is not None:
                (t / "prev.json").write_text(policy.render(base_holds_prev), encoding="utf-8")
                args += ["--base-holds", str(t / "prev.json")]
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = validate.main(args)
            return rc, out.getvalue()

    def test_pr_that_removes_its_own_hold_fails(self):
        rc, out = self.run_validate({}, held())
        self.assertEqual(rc, 1)
        self.assertIn("no admit row", out)

    def test_pr_that_admits_itself_fails(self):
        rc, out = self.run_validate(held(**{"0.1.0b1": D1}), held())
        self.assertEqual(rc, 1)
        self.assertIn("no admit row", out)

    def test_pr_touching_both_files_fails_even_when_admitted(self):
        admitted = held(**{"0.1.0b1": D1})
        rc, out = self.run_validate({**admitted, "zz_other": {"reason": REASON, "admit": {}}}, admitted)
        self.assertEqual(rc, 1)
        self.assertIn("same PR", out)

    def test_admitted_by_the_base_passes(self):
        admitted = held(**{"0.1.0b1": D1})
        self.assertEqual(self.run_validate(admitted, admitted)[0], 0)
        # A holds PR merged after the merge commit's base: --holds (event base) admits, and
        # the head's holds.json equals the --base commit's, so nothing "changed".
        self.assertEqual(self.run_validate(held(), admitted, base_holds_prev=held())[0], 0)

    def test_holds_only_pr_passes(self):
        base = named_base()
        self.assertEqual(self.run_validate(held(), {}, head=base)[0], 0)


@unittest.skipUnless(HAS_BASH, "needs bash")
class WorkflowBaseShaTest(unittest.TestCase):
    """validate.yml's "Base holds" step, run as written, in a fixture repo
    whose PR head (and merge ref) differ from the base: the hold is read
    from the event's base SHA."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo = self.repo = self.tmp / "repo"
        shutil.copytree(ROOT / "scripts", repo / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "schema", repo / "schema")
        for name in ("egress-baseline.json", "audit-exceptions.json"):
            shutil.copy(ROOT / name, repo / name)
        base = named_base()
        bc.dump_catalog(base, repo / "catalog.json")
        (repo / "holds.json").write_text(policy.render(held()), encoding="utf-8")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "base: smarthq held")
        self.base_sha = git(repo, "rev-parse", "HEAD")
        # The PR: lift the hold and add the entry in one go.
        git(repo, "switch", "-qc", "pr")
        (repo / "holds.json").write_text("{}\n", encoding="utf-8")
        bc.dump_catalog(with_smarthq(base, smarthq()), repo / "catalog.json")
        git(repo, "commit", "-qam", "lift the hold and add smarthq")
        # GitHub's merge ref: base first, the PR second.
        git(repo, "switch", "-q", "--detach", self.base_sha)
        git(repo, "merge", "-q", "--no-ff", "-m", "merge", "pr")

    def run_step(self, event="pull_request", base_sha=None, before=""):
        runner = self.tmp / "runner"
        runner.mkdir(exist_ok=True)
        genv = runner / "env"
        genv.write_text("")
        env = {**os.environ, "EVENT": event, "BASE_SHA": base_sha or self.base_sha, "BEFORE": before,
               "RUNNER_TEMP": str(runner), "GITHUB_ENV": str(genv)}
        r = subprocess.run(["bash", "-e", "-c", step("validate.yml", "Base holds")], cwd=self.repo, env=env,
                           capture_output=True, text=True)
        args = genv.read_text().strip().removeprefix("HOLDS_ARGS=").split()
        return r, args, runner

    def validate(self, args, runner):
        subprocess.run(["bash", "-c", f'git show HEAD^1:catalog.json > "{runner}/base.json"'], cwd=self.repo, check=True)
        return subprocess.run([sys.executable, "scripts/validate.py", "catalog.json", "--base",
                               str(runner / "base.json"), *args], cwd=self.repo, capture_output=True, text=True)

    def test_hold_comes_from_the_base_sha_not_the_merge_ref(self):
        self.assertEqual(json.loads((self.repo / "holds.json").read_text()), {})  # the merge ref lifted it
        r, args, runner = self.run_step()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads((runner / "holds.json").read_text()), held())
        v = self.validate(args, runner)
        self.assertEqual(v.returncode, 1, v.stdout)
        self.assertIn("no admit row", v.stdout)
        self.assertIn("same PR", self.validate_both(args, runner))

    def validate_both(self, args, runner):
        """With an admitting base, the both-files rule still fails it."""
        (runner / "holds.json").write_text(policy.render(held(**{"0.1.0b1": D1})), encoding="utf-8")
        return self.validate(args, runner).stdout

    def test_push_uses_the_commit_before(self):
        r, args, runner = self.run_step(event="push", before=self.base_sha)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads((runner / "holds.json").read_text()), held())

    def test_unknown_base_sha_fails_closed(self):
        r, _, _ = self.run_step(base_sha="0" * 40)
        self.assertNotEqual(r.returncode, 0)

    def test_scheduled_runs_enforce_nothing(self):
        r, args, _ = self.run_step(event="schedule")
        self.assertEqual((r.returncode, args), (0, []))

    def test_commit_before_holds_json_holds_nothing(self):
        git(self.repo, "switch", "-q", "--orphan", "old")
        (self.repo / "x").write_text("x")
        git(self.repo, "add", "x")
        git(self.repo, "commit", "-qm", "old")
        out = self.tmp / "h.json"
        holds_at.main([git(self.repo, "rev-parse", "HEAD"), "-o", str(out), "-C", str(self.repo)])
        self.assertEqual(out.read_text(), "{}\n")


@unittest.skipUnless(HAS_BASH and HAS_JQ, "needs bash and jq")
class PublishHandoffStepTest(unittest.TestCase):
    """build.yml's publish step: a hold plan always publishes with --handoff."""

    def run_publish(self, hold, have_token="true"):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "plan").mkdir()
            (t / "plan" / "plan.json").write_text(json.dumps({"hold": hold, "include": []}))
            (t / "scripts").mkdir()
            (t / "scripts" / "publish.py").write_text("import sys; print(' '.join(sys.argv[1:]))\n")
            env = {**os.environ, "HAVE_PR_TOKEN": have_token, "GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "1"}
            r = subprocess.run(["bash", "-e", "-c", step("build.yml", "Publish catalog PRs")], cwd=t, env=env,
                               capture_output=True, text=True, check=True)
            return r.stdout.split()

    def test_hold_plan_is_a_handoff(self):
        self.assertIn("--handoff", self.run_publish(True))
        self.assertNotIn("--handoff", self.run_publish(False))
        self.assertIn("--handoff", self.run_publish(False, have_token="false"))

    def test_plan_step_passes_holds_and_hold(self):
        text = (ROOT / ".github/workflows/build.yml").read_text()
        self.assertIn('holds_at.py "$main_sha"', text)
        self.assertIn('[ "$HOLD" = true ] && args+=(--hold)', text)
        self.assertIn("HOLD: ${{ inputs.hold }}", text)


if __name__ == "__main__":
    unittest.main()
