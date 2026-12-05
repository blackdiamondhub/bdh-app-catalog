"""App names are curated by the catalog (#483): builds, rebuilds, promotions
and add_version never rename an app; set_name.py / rename.yml do; a new app
gets its name from build.yml -f name=, its tile title or (flagged) its id;
validate.py refuses id-derived names unless the id is in DEFAULT_NAME_OK."""
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import add_version  # noqa: E402
import bdhcatalog as bc  # noqa: E402
import builder  # noqa: E402
import promote  # noqa: E402
import set_name  # noqa: E402
import validate  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_catalog import REPO as WHEEL_REPO, make_wheel  # noqa: E402
from test_images import BASE1, BASE2, catalog_with, image_entry, valid  # noqa: E402

TILED = '''\
from bdh_sdk import PluginSpec, Tile
spec = PluginSpec(id="demo", app="demo",
                  tiles=(Tile(title="{title}", url_name="demo", icon="demo/hub/icon.svg"),))
'''
TILELESS = 'from bdh_sdk import PluginSpec\nspec = PluginSpec(id="demo", app="demo")\n'


def one_app(app_id, name, **extra):
    """A valid catalog holding ``app_id`` (repo names use hyphens) named ``name``."""
    catalog = catalog_with(**{app_id: [image_entry(app_id, **extra)]})
    app = catalog["apps"][app_id]
    hyphen = app_id.replace("_", "-")
    app["repo"] = f"{bc.ORG}/bdh-app-{hyphen}"
    for v in app["versions"]:
        v["wheel_url"] = v["wheel_url"].replace(f"/bdh-app-{app_id}/", f"/bdh-app-{hyphen}/")
    app["name"] = name
    return catalog


def built(app_id="demo", version="2.1.0", digest="c", tile_title=None, name=None, base=BASE1, **extra):
    """A builder item as make_entry would return it."""
    app = {"name": name or tile_title or bc.default_name(app_id), "description": "A demo",
           "repo": f"{bc.ORG}/bdh-app-{app_id}",
           "icon": f"https://raw.githubusercontent.com/{bc.ORG}/bdh-app-{app_id}/v{version}/{app_id}/static/{app_id}/hub/icon.svg"}
    return {"app_id": app_id, "app": app, "tile_title": tile_title, "name_given": bool(name),
            "entry": image_entry(app_id, version=version, digest=digest, base=base, **extra)}


class NameHelpersTest(unittest.TestCase):
    def test_id_derived_forms(self):
        for name in ("Sunpeaks Events", "sunpeaks_events", "sunpeaks events", "sunpeaks-events"):
            self.assertTrue(bc.id_derived("sunpeaks_events", name), name)
        for app_id, name in (("sunpeaks_events", "Sun Peaks Events"), ("rheem_hpwh", "Rheem Water Heater"),
                             ("petkit", "PETKIT"), ("unifi_screens", "UniFi Screens"),
                             ("arctic", "Arctic Heat Pumps")):
            self.assertFalse(bc.id_derived(app_id, name), name)
        self.assertEqual(bc.default_name("rheem_hpwh"), "Rheem Hpwh")
        # An all-caps brand is curated, not derived: only the id and its
        # title/lower-case forms are placeholders.
        self.assertTrue(bc.id_derived("petkit", "Petkit"))
        self.assertFalse(bc.id_derived("petkit", "PETKIT"))

    def test_name_problems(self):
        self.assertIsNone(bc.name_problem("Lights & Scenes"))
        for bad in ("", "  ", " X", "A\nB", "<b>X</b>", "x" * (bc.NAME_MAX + 1), None):
            self.assertIsNotNone(bc.name_problem(bad), repr(bad))


class BuilderKeepsNamesTest(unittest.TestCase):
    def setUp(self):
        self.catalog = catalog_with(demo=[image_entry()])
        self.catalog["apps"]["demo"]["name"] = "Demo Curated"

    def test_new_tileless_version_keeps_the_name(self):
        builder.apply(self.catalog, [built(tile_title=None)])
        app = self.catalog["apps"]["demo"]
        self.assertEqual(app["name"], "Demo Curated")
        # Description and icon still follow the newest version.
        self.assertEqual(app["description"], "A demo")
        self.assertIn("/v2.1.0/", app["icon"])

    def test_tile_added_or_retitled_later_keeps_the_name_and_notes_it(self):
        before = copy.deepcopy(self.catalog)
        item = built(tile_title="Demo Tile")
        rebuilds, news = builder.apply(self.catalog, [item])
        self.assertEqual(self.catalog["apps"]["demo"]["name"], "Demo Curated")
        out = builder.outputs(before, self.catalog, [item], rebuilds, news)
        self.assertIn("the tile says 'Demo Tile'", out["note"])
        self.assertIn("rename.yml", out["note"])
        # Removing the tile again: still the curated name, nothing to note.
        item = built(version="2.2.0", digest="d", tile_title=None)
        rebuilds, news = builder.apply(self.catalog, [item])
        self.assertEqual(self.catalog["apps"]["demo"]["name"], "Demo Curated")
        self.assertEqual(builder.outputs(before, self.catalog, [item], rebuilds, news)["note"], "")

    def test_a_name_given_to_the_build_does_not_rename_an_existing_app(self):
        builder.apply(self.catalog, [built(name="Something Else")])
        self.assertEqual(self.catalog["apps"]["demo"]["name"], "Demo Curated")

    def test_same_version_rebuild_keeps_the_name(self):
        before = copy.deepcopy(self.catalog)
        item = built(version="2.0.0", digest="e", base=BASE2, tile_title="Other")
        self.assertEqual(builder.apply(self.catalog, [item]), (["demo"], []))
        self.assertEqual(self.catalog["apps"]["demo"]["name"], "Demo Curated")
        # A base bump stays a base bump: app metadata is untouched.
        self.assertTrue(validate.is_base_bump(self.catalog, before))
        self.assertEqual(validate.check_pr(self.catalog, before), [])

    def test_promotion_keeps_the_name(self):
        builder.apply(self.catalog, [built(version="2.1.0b1", channel="beta")])
        promote.promote(self.catalog, "demo", "2.1.0b1")
        self.assertEqual(self.catalog["apps"]["demo"]["name"], "Demo Curated")

    def test_new_app_takes_the_given_name_then_the_tile_title_then_the_id(self):
        for item, want, flagged in ((built("newapp", name="New App", tile_title="Tile"), "New App", False),
                                    (built("newapp", tile_title="New Tile"), "New Tile", False),
                                    (built("newapp"), "Newapp", True)):
            catalog = catalog_with(demo=[image_entry()])
            base = copy.deepcopy(catalog)
            rebuilds, news = builder.apply(catalog, [item])
            self.assertEqual(catalog["apps"]["newapp"]["name"], want)
            note = builder.outputs(base, catalog, [item], rebuilds, news)["note"]
            self.assertEqual("made up from its id" in note, flagged, note)
            self.assertEqual(any("newapp" in p for p in validate.check_names(catalog)), flagged)

    def test_make_entry_name_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "bdh_app_demo-2.0.0-py3-none-any.whl").write_bytes(b"x")
            (d / "bdh-app.json").write_text(json.dumps({
                "id": "demo", "version": "2.0.0", "wheel": "bdh_app_demo-2.0.0-py3-none-any.whl",
                "manifest": {"id": "demo", "api_version": 2}}))
            args = SimpleNamespace(artifacts=tmp, repo=f"{bc.ORG}/bdh-app-demo", tag="v2.0.0",
                                   image=f"{bc.image_repo('demo')}@sha256:{'a' * 64}", base=BASE1,
                                   build="gh-5.1", attestation_url="u", changelog="",
                                   released_at="2026-01-01T00:00:00Z", name="")
            with mock.patch.object(builder, "app_info", return_value={"title": "Demo Tile"}):
                self.assertEqual(builder.make_entry(args)["app"]["name"], "Demo Tile")
                self.assertEqual(builder.make_entry(args)["tile_title"], "Demo Tile")
                args.name = "Demo Brand"
                self.assertEqual(builder.make_entry(args)["app"]["name"], "Demo Brand")
                args.name = "<script>"
                with self.assertRaises(SystemExit):
                    builder.make_entry(args)
            args.name = ""
            with mock.patch.object(builder, "app_info", return_value={}):
                self.assertEqual(builder.make_entry(args)["app"]["name"], "Demo")


class AddVersionKeepsNamesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.catalog = Path(self.tmp.name) / "catalog.json"

    def add(self, version, plugin, *extra):
        wheel = make_wheel(self.tmp.name, version=version, plugin=plugin)
        with redirect_stdout(io.StringIO()):
            add_version.main(["--wheel", str(wheel), "--repo", WHEEL_REPO, "--catalog", str(self.catalog),
                              "--released-at", "2026-01-01T00:00:00Z", *extra])
        return json.loads(self.catalog.read_text())["apps"]["demo"]

    def test_new_app_takes_the_tile_title_and_later_versions_keep_the_name(self):
        self.assertEqual(self.add("1.0.0", TILED.format(title="Demo One"))["name"], "Demo One")
        self.assertEqual(self.add("1.1.0", TILED.format(title="Demo Two"))["name"], "Demo One")
        self.assertEqual(self.add("1.2.0", TILELESS)["name"], "Demo One")
        self.assertEqual(self.add("1.3.0", TILELESS, "--name", "Demo Brand")["name"], "Demo Brand")
        self.assertEqual(self.add("1.4.0", TILED.format(title="Demo Three"))["name"], "Demo Brand")

    def test_tileless_new_app_gets_the_conventional_icon(self):
        app = self.add("1.0.0", TILELESS)
        self.assertEqual(app["name"], "Demo")
        self.assertTrue(app["icon"].endswith("/v1.0.0/demo/static/demo/hub/icon.svg"), app["icon"])


class ReadWheelIconTest(unittest.TestCase):
    def test_conventional_icon_only_when_it_is_in_the_wheel(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = bc.read_wheel(make_wheel(tmp, plugin=TILELESS))
            self.assertEqual((info["title"], info["icon_path"]), (None, "demo/static/demo/hub/icon.svg"))
            path = make_wheel(tmp, version="1.0.1", plugin=TILELESS)
            stripped = Path(tmp) / "stripped.whl"
            with zipfile.ZipFile(path) as src, zipfile.ZipFile(stripped, "w") as dst:
                for n in src.namelist():
                    if not n.endswith("icon.svg"):
                        dst.writestr(n, src.read(n))
            self.assertIsNone(bc.read_wheel(stripped)["icon_path"])


class SetNameTest(unittest.TestCase):
    def test_rename_is_a_one_app_metadata_change(self):
        base = one_app("sunpeaks_events", "Sunpeaks Events")
        catalog = copy.deepcopy(base)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(set_name.set_name(catalog, "sunpeaks_events", "Sun Peaks Events"), "Sunpeaks Events")
        self.assertEqual(catalog["apps"]["sunpeaks_events"]["name"], "Sun Peaks Events")
        self.assertEqual(valid(catalog) + validate.check_immutable(catalog, base)
                         + validate.check_pr(catalog, base) + validate.check_names(catalog), [])
        self.assertTrue(validate.check_names(base))

    def test_rejects_unknown_apps_and_bad_names(self):
        catalog = catalog_with(demo=[image_entry()])
        for args in (("nope", "Nope"), ("demo", ""), ("demo", "<i>Demo</i>"), ("demo", "A\tB")):
            with self.assertRaises(SystemExit, msg=args):
                set_name.set_name(catalog, *args)

    def test_cli_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json"
            bc.dump_catalog(catalog_with(petkit=[image_entry("petkit")]), path)
            with redirect_stdout(io.StringIO()):
                set_name.main(["petkit", "PETKIT", "--catalog", str(path)])
            self.assertEqual(bc.load_catalog(path)["apps"]["petkit"]["name"], "PETKIT")

    def test_asking_for_what_is_already_there_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json"
            catalog = one_app("petkit", "PETKIT")
            catalog["apps"]["petkit"]["description"] = "Feeders and litter boxes"
            bc.dump_catalog(catalog, path)
            for argv in (["petkit", "PETKIT"], ["petkit", "--description", " Feeders  and litter boxes"],
                         ["petkit", "PETKIT", "--description", "Feeders and litter boxes"]):
                out = io.StringIO()
                with mock.patch.object(bc, "dump_catalog") as dump, redirect_stdout(out):
                    set_name.main([*argv, "--catalog", str(path)])
                dump.assert_not_called()
                self.assertIn("nothing to change", out.getvalue(), argv)


@unittest.skipUnless(shutil.which("bash") and shutil.which("git"), "needs bash and git")
class RenameWorkflowTest(unittest.TestCase):
    """Runs rename.yml's own step script in a scratch clone with a fake ``gh``:
    a no-op request must succeed without a commit, push or PR; a real rename
    must still push the branch and open the PR."""

    ROOT = Path(__file__).resolve().parent.parent

    def step_script(self):
        lines = (self.ROOT / ".github" / "workflows" / "rename.yml").read_text(encoding="utf-8").splitlines()
        start = next(i for i, l in enumerate(lines) if l.strip() == "- name: Open the rename PR")
        run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
        indent = len(lines[run + 1]) - len(lines[run + 1].lstrip())
        body = []
        for line in lines[run + 1:]:
            if line.strip() and len(line) - len(line.lstrip()) < indent:
                break
            body.append(line[indent:])
        return "\n".join(body) + "\n"

    def run_step(self, app, name="", description=""):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git = lambda *a, cwd: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)  # noqa: E731
        seed = tmp / "seed"
        shutil.copytree(self.ROOT / "scripts", seed / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(self.ROOT / "schema", seed / "schema")
        for policy_file in ("egress-baseline.json", "audit-exceptions.json"):
            shutil.copy(self.ROOT / policy_file, seed / policy_file)
        catalog = one_app("petkit", "PETKIT")
        catalog["apps"]["petkit"]["description"] = "Feeders and litter boxes"
        bc.dump_catalog(catalog, seed / "catalog.json")
        git("init", "-q", "-b", "main", cwd=seed)
        git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=seed)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed", cwd=seed)
        git("clone", "-q", "--bare", str(seed), str(tmp / "origin.git"), cwd=tmp)
        git("clone", "-q", str(tmp / "origin.git"), str(tmp / "work"), cwd=tmp)
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text('#!/bin/sh\necho "$*" >> "$GH_LOG"\n'
                      'case "$2" in create) echo https://github.com/x/y/pull/1;; esac\n', encoding="utf-8")
        gh.chmod(0o755)
        (tmp / "runner").mkdir()
        env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
               "APP": app, "NAME": name, "DESCRIPTION": description, "HAVE_PR_TOKEN": "true",
               "GH_LOG": str(tmp / "gh.log"), "GITHUB_STEP_SUMMARY": str(tmp / "summary.md"),
               "RUNNER_TEMP": str(tmp / "runner"), "GITHUB_SERVER_URL": "https://github.com",
               "GITHUB_REPOSITORY": "x/y", "GITHUB_RUN_ID": "1", "GITHUB_ACTOR": "t"}
        proc = subprocess.run(["bash", "-c", self.step_script()], cwd=tmp / "work", env=env,
                              capture_output=True, text=True)
        branches = subprocess.run(["git", "branch", "--list"], cwd=tmp / "origin.git",
                                  capture_output=True, text=True, check=True).stdout.split()
        read = lambda p: p.read_text(encoding="utf-8") if p.exists() else ""  # noqa: E731
        return proc, branches, read(tmp / "gh.log"), read(tmp / "summary.md")

    def test_nothing_to_change_exits_0_without_a_pr(self):
        for name, description in (("PETKIT", ""), ("", "Feeders and litter boxes"),
                                  ("PETKIT", "Feeders and litter boxes")):
            proc, branches, gh_log, summary = self.run_step("petkit", name, description)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("::notice::", proc.stdout)
            self.assertIn("nothing to change", summary)
            self.assertNotIn("rename/petkit", branches)
            self.assertEqual(gh_log, "")

    def test_a_real_rename_still_opens_the_pr(self):
        proc, branches, gh_log, summary = self.run_step("petkit", "PetKit Feeders")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("rename/petkit", branches)
        self.assertIn("pr create", gh_log)
        self.assertIn("pr merge", gh_log)
        self.assertIn("Rename petkit to PetKit Feeders", summary)


class CheckNamesTest(unittest.TestCase):
    def test_id_derived_names_need_the_allowlist(self):
        catalog = catalog_with(rheem_hpwh=[image_entry("rheem_hpwh")], weather=[image_entry("weather")])
        catalog["apps"]["rheem_hpwh"]["name"] = "Rheem Hpwh"
        catalog["apps"]["weather"]["name"] = "Weather"
        problems = validate.check_names(catalog)
        self.assertEqual(len(problems), 1)
        self.assertIn("rheem_hpwh", problems[0])
        self.assertIn("rename.yml", problems[0])
        catalog["apps"]["rheem_hpwh"]["name"] = "Rheem Water Heater"
        self.assertEqual(validate.check_names(catalog), [])

    def test_pagliacci_is_allowed_and_retired_apps_are_skipped(self):
        self.assertIn("pagliacci", validate.DEFAULT_NAME_OK)
        catalog = catalog_with(scenes=[image_entry("scenes", yanked=True)])
        self.assertEqual(validate.check_names(catalog), [])

    def run_main(self, catalog, enforce):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json"
            bc.dump_catalog(catalog, path)
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(validate, "ENFORCE_NAMES", enforce), \
                    mock.patch.dict("os.environ", {}, clear=False), redirect_stdout(out), redirect_stderr(err):
                import os
                os.environ.pop("GITHUB_ACTIONS", None)
                return validate.main([str(path)]), out.getvalue()

    def test_gate_off_warns_gate_on_fails_markup_always_fails(self):
        catalog = one_app("rheem_hpwh", "Rheem Hpwh")
        rc, out = self.run_main(catalog, enforce=False)
        self.assertEqual(rc, 0)
        self.assertIn("warning: rheem_hpwh: name 'Rheem Hpwh'", out)
        self.assertEqual(self.run_main(catalog, enforce=True)[0], 1)
        catalog["apps"]["rheem_hpwh"]["name"] = "Rheem <b>"
        self.assertEqual(self.run_main(catalog, enforce=False)[0], 1)

    def test_the_live_catalog(self):
        catalog = bc.load_catalog()
        problems = validate.check_names(catalog) + validate.check_words(catalog)
        if validate.ENFORCE_NAMES:
            self.assertEqual(problems, [])
        else:
            # Gate off: id-derived names and role words are warnings only, whatever app they are on
            # (a new app's first builder PR, an unrelated build). Nothing else may be wrong.
            gated = [p for p in problems if "made up from the id" in p or validate.ROLE_WORD_HINT in p]
            self.assertEqual([p for p in problems if p not in gated], [])
            self.assertEqual(self.run_main(catalog, enforce=False)[0], 0)

    def test_gate_off_never_fails_a_new_default_named_app(self):
        catalog = one_app("brand_new_thing", "Brand New Thing")  # not staged, not allowlisted
        rc, out = self.run_main(catalog, enforce=False)
        self.assertEqual(rc, 0, out)
        self.assertIn("warning: brand_new_thing: name 'Brand New Thing' is made up from the id", out)
        self.assertEqual(self.run_main(catalog, enforce=True)[0], 1)

    def test_an_allowlisted_id_accepts_only_its_reviewed_spelling(self):
        self.assertEqual(validate.DEFAULT_NAME_OK["lift_status"], "Lift Status")
        self.assertEqual(validate.check_names(one_app("lift_status", "Lift Status")), [])
        for other in ("lift status", "lift_status", "lift-status"):
            problems = validate.check_names(one_app("lift_status", other))
            self.assertEqual(len(problems), 1, other)
            self.assertIn("'lift_status': 'lift status'" if other == "lift status" else "made up from the id",
                          problems[0])
        self.assertEqual(validate.check_names(one_app("lift_status", "Sun Peaks Lifts")), [])  # curated: fine
        for app_id, name in validate.DEFAULT_NAME_OK.items():
            self.assertTrue(bc.id_derived(app_id, name), app_id)  # every exception is a real id-derived spelling


class RoleWordsTest(unittest.TestCase):
    """Store text people read: no "owner(s)" or "dashboard(s)" (the hub's test_role_names rule)."""

    def test_flags_role_words_in_names_and_descriptions(self):
        for field, text in (("description", "The lodge's stays (owner visits sign the screens in as admin)"),
                            ("description", "Radiant heating and heat-pump plant dashboard (Home Assistant)"),
                            ("description", "For Owners only"), ("description", "the owner's view"),
                            ("description", "Two DASHBOARDS"), ("name", "Owner Tools")):
            catalog = one_app("demo", "Demo")
            catalog["apps"]["demo"][field] = text
            problems = validate.check_words(catalog)
            self.assertEqual(len(problems), 1, text)
            self.assertIn(validate.ROLE_WORD_HINT, problems[0])

    def test_allows_the_fixed_text_and_lookalikes(self):
        for text in ("The lodge's stays (staff visits sign the screens in as admin), availability calendar",
                     "Radiant heating and heat-pump plant status (Home Assistant)",
                     "Ownership records", "A dashboarding-free app", "Downer Street", ""):
            catalog = one_app("demo", "Demo")
            catalog["apps"]["demo"]["description"] = text
            self.assertEqual(validate.check_words(catalog), [], text)
        retired = catalog_with(scenes=[image_entry("scenes", yanked=True)])
        retired["apps"]["scenes"]["description"] = "owner dashboard"
        self.assertEqual(validate.check_words(retired), [])

    def test_gated_like_id_derived_names(self):
        catalog = one_app("demo", "Demo Brand")
        catalog["apps"]["demo"]["description"] = "An owner dashboard"
        rc, out = CheckNamesTest.run_main(self, catalog, enforce=False)
        self.assertEqual(rc, 0)
        self.assertIn("retired role word 'owner'", out)
        self.assertEqual(CheckNamesTest.run_main(self, catalog, enforce=True)[0], 1)


class SetDescriptionTest(unittest.TestCase):
    def test_description_only_and_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json"
            bc.dump_catalog(one_app("stays", "Stays"), path)
            with redirect_stdout(io.StringIO()):
                set_name.main(["stays", "--description", "  The lodge's   stays (staff visits) ", "--catalog", str(path)])
            app = bc.load_catalog(path)["apps"]["stays"]
            self.assertEqual((app["name"], app["description"]), ("Stays", "The lodge's stays (staff visits)"))
            with redirect_stdout(io.StringIO()):
                set_name.main(["stays", "Lodge Stays", "--description", "Stays", "--catalog", str(path)])
            app = bc.load_catalog(path)["apps"]["stays"]
            self.assertEqual((app["name"], app["description"]), ("Lodge Stays", "Stays"))
            for argv in (["stays"], ["stays", "--description", "<b>x</b>"]):
                with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                    set_name.main([*argv, "--catalog", str(path)])


ICON_URL = f"https://raw.githubusercontent.com/{bc.ORG}/bdh-app-demo/v1.0.0/demo/static/demo/hub/icon.svg"


class IconRuleTest(unittest.TestCase):
    """The catalog accepts exactly the icons the hub draws (broker.names.catalog_icon)."""

    def test_icon_problem_matches_the_hub(self):
        repo = f"{bc.ORG}/bdh-app-demo"
        self.assertIsNone(bc.icon_problem(ICON_URL, repo))
        self.assertIsNone(bc.icon_problem(ICON_URL.replace(f"/{bc.ORG}/", "/blackdiamondlodge/"), repo))
        for bad in (ICON_URL.replace("https:", "http:"), ICON_URL.replace("raw.githubusercontent.com", "evil.example"),
                    ICON_URL.replace(f"/{bc.ORG}/", "/someone/"), ICON_URL.replace("bdh-app-demo", "bdh-app-other"),
                    ICON_URL + "?x=1", ICON_URL + "#x", ICON_URL.replace("icon.svg", "icon.png"),
                    ICON_URL.replace("/demo/static/", "/../static/"), ICON_URL.replace("/demo/static/", "//static/"),
                    f"https://raw.githubusercontent.com/{bc.ORG}/bdh-app-demo/icon.svg",
                    "javascript:alert(1)", "data:image/svg+xml,<svg/>", "", None):
            self.assertIsNotNone(bc.icon_problem(bad, repo), repr(bad))
        self.assertIsNotNone(bc.icon_problem(ICON_URL, ""))

    def test_validate_rejects_an_icon_the_hub_would_refuse(self):
        catalog = catalog_with(demo=[image_entry()])
        catalog["apps"]["demo"]["icon"] = ICON_URL.replace("icon.svg", "icon.png")
        self.assertTrue(any("plain .svg" in e for e in valid(catalog)))
        catalog["apps"]["demo"]["icon"] = ICON_URL
        self.assertEqual(valid(catalog), [])

    def test_icon_url_skips_icons_the_hub_would_refuse(self):
        repo = f"{bc.ORG}/bdh-app-demo"
        self.assertEqual(bc.icon_url(repo, "v1.0.0", "demo/static/demo/hub/icon.svg"), ICON_URL)
        self.assertIsNone(bc.icon_url(repo, "v1.0.0", "demo/static/demo/icon.png"))
        self.assertIsNone(bc.icon_url(repo, "v1.0.0", None))


class IconFollowsNewestTest(unittest.TestCase):
    """The icon follows the newest version: dropped when that wheel has none,
    kept when the wheel couldn't be read."""

    def setUp(self):
        self.catalog = catalog_with(demo=[image_entry()])
        self.catalog["apps"]["demo"]["icon"] = ICON_URL

    def test_a_newest_wheel_without_an_icon_drops_it(self):
        item = built(version="2.1.0")
        del item["app"]["icon"]
        item["icon_known"] = True
        builder.apply(self.catalog, [item])
        self.assertNotIn("icon", self.catalog["apps"]["demo"])
        self.assertEqual(valid(self.catalog), [])

    def test_an_unreadable_wheel_keeps_it(self):
        item = built(version="2.1.0")
        del item["app"]["icon"]
        item["icon_known"] = False
        builder.apply(self.catalog, [item])
        self.assertEqual(self.catalog["apps"]["demo"]["icon"], ICON_URL)

    def test_an_older_version_never_touches_it(self):
        self.catalog["apps"]["demo"]["versions"].insert(0, image_entry(version="3.0.0", digest="f"))
        item = built(version="2.1.0")
        del item["app"]["icon"]
        item["icon_known"] = True
        builder.apply(self.catalog, [item])
        self.assertEqual(self.catalog["apps"]["demo"]["icon"], ICON_URL)

    def test_make_entry_says_whether_the_wheel_was_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "bdh_app_demo-2.0.0-py3-none-any.whl").write_bytes(b"not a zip")
            (d / "bdh-app.json").write_text(json.dumps({
                "id": "demo", "version": "2.0.0", "wheel": "bdh_app_demo-2.0.0-py3-none-any.whl",
                "manifest": {"id": "demo", "api_version": 2}}))
            args = SimpleNamespace(artifacts=tmp, repo=f"{bc.ORG}/bdh-app-demo", tag="v2.0.0",
                                   image=f"{bc.image_repo('demo')}@sha256:{'a' * 64}", base=BASE1,
                                   build="gh-5.1", attestation_url="u", changelog="",
                                   released_at="2026-01-01T00:00:00Z", name="")
            with redirect_stderr(io.StringIO()):
                item = builder.make_entry(args)  # a real read failure
            self.assertFalse(item["icon_known"])
            self.assertNotIn("icon", item["app"])
            with mock.patch.object(builder, "app_info", return_value={"read": True, "icon_path": None}):
                item = builder.make_entry(args)
            self.assertTrue(item["icon_known"])
            self.assertNotIn("icon", item["app"])
            with mock.patch.object(builder, "app_info",
                                   return_value={"read": True, "icon_path": "demo/static/demo/icon.png"}), \
                    redirect_stderr(io.StringIO()) as err:
                item = builder.make_entry(args)
            self.assertNotIn("icon", item["app"])  # a PNG the hub won't draw: no icon, with a warning
            self.assertIn("not one the hub draws", err.getvalue())


class AddVersionIconTest(unittest.TestCase):
    setUp = AddVersionKeepsNamesTest.setUp
    add = AddVersionKeepsNamesTest.add

    def test_a_newest_version_without_an_icon_drops_it(self):
        self.assertIn("icon", self.add("1.0.0", TILELESS))
        path = make_wheel(self.tmp.name, version="1.1.0", plugin=TILELESS)
        stripped = Path(self.tmp.name) / "bdh_app_demo-1.1.0-py3-none-any.whl.tmp"
        with zipfile.ZipFile(path) as src, zipfile.ZipFile(stripped, "w") as dst:
            for n in src.namelist():
                if not n.endswith("icon.svg"):
                    dst.writestr(n, src.read(n))
        stripped.replace(path)
        with redirect_stdout(io.StringIO()):
            add_version.main(["--wheel", str(path), "--repo", WHEEL_REPO, "--catalog", str(self.catalog),
                              "--released-at", "2026-01-01T00:00:00Z"])
        self.assertNotIn("icon", json.loads(self.catalog.read_text())["apps"]["demo"])


if __name__ == "__main__":
    unittest.main()
