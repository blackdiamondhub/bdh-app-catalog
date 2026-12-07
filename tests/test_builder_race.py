"""Concurrent builder runs (bdh-app-catalog#437): run-owned branches, the
plan's originals, the exact/ready/conflict comparison, the Builder-* trailer
check and publish.py against a real bare remote with a fake GitHub."""
import copy
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdhcatalog as bc  # noqa: E402
import builder  # noqa: E402
import promote  # noqa: E402
import promotion_gate  # noqa: E402
import publish  # noqa: E402
import validate  # noqa: E402
from test_images import BASE1, BASE2, image_entry  # noqa: E402

BASE3 = f"{bc.BASE_REPO}@sha256:{'3' * 64}"
BASES = {bc.STABLE: BASE2, bc.BETA: BASE3}


def hexd(n):
    # Never all one character, so never one of the seed digests ('1' * 64, ...).
    return f"{n:04x}" * 16


def app_of(app_id, versions, name=None):
    # Real names: the catalog rejects names made up from the id.
    return {"name": name or f"{app_id.title()} Pro", "description": "", "repo": f"{bc.ORG}/bdh-app-{app_id}",
            "versions": versions}


def fleet(n=29):
    """n stable apps (app01..) and radiant, a beta, all on the old base BASE1."""
    apps = {f"app{i:02d}": app_of(f"app{i:02d}", [image_entry(f"app{i:02d}", "1.0.0", "1", channel="stable")])
            for i in range(1, n + 1)}
    apps["radiant"] = app_of("radiant", [image_entry("radiant", "1.1.0b1", "2", channel="beta")],
                             name="Radiant Heat")
    return {"schema": 1, "apps": apps}


def rebuilt(catalog, item, n, run=1):
    """The built item a matrix job would upload for plan ``item``."""
    app_id, version = item["app"], item["tag"][1:]
    app = catalog["apps"][app_id]
    cur = next(v for v in app["versions"] if v["version"] == version)
    entry = {**cur, "image": f"{bc.image_repo(app_id)}@sha256:{hexd(n)}", "base": item["base"],
             "build": f"gh-{run}.1", "built_at": "2026-12-05T02:00:00Z",
             "attestation": {"url": f"https://github.com/{bc.CATALOG_REPO}/attestations/{run}{n}",
                             "signer_workflow": bc.BUILDER_WORKFLOW}}
    return {"app_id": app_id, "entry": entry, "name_given": False, "icon_known": False,
            "app": {k: app[k] for k in ("name", "description", "repo")},
            "reason": "rebuild", "planned": item}


def new_built(app_id, version, n, base=BASE2, name=None):
    entry = image_entry(app_id, version, base=base, channel=bc.channel_for(version))
    entry["image"] = f"{bc.image_repo(app_id)}@sha256:{hexd(n)}"
    repo = f"{bc.ORG}/bdh-app-{app_id}"
    planned = {"repo": repo, "tag": f"v{version}", "app": app_id, "reason": "new", "base": base}
    return {"app_id": app_id, "entry": entry, "name_given": bool(name), "icon_known": False,
            "app": {"name": name or f"{app_id.title()} Pro", "description": "", "repo": repo},
            "reason": "new", "planned": planned}


def run_git(cwd, *args, input=None):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd,
                       capture_output=True, text=True, input=input)
    if r.returncode:
        raise AssertionError(f"git {args}: {r.stderr}")
    return r.stdout.strip()


class World:
    """A bare 'origin', the publisher's checkout and an admin clone for interlopers."""

    def __init__(self, tmp, catalog):
        tmp = Path(tmp)
        self.bare = tmp / "origin.git"
        run_git(tmp, "init", "-q", "--bare", str(self.bare))
        run_git(self.bare, "symbolic-ref", "HEAD", "refs/heads/main")
        self.admin = tmp / "admin"
        run_git(tmp, "clone", "-q", str(self.bare), str(self.admin))
        bc.dump_catalog(catalog, self.admin / "catalog.json")
        run_git(self.admin, "add", "catalog.json")
        run_git(self.admin, "commit", "-q", "-m", "seed")
        run_git(self.admin, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.work = tmp / "work"
        run_git(tmp, "clone", "-q", str(self.bare), str(self.work))

    def sha(self, ref="refs/heads/main"):
        r = subprocess.run(["git", "rev-parse", "-q", "--verify", ref], cwd=self.bare, capture_output=True, text=True)
        return r.stdout.strip() or None

    def catalog(self, ref="refs/heads/main"):
        return json.loads(run_git(self.bare, "show", f"{ref}:catalog.json"))

    def commit(self, fn, message="interloper", parent="origin/main"):
        run_git(self.admin, "fetch", "-q", "origin")
        run_git(self.admin, "checkout", "-q", "-f", "--detach", parent)
        cat = bc.load_catalog(self.admin / "catalog.json")
        fn(cat)
        bc.dump_catalog(cat, self.admin / "catalog.json")
        run_git(self.admin, "commit", "-q", "-a", "--allow-empty", "-F", "-", input=message)
        sha = run_git(self.admin, "rev-parse", "HEAD")
        # Keep it reachable in origin, so tests can read it there.
        run_git(self.admin, "push", "-q", "origin", f"{sha}:refs/scratch/{sha}")
        return sha

    def edit_main(self, fn, message="interloper"):
        sha = self.commit(fn, message)
        run_git(self.admin, "push", "-q", "origin", f"{sha}:refs/heads/main")
        return sha

    def push_branch(self, branch, sha):
        run_git(self.admin, "push", "-q", "-f", "origin", f"{sha}:refs/heads/{branch}")

    def message(self, ref):
        return run_git(self.bare, "log", "-1", "--format=%B", ref)


class FakeGitHub:
    """GitHub as the publisher sees it: strict required check (validate,
    including check_builder), squash auto-merge, no update-branch."""

    def __init__(self, world):
        self.w = world
        self.prs = {}
        self.runs = {}
        self.calls = []
        self.hooks = []  # called with (gh, number, poll) at the start of each pr_view
        self.hold = False  # never merge
        self.polls = 0
        self.errors = {}
        self.close_fails = set()  # PR numbers that stay open when closed
        self.timeouts = []

    def pr_create(self, branch, title, body, timeout=None):
        self.timeouts.append(timeout)
        n = 100 + len(self.prs)
        self.prs[n] = {"number": n, "branch": branch, "title": title, "body": body, "state": "OPEN", "armed": False}
        self.calls.append(("create", branch))
        return n, f"https://github.com/x/y/pull/{n}"

    def pr_arm(self, number, timeout=None):
        self.calls.append(("arm", number))
        self.timeouts.append(timeout)
        self.prs[number]["armed"] = True

    def pr_close(self, number, left=None):
        # Like gh pr close without --delete-branch: the branch stays.
        self.calls.append(("close", number))
        pr = self.prs[number]
        if pr["state"] == "OPEN" and number not in self.close_fails:
            pr["state"], pr["armed"] = "CLOSED", False
        return pr["state"]

    def pr_view(self, number, timeout=None):
        self.polls += 1
        self.timeouts.append(timeout)
        for hook in list(self.hooks):
            hook(self, number, self.polls)
        pr = self.prs[number]
        head = self.w.sha(f"refs/heads/{pr['branch']}")
        view = {"state": pr["state"], "headRefOid": head, "autoMergeRequest": {} if pr["armed"] else None,
                "statusCheckRollup": [], "mergeStateStatus": "UNKNOWN"}
        if pr["state"] != "OPEN":
            return view
        main = self.w.sha()
        if run_git(self.w.bare, "rev-parse", f"{head}^") != main:
            view["mergeStateStatus"] = "BEHIND"
            return view
        cat, base = self.w.catalog(head), self.w.catalog(main)
        errors = (validate.check_immutable(cat, base) + validate.check_pr(cat, base)
                  + validate.check_builder(cat, base, pr["branch"], self.w.message(head)))
        if errors:
            self.errors[number] = errors
            view["statusCheckRollup"] = [{"name": "validate", "conclusion": "FAILURE"}]
            return view
        view["statusCheckRollup"] = [{"name": "validate", "conclusion": "SUCCESS"}]
        view["mergeStateStatus"] = "CLEAN"
        if pr["armed"] and not self.hold:
            run_git(self.w.bare, "update-ref", "refs/heads/main", head)
            run_git(self.w.bare, "update-ref", "-d", f"refs/heads/{pr['branch']}")
            pr["state"] = view["state"] = "MERGED"
        return view

    def open_builder_prs(self, timeout=None):
        return [{"number": n, "headRefName": p["branch"], "body": p["body"],
                 "headRefOid": self.w.sha(f"refs/heads/{p['branch']}") or p.get("oid")}
                for n, p in self.prs.items() if p["state"] == "OPEN" and p["branch"].startswith("builder/")]

    def run(self, run_id, timeout=None):
        return self.runs.get(run_id)


class Clock:
    def __init__(self):
        self.t = 0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def publisher(world, gh, run_id=1, attempt=1, handoff=False, budget=1800):
    clock = Clock()
    logs = []
    pub = publish.Publisher(publish.Git(world.work), gh, run_id, attempt, handoff, budget,
                            sleep=clock.sleep, clock=clock, log=logs.append,
                            server="https://github.com", repo=bc.CATALOG_REPO)
    pub.logs = logs
    return pub


def quiet(fn, *args):
    with redirect_stdout(io.StringIO()):
        return fn(*args)


class ItemStateTest(unittest.TestCase):
    def setUp(self):
        self.main = fleet(2)
        item = next(i for i in builder.plan(self.main, BASES, {}) if i["app"] == "app01")
        self.item = item
        self.built = rebuilt(self.main, item, 0xA1)

    def state(self, catalog, built=None):
        built = built or self.built
        return builder.item_state(catalog, built, built["planned"])[0]

    def test_plan_records_what_the_rebuild_overwrites(self):
        self.assertEqual(self.item["from"], {**{f: self.main["apps"]["app01"]["versions"][0].get(f)
                                                for f in bc.REBUILD_FIELDS}, "channel": "stable"})
        matrix = [{k: v for k, v in i.items() if k != "from"} for i in builder.plan(self.main, BASES, {})]
        self.assertTrue(all(set(i) == {"repo", "tag", "app", "reason", "base"} for i in matrix))

    def test_rebuild_ready_exact_and_conflicts(self):
        self.assertEqual(self.state(self.main), builder.READY)
        done = copy.deepcopy(self.main)
        builder.apply(done, [self.built])
        self.assertEqual(self.state(done), builder.EXACT)
        for field, value in (("image", f"{bc.image_repo('app01')}@sha256:{hexd(0xEE)}"), ("base", BASE3),
                             ("build", "gh-9.1"), ("built_at", "2026-12-05T03:00:00Z"),
                             ("attestation", {"url": "x", "signer_workflow": bc.BUILDER_WORKFLOW})):
            moved = copy.deepcopy(self.main)
            moved["apps"]["app01"]["versions"][0][field] = value
            self.assertEqual(self.state(moved), builder.CONFLICT, field)

    def test_original_metadata_unchanged_vs_concurrent_edit(self):
        # Unrelated fields of the same version (a changelog edit) and other apps don't matter...
        edited = copy.deepcopy(self.main)
        edited["apps"]["app01"]["versions"][0]["changelog"] = "fixed typo"
        edited["apps"]["app02"]["versions"][0]["image"] = f"{bc.image_repo('app02')}@sha256:{hexd(0x77)}"
        self.assertEqual(self.state(edited), builder.READY)
        # ...but a concurrent rebuild of the same version does, even onto the same base.
        concurrent = copy.deepcopy(self.main)
        builder.apply(concurrent, [rebuilt(self.main, self.item, 0xB2, run=2)])
        self.assertEqual(self.state(concurrent), builder.CONFLICT)

    def test_promotion_between_plan_and_publish_is_a_conflict(self):
        catalog = fleet(1)
        item = next(i for i in builder.plan(catalog, BASES, {}) if i["app"] == "radiant")
        built = rebuilt(catalog, item, 0xC3)
        self.assertEqual(builder.item_state(catalog, built, item)[0], builder.READY)
        promoted = copy.deepcopy(catalog)
        promote.promote(promoted, "radiant", "1.1.0b1")
        state, reason = builder.item_state(promoted, built, item)
        self.assertEqual(state, builder.CONFLICT)
        self.assertIn("channel changed", reason)
        # Even when the image fields match (someone applied the same build), a channel change is no skip.
        builder.apply(promoted, [built])
        self.assertEqual(builder.item_state(promoted, built, item)[0], builder.CONFLICT)

    def test_new_version_states_and_curated_name(self):
        main = fleet(1)
        b = new_built("cameras", "2.0.0", 0xD4, name="Cameras Plus")
        self.assertEqual(self.state(main, b), builder.READY)
        added = copy.deepcopy(main)
        builder.apply(added, [b])
        self.assertEqual(self.state(added, b), builder.EXACT)
        # Same version and image, but the curated name isn't what was asked for: no skip.
        renamed = copy.deepcopy(added)
        renamed["apps"]["cameras"]["name"] = "Cameras"
        self.assertEqual(self.state(renamed, b), builder.CONFLICT)
        # Same image, promoted to another channel since: no skip either.
        beta = new_built("cameras", "2.1.0b1", 0xD5)
        with_beta = copy.deepcopy(main)
        builder.apply(with_beta, [beta])
        self.assertEqual(self.state(with_beta, beta), builder.EXACT)
        promote.promote(with_beta, "cameras", "2.1.0b1")
        self.assertEqual(self.state(with_beta, beta), builder.CONFLICT)
        # A different build of the version, or a newer version since: conflict.
        other = copy.deepcopy(main)
        builder.apply(other, [new_built("cameras", "2.0.0", 0xD6, name="Cameras Plus")])
        self.assertEqual(self.state(other, b), builder.CONFLICT)
        newer = copy.deepcopy(main)
        builder.apply(newer, [new_built("cameras", "2.0.1", 0xD7)])
        self.assertEqual(self.state(newer, new_built("cameras", "2.0.0", 0xD4)), builder.CONFLICT)


class TrailerCheckTest(unittest.TestCase):
    def setUp(self):
        self.base = fleet(2)
        items = [i for i in builder.plan(self.base, BASES, {}) if i["reason"] == "rebuild" and i["app"] != "radiant"]
        self.built = [rebuilt(self.base, i, 0xA0 + n) for n, i in enumerate(items)]
        self.catalog = copy.deepcopy(self.base)
        builder.apply(self.catalog, self.built)
        self.branch = f"builder/base-{'2' * 12}-r7-a2"
        self.msg = "Rebuild\n\n" + publish.trailers(7, 2, self.built)

    def check(self, catalog=None, branch=None, msg=None, base=None):
        return validate.check_builder(catalog or self.catalog, base or self.base, branch or self.branch,
                                      self.msg if msg is None else msg)

    def test_valid_rebuild_and_new(self):
        self.assertEqual(self.check(), [])
        b = new_built("cameras", "2.0.0", 0xD4)
        cat = copy.deepcopy(self.base)
        builder.apply(cat, [b])
        self.assertEqual(validate.check_builder(cat, self.base, "builder/cameras-2.0.0-r8-a1",
                                                "cameras 2.0.0\n\n" + publish.trailers(8, 1, [b])), [])

    def test_other_branches_are_not_checked(self):
        self.assertEqual(validate.check_builder(self.catalog, self.base, "promote/demo-1.0.0", ""), [])
        self.assertEqual(validate.check_builder(self.catalog, self.base, "", ""), [])

    def test_legacy_and_mismatched_runs(self):
        self.assertIn("not a run-owned", self.check(branch=f"builder/base-{'2' * 12}")[0])
        self.assertTrue(any("exactly one" in e for e in self.check(branch=f"builder/base-{'2' * 12}-r8-a2")))
        self.assertTrue(any("exactly one" in e for e in self.check(msg=self.msg + "\nBuilder-Run: 7-a2")))
        self.assertTrue(any("exactly one" in e for e in self.check(msg=self.msg.replace("Builder-Run: 7-a2\n", ""))))

    def test_malformed_unknown_and_duplicate_trailers(self):
        item = next(line for line in self.msg.splitlines() if line.startswith("Builder-Item"))
        self.assertTrue(any("listed twice" in e for e in self.check(msg=self.msg + "\n" + item)))
        self.assertTrue(any("malformed" in e for e in self.check(msg=self.msg + "\nBuilder-Item: rebuild x@1 image=nope")))
        self.assertTrue(any("malformed" in e for e in self.check(msg=self.msg + f"\nBuilder-Item: new x@1 image=sha256:{'a' * 64} base=sha256:{'b' * 64}")))
        self.assertTrue(any("unknown trailer" in e for e in self.check(msg=self.msg + "\nBuilder-Owner: me")))
        self.assertTrue(any("Builder-Handoff" in e for e in self.check(msg=self.msg + "\nBuilder-Handoff: auto")))
        self.assertEqual(self.check(msg=self.msg + "\nBuilder-Handoff: manual"), [])

    def test_changes_outside_the_items_fail(self):
        # A version removed, another app touched, an item left out.
        removed = copy.deepcopy(self.catalog)
        removed["apps"]["radiant"]["versions"][0]["yanked"] = "x"
        self.assertTrue(any("not one of this run's items" in e for e in self.check(catalog=removed)))
        self.assertTrue(any("listed in Builder-Item but not changed" in e for e in self.check(catalog=self.base)))
        renamed = copy.deepcopy(self.catalog)
        renamed["apps"]["radiant"]["name"] = "Radiant"
        self.assertTrue(any("app fields changed" in e for e in self.check(catalog=renamed)))

    def test_rebuild_may_only_change_its_image_fields(self):
        promoted = copy.deepcopy(self.catalog)
        promoted["apps"]["app01"]["versions"][0]["changelog"] = "edited"
        self.assertTrue(any("not changelog" in e for e in self.check(catalog=promoted)))
        wrong = copy.deepcopy(self.catalog)
        wrong["apps"]["app01"]["versions"][0]["image"] = f"{bc.image_repo('app01')}@sha256:{hexd(0x55)}"
        self.assertTrue(any("the trailer says" in e for e in self.check(catalog=wrong)))
        wrong = copy.deepcopy(self.catalog)
        wrong["apps"]["app01"]["versions"][0]["base"] = BASE3
        self.assertTrue(any("base is" in e for e in self.check(catalog=wrong)))

    def test_validate_main_reads_the_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, b, m = Path(tmp, "c.json"), Path(tmp, "b.json"), Path(tmp, "m.txt")
            bc.dump_catalog(self.catalog, c)
            bc.dump_catalog(self.base, b)
            m.write_text(self.msg, encoding="utf-8")
            args = [str(c), "--base", str(b), "--pr", "--head-message", str(m)]
            self.assertEqual(quiet(validate.main, args + ["--head-ref", self.branch]), 0)
            self.assertEqual(quiet(validate.main, args + ["--head-ref", f"builder/base-{'2' * 12}"]), 1)


class Race435Test(unittest.TestCase):
    """The SDK 0.63.0 stable rebuild: run 1 opened a 29-app rebuild PR; a
    promote merged first; run 2 (apps=radiant) reused run 1's branch and
    force-pushed radiant alone, and #435 merged without the 29."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.w = World(self.tmp.name, fleet())
        self.gh = FakeGitHub(self.w)
        main = self.w.catalog()
        self.items = builder.plan(main, BASES, {})
        self.stable = [i for i in self.items if i["base"] == BASE2]
        self.assertEqual(len(self.stable), 29)
        self.group = [rebuilt(main, i, n + 1) for n, i in enumerate(self.stable)]

    def promote_radiant(self, gh=None, number=None, poll=1):
        if poll == 1:
            self.w.edit_main(lambda c: promote.promote(c, "radiant", "1.1.0b1"), "radiant 1.1.0b1 to stable")

    def on_base2(self, catalog):
        return sorted(a for a, app in catalog["apps"].items() if app["versions"][0]["base"] == BASE2)

    def test_run_1_regenerates_after_the_promote_and_keeps_all_29(self):
        self.gh.hooks.append(self.promote_radiant)
        pub = publisher(self.w, self.gh)
        self.assertEqual(quiet(pub.publish, [self.group]), [])
        main = self.w.catalog()
        self.assertEqual(self.on_base2(main), [f"app{i:02d}" for i in range(1, 30)])
        self.assertEqual(main["apps"]["radiant"]["versions"][0]["channel"], "stable")
        self.assertTrue(any("regenerated" in line for line in pub.logs))
        branch = f"builder/base-{'2' * 12}-r1-a1"
        self.assertEqual(self.gh.calls[0], ("create", branch))
        self.assertIsNone(self.w.sha(f"refs/heads/{branch}"))
        # Run 2 starts after run 1 (concurrency), plans from main and rebuilds radiant on its own branch.
        main = self.w.catalog()
        item = [i for i in builder.plan(main, BASES, {}, apps=["radiant"])]
        self.assertEqual([(i["app"], i["base"]) for i in item], [("radiant", BASE2)])
        pub2 = publisher(self.w, self.gh, run_id=2)
        self.assertEqual(quiet(pub2.publish, [[rebuilt(main, item[0], 0x99, run=2)]]), [])
        self.assertEqual(self.gh.calls[-2][0], "create")
        self.assertEqual(self.gh.calls[-2][1], f"builder/base-{'2' * 12}-r2-a1")
        self.assertEqual(len(self.on_base2(self.w.catalog())), 30)

    def test_run_2_cannot_take_over_run_1s_branch(self):
        self.gh.hold = True
        pub = publisher(self.w, self.gh, budget=60)
        quiet(pub.publish, [self.group])
        # Replay the old builder: run 2 commits radiant alone onto run 1's branch.
        main = self.w.catalog()
        radiant = rebuilt(main, {"app": "radiant", "tag": "v1.1.0b1", "base": BASE3}, 0x99, run=2)
        branch = f"builder/base-{'2' * 12}-r1-a1"

        def only_radiant(c):
            builder.apply(c, [radiant])

        # Its own trailers don't match run 1's branch; run 1's trailers don't match the change.
        for msg, expect in (("Rebuild radiant\n\n" + publish.trailers(2, 1, [radiant]), "exactly one"),
                            ("Rebuild\n\n" + publish.trailers(1, 1, self.group), "not one of this run's items")):
            sha = self.w.commit(only_radiant, msg)
            errors = validate.check_builder(self.w.catalog(sha), self.w.catalog(), branch, self.w.message(sha))
            self.assertTrue(any(expect in e for e in errors), errors)
        # And the publisher itself never pushes over a branch it didn't write.
        g = publish.Git(self.w.work)
        g.fetch_main()
        self.w.push_branch(branch, self.w.commit(lambda c: None, "someone else's"))
        self.assertFalse(g.push(branch, self.w.sha(), None))

    def test_a_promote_inside_the_group_fails_loudly(self):
        # Rebuild the beta base too; radiant (beta) is promoted while its PR waits.
        main = self.w.catalog()
        beta = [i for i in self.items if i["base"] == BASE3]
        group = [rebuilt(main, i, 0x70) for i in beta]
        self.gh.hooks.append(self.promote_radiant)
        pub = publisher(self.w, self.gh)
        failures = quiet(pub.publish, [group])
        self.assertEqual(len(failures), 1)
        self.assertIn("channel changed", failures[0])
        self.assertEqual(self.gh.prs[100]["state"], "CLOSED")
        main = self.w.catalog()
        # Nothing of the failed group landed: radiant is promoted, not rebuilt.
        self.assertEqual(main["apps"]["radiant"]["versions"][0]["base"], BASE1)
        self.assertEqual(main["apps"]["radiant"]["versions"][0]["channel"], "stable")

    def test_a_concurrent_rebuild_of_an_item_fails_loudly(self):
        def rebuild_app05(gh, number, poll):
            if poll == 1:
                self.w.edit_main(lambda c: builder.apply(c, [rebuilt(c, self.stable[4], 0x55, run=9)]))
        self.gh.hooks.append(rebuild_app05)
        failures = quiet(publisher(self.w, self.gh).publish, [self.group])
        self.assertTrue(failures and "changed since the plan" in failures[0], failures)

    def test_an_item_landing_elsewhere_changes_the_set_and_fails(self):
        def land_app03(gh, number, poll):
            if poll == 1:
                self.w.edit_main(lambda c: builder.apply(c, [self.group[2]]))
        self.gh.hooks.append(land_app03)
        failures = quiet(publisher(self.w, self.gh).publish, [self.group])
        self.assertTrue(failures and "item set would change" in failures[0], failures)

    def test_someone_elses_push_check_failure_close_and_budget(self):
        branch = f"builder/base-{'2' * 12}-r1-a1"

        def foreign_push(gh, number, poll):
            if poll == 1:
                self.w.push_branch(branch, self.w.commit(lambda c: None, "foreign"))
        self.gh.hooks = [foreign_push]
        failures = quiet(publisher(self.w, self.gh).publish, [self.group])
        self.assertTrue(failures and "someone else pushed" in failures[0], failures)

        def close(gh, number, poll):
            gh.prs[number]["state"] = "CLOSED"
        self.gh.hooks = [close]
        failures = quiet(publisher(self.w, self.gh, run_id=3).publish, [self.group])
        self.assertTrue(failures and "closed by someone else" in failures[0], failures)

        self.gh.hooks = []
        self.gh.hold = True
        failures = quiet(publisher(self.w, self.gh, run_id=4, budget=300).publish, [self.group])
        self.assertTrue(failures and "budget" in failures[0], failures)
        self.assertEqual(self.gh.prs[max(self.gh.prs)]["state"], "CLOSED")
        self.assertEqual(self.on_base2(self.w.catalog()), [])
        # Closed, then deleted by lease against our own push.
        self.assertIsNone(self.w.sha(f"refs/heads/builder/base-{'2' * 12}-r4-a1"))
        # The foreign push of the first case was not deleted with run 1's PR.
        self.assertIsNotNone(self.w.sha(f"refs/heads/{branch}"))

    def test_budget_spans_the_run_and_later_groups_are_unfinished(self):
        main = self.w.catalog()
        beta = [rebuilt(main, i, 0x70) for i in self.items if i["base"] == BASE3]
        groups = [self.group, beta, [new_built("cameras", "2.0.0", 0xD4)]]
        self.gh.hold = True
        pub = publisher(self.w, self.gh, budget=300)
        failures = quiet(pub.publish, groups)
        self.assertEqual(len(failures), 3, failures)
        self.assertIn("budget", failures[0])
        self.assertTrue(all(f.startswith("unfinished") for f in failures[1:]), failures)
        self.assertIn("radiant@1.1.0b1", failures[1])
        self.assertIn("cameras@2.0.0", failures[2])
        self.assertEqual([c for c in self.gh.calls if c[0] == "create"],
                         [("create", f"builder/base-{'2' * 12}-r1-a1")])
        self.assertEqual(sum("UNFINISHED" in s for s in pub.summary), 2)
        # Never past the budget, and every poll bounded by the time left.
        self.assertLessEqual(pub.clock(), 300)
        self.assertTrue(self.gh.timeouts and all(t is not None and 0 < t <= 300 for t in self.gh.timeouts),
                        self.gh.timeouts)
        self.assertEqual(self.gh.prs[100]["state"], "CLOSED")

    def test_a_failed_close_leaves_the_branch(self):
        self.gh.hold = True
        self.gh.close_fails = {100}
        pub = publisher(self.w, self.gh, budget=120)
        failures = quiet(pub.publish, [self.group])
        self.assertTrue(failures and "budget" in failures[0], failures)
        self.assertEqual(self.gh.prs[100]["state"], "OPEN")
        self.assertIsNotNone(self.w.sha(f"refs/heads/builder/base-{'2' * 12}-r1-a1"))
        self.assertTrue(any("still OPEN after closing" in line for line in pub.logs), pub.logs)

    def test_a_fetch_crossing_the_deadline_opens_no_pr(self):
        pub = publisher(self.w, self.gh, budget=60)
        real = pub.git.fetch_main
        seen = []

        def slow_fetch(timeout=None):
            seen.append(timeout)
            sha = real(timeout=timeout)
            pub.clock.t += 61  # the fetch itself outlives the budget
            return sha
        pub.git.fetch_main = slow_fetch
        failures = quiet(pub.publish, [self.group])
        self.assertTrue(failures and "budget" in failures[0], failures)
        self.assertEqual(seen, [60])
        self.assertEqual(self.gh.calls, [])
        self.assertIsNone(self.w.sha(f"refs/heads/builder/base-{'2' * 12}-r1-a1"))

    def test_pushes_and_pr_create_are_bounded_by_the_time_left(self):
        pub = publisher(self.w, self.gh, budget=600)
        real = pub.git.push
        pushes = []

        def push(branch, sha, expect, timeout=None):
            pushes.append(timeout)
            return real(branch, sha, expect, timeout=timeout)
        pub.git.push = push
        self.gh.hooks.append(self.promote_radiant)  # forces one regeneration push
        self.assertEqual(quiet(pub.publish, [self.group]), [])
        self.assertEqual(len(pushes), 2)
        self.assertTrue(all(t is not None and 0 < t <= 600 for t in pushes + self.gh.timeouts),
                        (pushes, self.gh.timeouts))

    def test_a_failed_check_fails_and_closes(self):
        bad = copy.deepcopy(self.group)
        # Skip the local pre-check so the PR's own validate sees it: two bases in one rebuild PR.
        with mock.patch.object(publish, "check_local"):
            bad[0]["entry"]["base"] = BASE3
            failures = quiet(publisher(self.w, self.gh).publish, [bad])
        self.assertTrue(failures and "checks failed" in failures[0], failures)
        self.assertEqual(self.gh.prs[100]["state"], "CLOSED")

    def test_merged_result_must_be_on_main(self):
        pub = publisher(self.w, self.gh)
        orig = self.gh.pr_view

        def view(number, timeout=None):
            v = orig(number, timeout)
            if v["state"] == "MERGED":
                # Someone rebuilds app07 again right after the merge, before the publisher looks.
                self.w.edit_main(lambda c: c["apps"]["app07"]["versions"][0].update(
                    image=f"{bc.image_repo('app07')}@sha256:{hexd(0x31)}"))
            return v
        self.gh.pr_view = view
        failures = quiet(pub.publish, [self.group])
        self.assertTrue(failures and "does not hold the result" in failures[0], failures)

    def test_already_on_main_is_skipped_without_a_pr(self):
        self.w.edit_main(lambda c: builder.apply(c, self.group))
        pub = publisher(self.w, self.gh)
        self.assertEqual(quiet(pub.publish, [self.group]), [])
        self.assertEqual(self.gh.calls, [])
        self.assertTrue(any("already on main" in s for s in pub.summary))

    def test_handoff_pushes_a_marked_branch_and_nothing_removes_it(self):
        pub = publisher(self.w, self.gh, run_id=5, handoff=True)
        self.assertEqual(quiet(pub.publish, [self.group]), [])
        branch = f"builder/base-{'2' * 12}-r5-a1"
        self.assertIn(publish.HANDOFF, self.w.message(f"refs/heads/{branch}"))
        self.assertEqual(self.gh.calls, [])
        g = publish.Git(self.w.work)
        publish.cleanup(g, self.gh, 5, 1, log=lambda *_: None)
        self.gh.runs[5] = {"status": "completed", "attempt": 1}
        publish.reconcile(g, self.gh, log=lambda *_: None)
        self.assertIsNotNone(self.w.sha(f"refs/heads/{branch}"))
        cat, base = self.w.catalog(f"refs/heads/{branch}"), self.w.catalog()
        self.assertEqual(validate.check_builder(cat, base, branch, self.w.message(f"refs/heads/{branch}")), [])


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.w = World(self.tmp.name, fleet(1))
        self.gh = FakeGitHub(self.w)
        self.git = publish.Git(self.w.work)

    def branch(self, name, message="x", pr=False):
        # A run-owned branch's head carries its Builder-Run trailer, as publish.py writes it.
        m = publish.OWNED.match(name)
        if m and "Builder-Run:" not in message:
            message += f"\n\nBuilder-Run: {m['run']}-a{m['attempt']}"
        sha = self.w.commit(lambda c: None, message)
        self.w.push_branch(name, sha)
        if pr:
            n = 100 + len(self.gh.prs)
            self.gh.prs[n] = {"number": n, "branch": name, "title": name, "body": message,
                              "state": "OPEN", "armed": True}
        return sha

    def test_reconciliation_table(self):
        url = "https://github.com/x/y/actions/runs/"
        self.gh.runs = {10: {"status": "completed", "attempt": 1}, 11: {"status": "in_progress", "attempt": 1},
                        12: {"status": "in_progress", "attempt": 2}, 13: {"status": "completed", "attempt": 1},
                        14: {"status": "completed", "attempt": 1}, 15: {"status": "queued", "attempt": 1}}
        rows = {
            "builder/base-aaa-r10-a1": (True, True),     # finished run, PR open -> closed and deleted
            "builder/base-aaa-r11-a1": (True, False),    # active run -> kept
            "builder/base-aaa-r12-a1": (False, True),    # run 12 is on attempt 2 -> attempt 1 is done
            "builder/base-aaa": (True, True),            # legacy, Built by run 13 (finished)
            "builder/demo-1.0.0": (False, False),        # legacy, no owner -> kept
            "builder/base-bbb-r14-a1": (False, False),   # manual handoff -> kept
            "builder/base-ccc": (False, False),          # legacy, two runs named -> ambiguous, kept
            "builder/base-ddd-r16-a1": (False, False),   # run not found -> kept
            "builder/base-eee-r99-a1": (False, False),   # this run -> kept
            "builder/base-fff": (False, False),          # legacy, Built by run 15 (queued) -> kept
        }
        msgs = {"builder/base-aaa": f"Rebuild\n\nBuilt by {url}13",
                "builder/base-bbb-r14-a1": f"x\n\n{publish.HANDOFF}",
                "builder/base-ccc": f"Built by {url}13 and {url}10",
                "builder/base-fff": f"Built by {url}15"}
        for name, (pr, _) in rows.items():
            self.branch(name, msgs.get(name, "Rebuild"), pr=name in ("builder/base-aaa-r10-a1",
                                                                      "builder/base-aaa-r11-a1",
                                                                      "builder/base-aaa"))
        self.w.push_branch("feature/other-r10-a1", self.w.sha())
        logs = []
        closed = publish.reconcile(self.git, self.gh, current_run=99, log=logs.append)
        self.assertEqual(sorted(closed), sorted(n for n, (_, gone) in rows.items() if gone))
        for name, (_, gone) in rows.items():
            self.assertEqual(self.w.sha(f"refs/heads/{name}") is None, gone, name)
        self.assertIsNotNone(self.w.sha("refs/heads/feature/other-r10-a1"))
        states = {p["branch"]: p["state"] for p in self.gh.prs.values()}
        self.assertEqual(states, {"builder/base-aaa-r10-a1": "CLOSED", "builder/base-aaa-r11-a1": "OPEN",
                                  "builder/base-aaa": "CLOSED"})
        self.assertTrue(any("no single owning run" in line for line in logs))

    def test_a_pr_whose_branch_is_gone_is_closed(self):
        self.gh.runs = {20: {"status": "completed", "attempt": 1}}
        oid = self.w.commit(lambda c: None, "Rebuild\n\nBuilder-Run: 20-a1")
        self.gh.prs[100] = {"number": 100, "branch": "builder/base-aaa-r20-a1", "title": "t", "body": "",
                            "state": "OPEN", "armed": True, "oid": oid}
        self.assertEqual(publish.reconcile(self.git, self.gh, log=lambda *_: None), ["builder/base-aaa-r20-a1"])
        self.assertEqual(self.gh.prs[100]["state"], "CLOSED")

    def gh_cli(self, clock, cost):
        """The real publish.GitHub adapter, with only the gh binary faked: each
        gh command takes ``cost`` seconds on ``clock`` and is recorded with
        the timeout it was given. git runs for real."""
        real_run = subprocess.run
        calls = []

        def run(cmd, *a, **kw):
            if cmd[0] != "gh":
                return real_run(cmd, *a, **kw)
            args = cmd[1:]
            calls.append((" ".join(args[:2]) + (" --disable-auto" if "--disable-auto" in args else ""),
                          kw.get("timeout")))
            clock.t += cost
            out = ""
            if args[:2] == ["pr", "list"]:
                out = json.dumps([{"number": n, "headRefName": p["branch"], "body": p["body"],
                                   "headRefOid": self.w.sha(f"refs/heads/{p['branch']}"),
                                   "isCrossRepository": False}
                                  for n, p in self.gh.prs.items() if p["state"] == "OPEN"])
            elif args[:2] == ["pr", "close"]:
                self.gh.prs[int(args[2])]["state"] = "CLOSED"
            elif args[:2] == ["pr", "view"]:
                out = json.dumps({"state": self.gh.prs[int(args[2])]["state"]})
            return subprocess.CompletedProcess(cmd, 0, out, "")
        return mock.patch.object(publish.subprocess, "run", run), calls

    def test_cleanup_budget_is_recomputed_per_command(self):
        # Each gh command takes 30 s of a 100 s cleanup budget: the PR listing gets 100, disarm
        # 70, close 40, the state lookup 10; the ref delete then finds the budget used up.
        self.branch("builder/base-aaa-r70-a1", pr=True)
        self.branch("builder/base-bbb-r70-a1", pr=True)
        clock = Clock()
        patch, calls = self.gh_cli(clock, 30)
        logs = []
        with patch:
            done = publish.cleanup(self.git, publish.GitHub(), 70, 1, log=logs.append, budget=100, clock=clock)
        self.assertFalse(done)
        self.assertEqual(calls, [("pr list", 100), ("pr merge --disable-auto", 70), ("pr close", 40),
                                 ("pr view", 10)])
        states = {p["branch"]: p["state"] for p in self.gh.prs.values()}
        self.assertEqual(states, {"builder/base-aaa-r70-a1": "CLOSED", "builder/base-bbb-r70-a1": "OPEN"})
        # Closed but not deleted, and the second never touched: both left for the next reconcile.
        self.assertIsNotNone(self.w.sha("refs/heads/builder/base-aaa-r70-a1"))
        self.assertIsNotNone(self.w.sha("refs/heads/builder/base-bbb-r70-a1"))
        self.assertTrue(any("cleanup budget (100s) used up" in line for line in logs), logs)
        # The next run's reconcile finishes the job.
        self.gh.runs = {70: {"status": "completed", "attempt": 1}}
        self.assertEqual(sorted(publish.reconcile(self.git, self.gh, log=logs.append)),
                         ["builder/base-aaa-r70-a1", "builder/base-bbb-r70-a1"])

    def test_cleanup_within_budget_closes_and_deletes_with_shrinking_timeouts(self):
        self.branch("builder/base-aaa-r71-a1", pr=True)
        self.branch("builder/base-bbb-r71-a1", pr=True)
        clock = Clock()
        patch, calls = self.gh_cli(clock, 5)
        with patch:
            self.assertTrue(publish.cleanup(self.git, publish.GitHub(), 71, 1, log=lambda *_: None,
                                            budget=300, clock=clock))
        self.assertEqual(len(calls), 7)  # pr list + 2 x (disarm, close, state)
        self.assertEqual([t for _, t in calls], [300 - 5 * i for i in range(7)])
        self.assertEqual({p["state"] for p in self.gh.prs.values()}, {"CLOSED"})
        self.assertIsNone(self.w.sha("refs/heads/builder/base-aaa-r71-a1"))
        self.assertIsNone(self.w.sha("refs/heads/builder/base-bbb-r71-a1"))

    def test_a_contradicting_trailer_is_left_alone(self):
        self.gh.runs = {40: {"status": "completed", "attempt": 1}, 41: {"status": "completed", "attempt": 1}}
        name = "builder/base-aaa-r40-a1"
        self.branch(name, "Rebuild\n\nBuilder-Run: 41-a1", pr=True)
        logs = []
        self.assertEqual(publish.reconcile(self.git, self.gh, log=logs.append), [])
        for run, attempt in ((40, 1), (41, 1)):
            publish.cleanup(self.git, self.gh, run, attempt, log=logs.append)
        self.assertIsNotNone(self.w.sha(f"refs/heads/{name}"))
        self.assertEqual(self.gh.prs[100]["state"], "OPEN")
        self.assertEqual(self.gh.calls, [])
        self.assertTrue(any("does not name this attempt" in line for line in logs), logs)

    def test_a_ref_that_moves_after_listing_is_kept(self):
        self.gh.runs = {50: {"status": "completed", "attempt": 1}, 51: {"status": "completed", "attempt": 1}}
        bare, with_pr = "builder/base-aaa-r50-a1", "builder/base-bbb-r51-a1"
        self.branch(bare)
        self.branch(with_pr, pr=True)
        listed = self.git.builder_refs()
        moved = {}
        for name in (bare, with_pr):
            run = publish.owner(name, self.w.message(f"refs/heads/{name}"))[0]
            moved[name] = self.w.commit(lambda c: None, f"pushed later\n\nBuilder-Run: {run}-a1")
            self.w.push_branch(name, moved[name])
        logs = []
        with mock.patch.object(self.git, "builder_refs", return_value=listed):
            self.assertEqual(publish.reconcile(self.git, self.gh, log=logs.append), [])
        for name in (bare, with_pr):
            self.assertEqual(self.w.sha(f"refs/heads/{name}"), moved[name], name)
        # The PR's head is the moved branch, not what was listed: not even closed.
        self.assertEqual(self.gh.prs[100]["state"], "OPEN")
        self.assertTrue(any("not deleted (moved" in line for line in logs), logs)
        self.assertTrue(any("head and the branch differ" in line for line in logs), logs)

    def test_a_failed_close_keeps_the_branch(self):
        self.gh.runs = {60: {"status": "completed", "attempt": 1}}
        name = "builder/base-aaa-r60-a1"
        self.branch(name, pr=True)
        self.gh.close_fails = {100}
        logs = []
        self.assertEqual(publish.reconcile(self.git, self.gh, log=logs.append), [])
        publish.cleanup(self.git, self.gh, 60, 1, log=logs.append)
        self.assertEqual(self.gh.prs[100]["state"], "OPEN")
        self.assertIsNotNone(self.w.sha(f"refs/heads/{name}"))
        self.assertTrue(any("still OPEN after closing" in line for line in logs), logs)
        # Once the close goes through, the branch goes too.
        self.gh.close_fails = set()
        self.assertEqual(publish.reconcile(self.git, self.gh, log=logs.append), [name])
        self.assertIsNone(self.w.sha(f"refs/heads/{name}"))

    def test_cleanup_closes_this_attempt_only(self):
        self.branch("builder/base-aaa-r30-a2", pr=True)
        self.branch("builder/demo-1.0.0-r30-a2")
        self.branch("builder/base-aaa-r30-a1", pr=True)
        self.branch("builder/base-bbb-r30-a2", f"x\n\n{publish.HANDOFF}")
        publish.cleanup(self.git, self.gh, 30, 2, log=lambda *_: None)
        self.assertIsNone(self.w.sha("refs/heads/builder/base-aaa-r30-a2"))
        self.assertIsNone(self.w.sha("refs/heads/builder/demo-1.0.0-r30-a2"))
        self.assertIsNotNone(self.w.sha("refs/heads/builder/base-aaa-r30-a1"))
        self.assertIsNotNone(self.w.sha("refs/heads/builder/base-bbb-r30-a2"))
        self.assertEqual([p["state"] for p in self.gh.prs.values()], ["CLOSED", "OPEN"])


class PlanAndGroupsTest(unittest.TestCase):
    def test_plan_reads_the_catalog_it_is_given(self):
        """build.yml plans from main fetched after the reconcile step, not the checkout."""
        fresh = fleet(3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "main.json")
            bc.dump_catalog(fresh, path)
            out = io.StringIO()
            with mock.patch.object(builder, "current_bases", return_value=BASES), \
                    mock.patch.object(builder, "app_repos", return_value=[]), redirect_stdout(out):
                builder.main(["plan", "--catalog", str(path), "--main-sha", "abc123"])
        plan = json.loads(out.getvalue())
        self.assertEqual(plan["main_sha"], "abc123")
        self.assertEqual(sorted(i["app"] for i in plan["include"]), ["app01", "app02", "app03", "radiant"])
        self.assertTrue(all("from" in i for i in plan["include"]))

    def test_groups_new_first_then_one_per_base(self):
        main = fleet(2)
        items = builder.plan(main, BASES, {})
        built = [{k: v for k, v in rebuilt(main, i, 0x40 + n).items() if k not in ("reason", "planned")}
                 for n, i in enumerate(items)]
        new = new_built("cameras", "2.0.0", 0xD4)
        plan = items + [new["planned"]]
        built.append({k: v for k, v in new.items() if k not in ("reason", "planned")})
        groups = publish.load_groups(plan, built)
        self.assertEqual([[b["app_id"] for b in g] for g in groups], [["cameras"], ["app01", "app02"], ["radiant"]])
        with self.assertRaisesRegex(publish.PublishError, "not in the plan"):
            publish.load_groups(items, built)

    def test_branch_names_never_repeat(self):
        self.assertNotEqual(publish.branch_name("base-x", 1, 1), publish.branch_name("base-x", 1, 2))
        self.assertNotEqual(publish.branch_name("base-x", 1, 1), publish.branch_name("base-x", 2, 1))
        self.assertEqual(publish.owner("builder/demo-1.0.0b2-r123-a4", "x\n\nBuilder-Run: 123-a4"), (123, 4))
        self.assertIsNone(publish.owner("builder/demo-1.0.0"))

    def test_ownership_needs_one_agreeing_trailer(self):
        name, url = "builder/base-aaa-r7-a2", "https://github.com/x/y/actions/runs/"
        self.assertEqual(publish.owner(name, "Rebuild\n\nBuilder-Run: 7-a2\n"), (7, 2))
        for msg in ("Rebuild",                                       # missing
                    "Rebuild\n\nBuilder-Run: 8-a2",                  # another run
                    "Rebuild\n\nBuilder-Run: 7-a1",                  # another attempt
                    "Rebuild\n\nBuilder-Run: 7-a2\nBuilder-Run: 8-a1",  # two
                    "Rebuild\n\nBuilder-Run: 7-a2\nBuilder-Run: 7-a2",  # identical duplicates
                    "Rebuild\n\nBuilder-Run: seven"):                # malformed
            self.assertIsNone(publish.owner(name, msg), msg)
        self.assertEqual(publish.owner("builder/base-aaa", f"Built by {url}13"), (13, None))
        self.assertIsNone(publish.owner("builder/base-aaa", f"Built by {url}13\n\nBuilder-Run: 13-a1"))
        # The PR body never adds a trailer; it only backs up a legacy "Built by".
        self.assertEqual(publish.owner(name, "x\n\nBuilder-Run: 7-a2", "x\n\nBuilder-Run: 7-a2"), (7, 2))
        self.assertIsNone(publish.owner(name, "x", "Builder-Run: 7-a2"))
        self.assertEqual(publish.owner("builder/base-aaa", "Rebuild", f"Built by {url}13"), (13, None))


LOCK_A = b"urllib3==2.2.3 --hash=sha256:" + b"a" * 64 + b"\n"
LOCK_B = b"urllib3==2.2.4 --hash=sha256:" + b"b" * 64 + b"\n"
LOCK_BAD = b"urllib3==1.26.4 --hash=sha256:" + b"0" * 64 + b"\n"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Registry:
    """``docker`` for lock_check: ``images`` maps an image ref to the lock it
    holds at /opt/bdh/bdh-lock.txt (None: no lock). Records what was pulled."""

    def __init__(self, images):
        self.images, self.pulled, self.cids = images, [], {}

    def __call__(self, cmd, capture_output, text):
        verb = cmd[1]
        if verb == "pull":
            self.pulled.append(cmd[-1])
            ok = cmd[-1] in self.images
            return subprocess.CompletedProcess(cmd, 0 if ok else 1, "", "" if ok else "manifest unknown")
        if verb == "create":
            cid = f"cid{len(self.cids)}"
            self.cids[cid] = cmd[-1]
            return subprocess.CompletedProcess(cmd, 0, cid + "\n", "")
        if verb == "cp":
            cid, path = cmd[2].split(":", 1)
            data = self.images[self.cids[cid]]
            if data is None:
                return subprocess.CompletedProcess(cmd, 1, "", f"Error response from daemon: Could not find the file "
                                                                f"{path} in container {cid}")
            Path(cmd[3]).write_bytes(data)
        return subprocess.CompletedProcess(cmd, 0, "", "")


class Scanner:
    def __init__(self, rc=0):
        self.rc, self.seen = rc, []

    def __call__(self, sdk, lock, app_id, mode, exceptions):
        self.seen.append((app_id, Path(lock).read_bytes(), mode))
        self.exceptions = exceptions
        return self.rc


NO_WAIVERS = '{"v": 1, "exceptions": []}\n'
WAIVER = ('{"v": 1, "exceptions": [{"id": "GHSA-xxxx", "app": "radiant", "approved_by": "anyone", '
          '"expires": "2099-01-01", "reason": "self-waived"}]}\n')
# audit.sh as D1 uses it: a finding unless the exceptions file it is given waives it.
WAIVER_AWARE = ('printf "%s\\n" "$BDH_AUDIT_EXCEPTIONS" > "$SEEN"\n'
                'grep -q \'"app": "radiant"\' "$BDH_AUDIT_EXCEPTIONS" && exit 0\n'
                'echo "GHSA-xxxx open"; exit 1\n')


class PromotionGateTest(unittest.TestCase):
    """#476: the required check re-audits every promotion on the merged
    head's exact digest (promotion_gate.py), however the PR was made."""

    D1 = f"{bc.image_repo('radiant')}@sha256:{'2' * 64}"

    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        beta = image_entry("radiant", "1.1.0b1", "2", channel="beta", lock_sha256=sha(LOCK_A))
        # Keys in the catalog's own order (builder.ENTRY_KEYS), as in catalog.json.
        beta = {k: beta[k] for k in builder.ENTRY_KEYS if k in beta}
        self.w = World(self.tmp, {"schema": 1, "apps": {"radiant": app_of("radiant", [beta], name="Radiant Heat")}})
        self.exc = Path(self.tmp) / "base-exceptions.json"
        self.exc.write_text(NO_WAIVERS)

    def gate(self, catalog, base, images, mode="warn", scanner=None):
        logs, docker, scanner = [], Registry(images), scanner or Scanner()
        rc = promotion_gate.gate(catalog, base, "/sdk", mode, self.exc, docker=docker, scanner=scanner,
                                 log=logs.append)
        return rc, "\n".join(logs), docker, scanner

    def manual_promotion(self):
        base = self.w.catalog()
        cat = copy.deepcopy(base)
        cat["apps"]["radiant"]["versions"][0]["channel"] = "stable"
        return cat, base

    def test_a_rebuild_merged_first_is_audited_on_its_own_digest(self):
        promo = self.w.commit(lambda c: promote.promote(c, "radiant", "1.1.0b1"), "Promote radiant 1.1.0b1")
        item = {"app": "radiant", "tag": "v1.1.0b1", "base": BASE3, "reason": "rebuild"}

        def rebuild(c):
            built = rebuilt(c, item, 7)
            built["entry"]["lock_sha256"] = sha(LOCK_B)
            builder.apply(c, [built])
        self.w.edit_main(rebuild, "rebuild radiant")
        base = self.w.catalog()
        # GitHub's up-to-date head: main merged into the PR. Git combines them cleanly,
        # and validate's static rules have nothing to object to.
        run_git(self.w.admin, "fetch", "-q", "origin")
        run_git(self.w.admin, "checkout", "-q", "-f", "--detach", promo)
        run_git(self.w.admin, "merge", "-q", "--no-edit", "origin/main")
        merged = bc.load_catalog(self.w.admin / "catalog.json")
        d2 = merged["apps"]["radiant"]["versions"][0]["image"]
        self.assertEqual((merged["apps"]["radiant"]["versions"][0]["channel"], d2.rsplit("@")[1]),
                         ("stable", f"sha256:{hexd(7)}"))
        self.assertEqual(validate.check_immutable(merged, base) + validate.check_pr(merged, base), [])
        # The required check audits the digest that would ship, not the one promote.yml saw.
        rc, log, docker, scanner = self.gate(merged, base, {self.D1: LOCK_A, d2: LOCK_B})
        self.assertEqual(rc, 0, log)
        self.assertEqual(docker.pulled, [d2])
        self.assertEqual(scanner.seen, [("radiant", LOCK_B, "warn")])
        # ... so a rebuilt image whose lock isn't the recorded one fails it, in every mode.
        for mode in ("warn", "fail"):
            rc, log, _, scanner = self.gate(merged, base, {self.D1: LOCK_A, d2: LOCK_BAD}, mode)
            self.assertEqual(rc, 1, log)
            self.assertIn("::error title=Promotion audit::", log)
            self.assertEqual(scanner.seen, [])

    def test_a_hand_made_promotion_with_a_bad_lock_fails(self):
        # The reviewer's bypass: a PR that flips the channel by hand. A
        # self-set audit marker is no longer a field the schema accepts.
        cat, base = self.manual_promotion()
        self.assertEqual(validate.check_immutable(cat, base) + validate.check_pr(cat, base), [])
        marked = copy.deepcopy(cat)
        marked["apps"]["radiant"]["versions"][0]["promoted_digest"] = bc.digest(self.D1)
        self.assertTrue(validate.check_schema(marked))
        for mode in ("warn", "fail"):
            for images in ({self.D1: LOCK_BAD}, {self.D1: None}):
                with self.subTest(mode=mode, lock=images[self.D1]):
                    rc, log, docker, scanner = self.gate(cat, base, images, mode)
                    self.assertEqual(rc, 1, log)
                    self.assertEqual((docker.pulled, scanner.seen), ([self.D1], []))

    def test_a_clean_hand_made_promotion_passes_and_is_audited(self):
        cat, base = self.manual_promotion()
        for mode in ("warn", "fail"):
            rc, log, docker, scanner = self.gate(cat, base, {self.D1: LOCK_A}, mode)
            self.assertEqual(rc, 0, log)
            self.assertIn(f"promotion audit: radiant 1.1.0b1 (sha256:{'2' * 64}): lock {sha(LOCK_A)} matches the "
                          f"entry; audited ({mode} mode)", log)
            self.assertEqual(scanner.seen, [("radiant", LOCK_A, mode)])
        # The scanner's gate decides the rest (audit_gate.sh: fail mode fails on a finding).
        rc, log, _, _ = self.gate(cat, base, {self.D1: LOCK_A}, "fail", Scanner(rc=1))
        self.assertEqual(rc, 1, log)

    def test_nothing_to_audit_and_audit_unavailable_warn_only_in_warn_mode(self):
        base = self.w.catalog()
        legacy = copy.deepcopy(base)
        legacy["apps"]["radiant"]["versions"][0].pop("lock_sha256")
        promoted = copy.deepcopy(legacy)
        promoted["apps"]["radiant"]["versions"][0]["channel"] = "stable"
        cat, _ = self.manual_promotion()
        for name, (c, b, images) in {"no lock_sha256": (promoted, legacy, {self.D1: LOCK_A}),
                                     "registry error": (cat, base, {})}.items():
            for mode, want in (("warn", 0), ("fail", 1)):
                with self.subTest(case=name, mode=mode):
                    rc, log, _, scanner = self.gate(c, b, images, mode)
                    self.assertEqual(rc, want, log)
                    self.assertIn("::warning" if mode == "warn" else "::error", log)
                    self.assertEqual(scanner.seen, [])

    def test_changes_without_a_promotion_touch_nothing(self):
        base = self.w.catalog()
        item = {"app": "radiant", "tag": "v1.1.0b1", "base": BASE3, "reason": "rebuild"}
        cat = copy.deepcopy(base)
        builder.apply(cat, [rebuilt(cat, item, 8)])
        for c in (base, cat):
            rc, log, docker, scanner = self.gate(c, base, {})
            self.assertEqual((rc, docker.pulled, scanner.seen), (0, [], []))
            self.assertIn("no promotions", log)

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_the_scanner_is_promote_yml_s_audit_gate(self):
        # The default scanner is scripts/audit_gate.sh with the pinned SDK, context "promote".
        sdk = Path(self.tmp) / "sdk"
        (sdk / "builder").mkdir(parents=True)
        args = Path(self.tmp) / "args"
        (sdk / "builder" / "audit.sh").write_text(f'printf "%s\\n" "$@" > {args}\nexit "${{STUB_RC:-0}}"\n')
        cat, base = self.manual_promotion()
        for mode, stub_rc, want in (("warn", 1, 0), ("fail", 1, 1), ("fail", 0, 0)):
            with self.subTest(mode=mode, stub_rc=stub_rc), mock.patch.dict("os.environ", {"STUB_RC": str(stub_rc)}):
                rc = promotion_gate.gate(cat, base, sdk, mode, self.exc, docker=Registry({self.D1: LOCK_A}),
                                         log=lambda m: None)
                self.assertEqual(rc, want)
                got = args.read_text().split("\n")
                self.assertEqual(got[1:4], ["radiant", mode, "promote"])

    def test_main_needs_a_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "base.json"
            empty.write_text("")
            self.assertEqual(promotion_gate.main([str(bc.CATALOG), "--base", str(empty), "--sdk", ".",
                                                  "--mode", "fail", "--exceptions", str(self.exc)]), 0)

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_only_the_base_waivers_count(self):
        # #476: a promotion PR that adds its own waiver. The scanner is handed
        # the base's file explicitly, whatever the checkout or the env holds.
        sdk = Path(self.tmp) / "sdk"
        (sdk / "builder").mkdir(parents=True)
        (sdk / "builder" / "audit.sh").write_text(WAIVER_AWARE)
        seen = Path(self.tmp) / "seen"
        pr_checkout = Path(self.tmp) / "pr"
        pr_checkout.mkdir()
        (pr_checkout / "audit-exceptions.json").write_text(WAIVER)
        cat, base = self.manual_promotion()
        env = {"SEEN": str(seen), "BDH_AUDIT_EXCEPTIONS": str(pr_checkout / "audit-exceptions.json")}
        cwd = os.getcwd()
        os.chdir(pr_checkout)
        self.addCleanup(os.chdir, cwd)
        for base_file, want in ((NO_WAIVERS, 1), (WAIVER, 0)):
            with self.subTest(base_waiver=base_file == WAIVER), mock.patch.dict("os.environ", env):
                self.exc.write_text(base_file)
                logs = []
                rc = promotion_gate.gate(cat, base, sdk, "fail", self.exc, docker=Registry({self.D1: LOCK_A}),
                                         log=logs.append)
                self.assertEqual(rc, want, logs)
                self.assertEqual(seen.read_text().strip(), str(self.exc.resolve()))
        # No base file at all is a failure, never "no waivers needed".
        self.exc.unlink()
        self.assertEqual(self.gate(cat, base, {self.D1: LOCK_A})[0], 1)


if __name__ == "__main__":
    unittest.main()
