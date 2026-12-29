import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import bdhcatalog as bc  # noqa: E402
import builder  # noqa: E402
import promote  # noqa: E402
import registry  # noqa: E402
import validate  # noqa: E402

BASE1 = f"{bc.BASE_REPO}@sha256:{'1' * 64}"
BASE2 = f"{bc.BASE_REPO}@sha256:{'2' * 64}"


def image_entry(app_id="demo", version="2.0.0", digest="a", base=BASE1, **extra):
    repo = f"{bc.ORG}/bdh-app-{app_id}"
    entry = {
        "version": version,
        "kind": "image",
        "hub_api": 2,
        "image": f"{bc.image_repo(app_id)}@sha256:{digest * 64}",
        "base": base,
        "build": "gh-1.1",
        "wheel_url": f"https://github.com/{repo}/releases/download/v{version}/bdh_app_{app_id}-{version}-py3-none-any.whl",
        "sha256": "f" * 64,
        "permissions": ["alerts"],
        "network": "outbound",
        "lifecycle": "on_demand",
        "memory_mb": 96,
        "companions": [],
        "provides": [],
        "custom_base": False,
        "changelog": "",
        "released_at": "2026-01-01T00:00:00Z",
        "built_at": "2026-01-01T00:00:00Z",
        "attestation": {"url": f"https://github.com/{bc.CATALOG_REPO}/attestations/1",
                        "signer_workflow": bc.BUILDER_WORKFLOW},
    }
    entry.update(extra)
    return entry


def catalog_with(**apps):
    return {"schema": 1, "apps": {
        app_id: {"name": app_id.title(), "description": "", "repo": f"{bc.ORG}/bdh-app-{app_id}",
                 "versions": versions}
        for app_id, versions in apps.items()}}


def valid(catalog):
    return validate.check_schema(catalog) + validate.check_semantics(catalog)


class ImageEntryTest(unittest.TestCase):
    def test_image_entry_is_valid(self):
        self.assertEqual(valid(catalog_with(demo=[image_entry()])), [])

    def test_image_must_be_the_apps_own_digest_pinned_repo(self):
        other = catalog_with(demo=[image_entry(image=f"{bc.image_repo('other')}@sha256:{'a' * 64}")])
        self.assertTrue(any("image must be" in e for e in valid(other)))
        tag = catalog_with(demo=[image_entry(image=f"{bc.image_repo('demo')}:2.0.0")])
        self.assertTrue(validate.check_schema(tag))
        foreign = catalog_with(demo=[image_entry(image=f"docker.io/x/bdh-app-demo@sha256:{'a' * 64}")])
        self.assertTrue(validate.check_schema(foreign))

    def test_hub_api_2_wheel_must_be_yanked(self):
        wheel = image_entry()
        for k in ("kind", "image", "base", "build", "custom_base", "built_at", "attestation"):
            del wheel[k]
        wheel.update(requires_sdk=">=0.20", requires=[], manifest_declared=True)
        catalog = catalog_with(demo=[wheel])
        self.assertTrue(any("must be kind image" in e for e in valid(catalog)))
        wheel["yanked"] = "retired"
        self.assertEqual(valid(catalog), [])

    def test_image_entry_hub_api_at_least_2(self):
        self.assertTrue(validate.check_schema(catalog_with(demo=[image_entry(hub_api=1)])))

    def test_rebuild_may_change_image_fields_only(self):
        base = catalog_with(demo=[image_entry()])
        new = copy.deepcopy(base)
        new["apps"]["demo"]["versions"][0].update(image=f"{bc.image_repo('demo')}@sha256:{'b' * 64}",
                                                   base=BASE2, build="gh-2.1")
        self.assertEqual(validate.check_immutable(new, base), [])
        new["apps"]["demo"]["versions"][0]["permissions"] = ["alerts", "ha.write"]
        self.assertTrue(any("permissions changed" in e for e in validate.check_immutable(new, base)))
        same_image = copy.deepcopy(base)
        same_image["apps"]["demo"]["versions"][0]["base"] = BASE2
        self.assertTrue(any("without a new image" in e for e in validate.check_immutable(same_image, base)))


class PullRequestRulesTest(unittest.TestCase):
    def setUp(self):
        self.base = catalog_with(demo=[image_entry()], other=[image_entry("other")])

    def test_version_bump_needs_no_label(self):
        new = copy.deepcopy(self.base)
        new["apps"]["demo"]["versions"].insert(0, image_entry(version="2.1.0", digest="c"))
        self.assertEqual(validate.check_pr(new, self.base), [])

    def test_two_apps_in_one_pr_are_rejected(self):
        new = copy.deepcopy(self.base)
        new["apps"]["demo"]["versions"].insert(0, image_entry(version="2.1.0", digest="c"))
        new["apps"]["other"]["versions"].insert(0, image_entry("other", version="2.1.0", digest="c"))
        errors = validate.check_pr(new, self.base)
        self.assertTrue(any("changes 2 apps" in e for e in errors))

    def test_base_bump_may_touch_every_app(self):
        new = copy.deepcopy(self.base)
        for app in new["apps"].values():
            app["versions"][0].update(image=app["versions"][0]["image"][:-64] + "d" * 64,
                                      base=BASE2, build="gh-9.1")
        self.assertEqual(validate.check_pr(new, self.base), [])
        new["apps"]["other"]["versions"][0]["base"] = f"{bc.BASE_REPO}@sha256:{'3' * 64}"
        self.assertTrue(validate.check_pr(new, self.base))
        new["apps"]["other"]["versions"][0]["base"] = BASE2
        new["apps"]["other"]["versions"][0]["changelog"] = "sneaky"
        self.assertTrue(validate.check_pr(new, self.base))

    def test_manifest_changes_and_new_apps_need_no_label(self):
        for field, value in (("permissions", ["alerts", "ha.write"]), ("network", "lan"),
                             ("companions", ["go2rtc"]), ("custom_base", True)):
            with self.subTest(field=field):
                new = copy.deepcopy(self.base)
                new["apps"]["demo"]["versions"].insert(
                    0, image_entry(version="2.1.0", digest="c", **{field: value}))
                self.assertEqual(validate.check_pr(new, self.base), [])
        new = copy.deepcopy(self.base)
        new["apps"].update(catalog_with(third=[image_entry("third")])["apps"])
        self.assertEqual(validate.check_pr(new, self.base), [])


class RegistryCheckTest(unittest.TestCase):
    def test_layers_must_start_with_the_base(self):
        base = {"rootfs": {"diff_ids": ["sha256:a", "sha256:b"]}}
        registry.check_built_on({"rootfs": {"diff_ids": ["sha256:a", "sha256:b", "sha256:c"]}}, base)
        for bad in (["sha256:a"], ["sha256:x", "sha256:b", "sha256:c"]):
            with self.assertRaises(registry.RegistryError):
                registry.check_built_on({"rootfs": {"diff_ids": bad}}, base)

    def test_check_image_labels(self):
        configs = {
            "app": {"rootfs": {"diff_ids": ["sha256:a", "sha256:c"]},
                    "config": {"Labels": {"org.blackdiamondlodge.bdh.app": "demo",
                                          "org.blackdiamondlodge.bdh.version": "2.0.0"}}},
            "base": {"rootfs": {"diff_ids": ["sha256:a"]}, "config": {"Labels": {}}},
        }
        reg = SimpleNamespace(config=lambda ref: configs["base" if "runtime" in ref else "app"])
        self.assertEqual(validate.check_image("demo", image_entry(), reg), [])
        self.assertTrue(validate.check_image("demo", image_entry(version="2.0.1"), reg))


class BuilderTest(unittest.TestCase):
    def test_plan_new_releases_and_stale_bases(self):
        catalog = catalog_with(demo=[image_entry()], other=[image_entry("other", base=BASE2)])
        releases = {f"{bc.ORG}/bdh-app-demo": "v2.0.0", f"{bc.ORG}/bdh-app-new": "v1.0.0"}
        plan = builder.plan(catalog, BASE2, releases)
        self.assertEqual([(i["app"], i["tag"], i["reason"]) for i in plan],
                         [("new", "v1.0.0", "new"), ("demo", "v2.0.0", "rebuild")])
        self.assertEqual(len(builder.plan(catalog, BASE2, releases, rebuild_all=True)), 3)
        self.assertEqual([i["app"] for i in builder.plan(catalog, BASE2, releases, apps=["demo"])], ["demo"])
        self.assertEqual([i["app"] for i in builder.plan(catalog, BASE2, releases, apps=["new"])], ["new"])

    def test_renamed_app_hands_its_repo_to_the_new_id(self):
        repo = f"{bc.ORG}/bdh-app-demo"
        old = image_entry("pizza", "0.1.0b4", channel="beta",
                          wheel_url=f"https://github.com/{repo}/releases/download/v0.1.0b4/pizza-0.1.0b4-py3-none-any.whl")
        catalog = catalog_with(pizza=[old])
        catalog["apps"]["pizza"]["repo"] = repo
        new = image_entry(version="0.1.0b5", channel="beta")
        both = copy.deepcopy(catalog)
        both["apps"]["demo"] = {"name": "Demo", "description": "", "repo": repo, "versions": [new]}
        self.assertTrue(any("already holds app" in e for e in valid(both)))
        both["apps"]["pizza"]["versions"][0]["yanked"] = "renamed to demo"
        self.assertEqual(valid(both), [])
        retired = copy.deepcopy(catalog)
        retired["apps"]["pizza"]["versions"][0]["yanked"] = "renamed to demo"
        # The retired app's own old release isn't new for anyone; the next one goes to the repo's new id.
        self.assertEqual(builder.plan(retired, BASE1, {repo: "v0.1.0b4"}), [])
        self.assertEqual([(i["app"], i["tag"]) for i in builder.plan(retired, BASE1, {repo: "v0.1.0b5"})],
                         [("demo", "v0.1.0b5")])
        self.assertEqual([i["app"] for i in builder.plan(retired, BASE1, {repo: "v0.1.0b5"}, apps=["demo"])],
                         ["demo"])

    def test_plan_app_filter_normalises_names_and_rejects_unknown(self):
        catalog = catalog_with(demo=[image_entry()])
        releases = {f"{bc.ORG}/bdh-app-snow-report": "v1.0.0"}
        for name in ("snow_report", "snow-report", "bdh-app-snow-report", "Snow_Report"):
            self.assertEqual([i["repo"] for i in builder.plan(catalog, BASE2, releases, apps=[name])],
                             [f"{bc.ORG}/bdh-app-snow-report"], name)
        with self.assertRaisesRegex(ValueError, "nope"):
            builder.plan(catalog, BASE2, releases, apps=["snow_report", "nope"])

    def test_connector_repos_are_app_repos(self):
        self.assertTrue(bc.is_app_repo("bdh-connector-rheem-hpwh"))
        self.assertTrue(bc.is_app_repo("bdh-app-weather"))
        self.assertFalse(bc.is_app_repo("bdh-app-catalog"))
        self.assertFalse(bc.is_app_repo("bdh-sdk"))
        self.assertEqual(bc.repo_app_name(f"{bc.ORG}/bdh-connector-rheem-hpwh"), "rheem-hpwh")
        releases = {f"{bc.ORG}/bdh-connector-rheem-hpwh": "v0.1.0b1"}
        for name in ("rheem_hpwh", "rheem-hpwh", "bdh-connector-rheem-hpwh"):
            plan = builder.plan(catalog_with(demo=[image_entry()]), BASE2, releases, apps=[name])
            self.assertEqual([(i["repo"], i["tag"], i["reason"]) for i in plan],
                             [(f"{bc.ORG}/bdh-connector-rheem-hpwh", "v0.1.0b1", "new")], name)

    def test_apply_new_version_and_rebuild(self):
        catalog = catalog_with(demo=[image_entry()])
        app = {"name": "Demo", "description": "A demo", "repo": f"{bc.ORG}/bdh-app-demo"}
        new = {"app_id": "demo", "app": app, "entry": image_entry(version="2.1.0", digest="c")}
        before = copy.deepcopy(catalog)
        rebuilds, news = builder.apply(catalog, [new])
        self.assertEqual((rebuilds, news), ([], ["demo"]))
        self.assertEqual([v["version"] for v in catalog["apps"]["demo"]["versions"]], ["2.1.0", "2.0.0"])
        self.assertEqual(catalog["apps"]["demo"]["description"], "A demo")
        self.assertEqual(valid(catalog) + validate.check_immutable(catalog, before), [])

        before = copy.deepcopy(catalog)
        rebuilt = {"app_id": "demo", "app": app,
                   "entry": image_entry(version="2.1.0", digest="e", base=BASE2, changelog="ignored")}
        self.assertEqual(builder.apply(catalog, [rebuilt]), (["demo"], []))
        v = catalog["apps"]["demo"]["versions"][0]
        self.assertEqual((v["base"], v["changelog"]), (BASE2, ""))
        self.assertEqual(validate.check_immutable(catalog, before) + validate.check_pr(catalog, before), [])
        out = builder.outputs(before, catalog, [rebuilt], ["demo"], [])
        self.assertEqual(out["group"], f"base-{'2' * 12}")

    def test_entry_from_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "bdh_app_demo-2.0.0-py3-none-any.whl").write_bytes(b"not really a wheel")
            (d / "bdh-app.json").write_text(json.dumps({
                "id": "demo", "distribution": "bdh-app-demo", "version": "2.0.0",
                "wheel": "bdh_app_demo-2.0.0-py3-none-any.whl", "custom_base": False,
                "manifest": {"id": "demo", "api_version": 2, "permissions": ["speakers", "alerts"],
                             "network": "lan", "lifecycle": "always", "memory_mb": 128,
                             "companions": ["go2rtc"], "provides": []}}))
            args = SimpleNamespace(artifacts=tmp, repo=f"{bc.ORG}/bdh-app-demo", tag="v2.0.0",
                                   image=f"{bc.image_repo('demo')}@sha256:{'a' * 64}", base=BASE1,
                                   build="gh-5.1", attestation_url=f"https://github.com/{bc.CATALOG_REPO}/attestations/7",
                                   changelog="hi", released_at="2026-01-01T00:00:00Z")
            item = builder.make_entry(args)
            self.assertEqual(item["entry"]["permissions"], ["alerts", "speakers"])
            self.assertEqual(item["app"]["name"], "Demo")
            self.assertEqual(valid(catalog_with(demo=[item["entry"]])), [])
            args.image = f"{bc.image_repo('other')}@sha256:{'a' * 64}"
            with self.assertRaises(SystemExit):
                builder.make_entry(args)


class ChannelTest(unittest.TestCase):
    def beta(self, version="2.1.0b1", **extra):
        return image_entry(version=version, **{"digest": "b", "channel": "beta", **extra})

    def test_versions_and_channels(self):
        self.assertEqual(valid(catalog_with(demo=[self.beta(), image_entry()])), [])
        self.assertEqual(valid(catalog_with(demo=[self.beta(channel="stable")])), [])
        no_channel = image_entry(version="2.1.0b1")
        self.assertTrue(any("declare its channel" in e for e in valid(catalog_with(demo=[no_channel]))))
        final_beta = image_entry(channel="beta")
        self.assertTrue(any("only pre-release" in e for e in valid(catalog_with(demo=[final_beta]))))
        self.assertTrue(validate.check_schema(catalog_with(demo=[self.beta(channel="nightly")])))

    def test_new_versions_join_their_channel_and_only_beta_is_promoted(self):
        base = catalog_with(demo=[image_entry()])
        added = catalog_with(demo=[self.beta(), image_entry()])
        self.assertEqual(validate.check_immutable(added, base), [])
        as_stable = catalog_with(demo=[self.beta(channel="stable"), image_entry()])
        self.assertTrue(any("added as beta" in e for e in validate.check_immutable(as_stable, base)))
        new_app = catalog_with(demo=[image_entry()], other=[image_entry("other", "1.0.0rc1", channel="stable")])
        self.assertTrue(any("added as beta" in e for e in validate.check_immutable(new_app, base)))
        self.assertTrue(any("only be promoted" in e for e in validate.check_immutable(added, as_stable)))

    def test_promote_flips_the_channel_only(self):
        base = catalog_with(demo=[self.beta(), image_entry()])
        catalog = copy.deepcopy(base)
        promote.promote(catalog, "demo", "v2.1.0b1")
        entry = catalog["apps"]["demo"]["versions"][0]
        self.assertEqual(entry, {**self.beta(), "channel": "stable"})
        self.assertEqual(valid(catalog) + validate.check_immutable(catalog, base)
                         + validate.check_pr(catalog, base), [])
        for args in (("demo", "2.1.0b1"), ("demo", "2.0.0"), ("demo", "9.9.9"), ("nope", "2.1.0b1")):
            with self.assertRaises(SystemExit, msg=args):
                promote.promote(catalog, *args)

    def test_newest_release_per_channel_by_pep440(self):
        tags = ["v2.9.0", "v2.10.0", "v2.11.0b2", "v2.11.0rc1", "v2.11.0a5", "junk", "v2.9.0b1"]
        self.assertEqual(builder.newest_per_channel(tags), ["v2.10.0", "v2.11.0rc1"])
        self.assertEqual(builder.newest_per_channel(["v1.0.0"]), ["v1.0.0"])

    def test_plan_builds_betas_and_rebuilds_each_channel(self):
        repo = f"{bc.ORG}/bdh-app-demo"
        catalog = catalog_with(demo=[image_entry()])
        plan = builder.plan(catalog, BASE1, {repo: ["v2.0.0", "v2.1.0b1"]})
        self.assertEqual([(i["tag"], i["reason"]) for i in plan], [("v2.1.0b1", "new")])
        # Stable first when both are new; the next run picks up the beta.
        plan = builder.plan(catalog, BASE1, {repo: ["v2.0.1", "v2.1.0b1"]})
        self.assertEqual([i["tag"] for i in plan], ["v2.0.1"])
        # An old pre-release (before the cataloged stable) is never added.
        self.assertEqual(builder.plan(catalog, BASE1, {repo: ["v2.0.0", "v2.0.0b1"]}), [])
        # A stable fix ships while a newer beta is out.
        catalog = catalog_with(demo=[self.beta(), image_entry()])
        plan = builder.plan(catalog, BASE1, {repo: ["v2.0.1", "v2.1.0b1"]})
        self.assertEqual([i["tag"] for i in plan], ["v2.0.1"])
        plan = builder.plan(catalog, BASE2, {repo: ["v2.0.0", "v2.1.0b1"]})
        self.assertEqual([(i["tag"], i["reason"]) for i in plan],
                         [("v2.0.0", "rebuild"), ("v2.1.0b1", "rebuild")])
        promoted = catalog_with(demo=[self.beta(channel="stable"), image_entry()])
        self.assertEqual([i["tag"] for i in builder.plan(promoted, BASE2, {})], ["v2.1.0b1"])

    def test_apply_keeps_the_channel(self):
        catalog = catalog_with(demo=[image_entry()])
        app = {"name": "Demo", "description": "", "repo": f"{bc.ORG}/bdh-app-demo"}
        before = copy.deepcopy(catalog)
        builder.apply(catalog, [{"app_id": "demo", "app": app, "entry": self.beta()}])
        self.assertEqual(catalog["apps"]["demo"]["versions"][0]["channel"], "beta")
        self.assertEqual(valid(catalog) + validate.check_immutable(catalog, before), [])
        promote.promote(catalog, "demo", "2.1.0b1")
        rebuilt = self.beta(digest="e", base=BASE2)
        self.assertEqual(builder.apply(catalog, [{"app_id": "demo", "app": app, "entry": rebuilt}]),
                         (["demo"], []))
        self.assertEqual(catalog["apps"]["demo"]["versions"][0]["channel"], "stable")


BASE3 = f"{bc.BASE_REPO}@sha256:{'3' * 64}"


class ChannelBaseTest(unittest.TestCase):
    """Stable versions build on the stable base (hub-api-N, a final bdh-sdk);
    beta versions on the beta base (hub-api-N-beta, maybe a pre-release SDK)."""
    REPO = f"{bc.ORG}/bdh-app-demo"

    def beta(self, version="2.1.0b1", **extra):
        return image_entry(version=version, **{"digest": "b", "channel": "beta", **extra})

    def assert_channel_bases(self, catalog, bases, plan):
        versions = {v["version"]: v for app in catalog["apps"].values() for v in app["versions"]}
        for item in plan:
            version = item["tag"].removeprefix("v")
            channel = bc.channel(versions[version]) if version in versions else bc.channel_for(version)
            self.assertEqual(item["base"], bases[channel], item)
            if channel == bc.STABLE:
                self.assertNotEqual(bc.digest(item["base"]), bc.digest(bases[bc.BETA]), item)

    def test_stable_versions_are_never_planned_onto_the_beta_base(self):
        bases = {bc.STABLE: BASE1, bc.BETA: BASE2}
        cases = [
            (catalog_with(demo=[self.beta(), image_entry()]), {}),
            (catalog_with(demo=[self.beta(base=BASE3), image_entry(base=BASE3)]), {}),
            (catalog_with(demo=[image_entry(base=BASE2)]), {}),
            (catalog_with(demo=[self.beta(channel="stable", base=BASE2), image_entry()]), {}),
            (catalog_with(demo=[image_entry()]), {self.REPO: ["v2.0.1", "v2.1.0b1"]}),
            (catalog_with(demo=[image_entry()]), {self.REPO: ["v2.0.0", "v2.1.0b1"]}),
            (catalog_with(), {self.REPO: "v1.0.0"}),
        ]
        for catalog, releases in cases:
            for rebuild_all in (False, True):
                plan = builder.plan(catalog, bases, releases, rebuild_all=rebuild_all)
                self.assert_channel_bases(catalog, bases, plan)

        # A stable version that was (wrongly) built on the beta base moves back to the stable one.
        plan = builder.plan(catalog_with(demo=[image_entry(base=BASE2)]), bases, {})
        self.assertEqual([(i["tag"], i["reason"], i["base"]) for i in plan], [("v2.0.0", "rebuild", BASE1)])
        # A promoted pre-release is stable: it follows the stable base, not the beta one.
        promoted = catalog_with(demo=[self.beta(channel="stable", base=BASE2), image_entry()])
        self.assertEqual([(i["tag"], i["base"]) for i in builder.plan(promoted, bases, {})], [("v2.1.0b1", BASE1)])
        # New releases: a final release on the stable base, a pre-release on the beta base.
        plan = builder.plan(catalog_with(demo=[image_entry()]), bases, {self.REPO: ["v2.0.1", "v2.1.0b1"]})
        self.assertEqual([(i["tag"], i["base"]) for i in plan], [("v2.0.1", BASE1)])
        plan = builder.plan(catalog_with(demo=[image_entry()]), bases, {self.REPO: ["v2.0.0", "v2.1.0b1"]})
        self.assertEqual([(i["tag"], i["base"]) for i in plan], [("v2.1.0b1", BASE2)])

    def test_beta_versions_follow_the_beta_base(self):
        catalog = catalog_with(demo=[self.beta(), image_entry()])
        plan = builder.plan(catalog, {bc.STABLE: BASE1, bc.BETA: BASE3}, {})
        self.assertEqual([(i["tag"], i["reason"], i["base"]) for i in plan], [("v2.1.0b1", "rebuild", BASE3)])

    def test_no_rebuilds_while_each_channel_is_on_its_base(self):
        catalog = catalog_with(demo=[self.beta(base=BASE2), image_entry()],
                               other=[image_entry("other")])
        self.assertEqual(builder.plan(catalog, {bc.STABLE: BASE1, bc.BETA: BASE2}, {}), [])
        # The beta base moving (a new pre-release SDK) touches only beta versions.
        plan = builder.plan(catalog, {bc.STABLE: BASE1, bc.BETA: BASE3}, {})
        self.assertEqual([(i["app"], i["tag"], i["base"]) for i in plan], [("demo", "v2.1.0b1", BASE3)])
        # The old org's name for the same stable base is no reason to rebuild.
        old_org = BASE1.replace(f"/{bc.ORG}/", "/blackdiamondlodge/")
        self.assertEqual(builder.plan(catalog, {bc.STABLE: old_org, bc.BETA: BASE2}, {}), [])

    def test_current_bases_falls_back_to_stable_without_a_beta_tag(self):
        class Reg:
            def __init__(self, tags, error="HTTP 404"):
                self.tags, self.error = tags, error

            def digest(self, ref):
                tag = ref.rsplit(":", 1)[1]
                if tag not in self.tags:
                    raise registry.RegistryError(f"{ref}: {self.error}")
                return self.tags[tag]

        one, two = f"sha256:{'1' * 64}", f"sha256:{'2' * 64}"
        api = f"hub-api-{builder.HUB_API}"
        self.assertEqual(builder.current_bases(Reg({api: one, f"{api}-beta": two})),
                         {bc.STABLE: BASE1, bc.BETA: BASE2})
        self.assertEqual(builder.current_bases(Reg({api: one})), {bc.STABLE: BASE1, bc.BETA: BASE1})
        with self.assertRaises(registry.RegistryError):
            builder.current_bases(Reg({api: one}, error="HTTP 500"))

    def test_pr_validation_keeps_stable_versions_on_the_stable_base(self):
        check = validate.check_stable_bases
        base = catalog_with(demo=[self.beta(base=BASE2), image_entry()])
        promoted = copy.deepcopy(base)
        promote.promote(promoted, "demo", "2.1.0b1")
        self.assertTrue(any("stable runtime base" in e for e in check(promoted, base, BASE1)))
        self.assertEqual(check(promoted, base, BASE2), [])
        rebuilt_on_beta = catalog_with(demo=[self.beta(base=BASE2), image_entry(digest="e", base=BASE2)])
        self.assertTrue(any("stable runtime base" in e for e in check(rebuilt_on_beta, base, BASE1)))
        rebuilt = catalog_with(demo=[self.beta(base=BASE3), image_entry(digest="e", base=BASE1)])
        self.assertEqual(check(rebuilt, base, BASE1), [])
        added = catalog_with(demo=[image_entry("demo", "2.2.0", digest="c", base=BASE2), self.beta(base=BASE2),
                                   image_entry()])
        self.assertTrue(any("2.2.0" in e for e in check(added, base, BASE1)))
        # Untouched stable versions on older bases are left alone.
        self.assertEqual(check(base, base, BASE3), [])
        self.assertEqual(check(base, None, BASE3), [])


class MinHubTest(unittest.TestCase):
    """min_hub (issue #579): the builder carries PluginSpec.min_hub from the
    image's manifest into the entry (the supervisor and hub read it there),
    only when set; validation type-checks it and requires >= 1 for scoped
    ha.call grants (hub level 1 brought them)."""

    SCOPED = "ha.call:switch.turn_on@pick:switch.*"

    def make(self, tmp, **manifest_extra):
        d = Path(tmp)
        (d / "bdh_app_demo-2.0.0-py3-none-any.whl").write_bytes(b"not really a wheel")
        manifest = {"id": "demo", "api_version": 2, "permissions": ["alerts"], "network": "outbound",
                    "lifecycle": "on_demand", "memory_mb": 96, "companions": [], "provides": [],
                    **manifest_extra}
        (d / "bdh-app.json").write_text(json.dumps({
            "id": "demo", "distribution": "bdh-app-demo", "version": "2.0.0",
            "wheel": "bdh_app_demo-2.0.0-py3-none-any.whl", "custom_base": False, "manifest": manifest}))
        args = SimpleNamespace(artifacts=tmp, repo=f"{bc.ORG}/bdh-app-demo", tag="v2.0.0",
                               image=f"{bc.image_repo('demo')}@sha256:{'a' * 64}", base=BASE1,
                               build="gh-5.1", attestation_url=f"https://github.com/{bc.CATALOG_REPO}/attestations/7",
                               changelog="", released_at="2026-01-01T00:00:00Z")
        return builder.make_entry(args)

    def test_entry_carries_min_hub_from_the_manifest(self):
        for level in (1, 3, bc.MAX_HUB_LEVEL):
            with self.subTest(level=level), tempfile.TemporaryDirectory() as tmp:
                item = self.make(tmp, min_hub=level)
                self.assertEqual(item["entry"]["min_hub"], level)
                self.assertEqual(valid(catalog_with(demo=[item["entry"]])), [])

    def test_entry_leaves_min_hub_out_when_the_app_sets_none(self):
        # The SDK omits min_hub when it is 0; a null or 0 written into the
        # entry would read as "needs a newer hub" on the hub.
        for extra in ({}, {"min_hub": 0}, {"min_hub": None}):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as tmp:
                self.assertNotIn("min_hub", self.make(tmp, **extra)["entry"])

    def test_entry_refuses_a_malformed_min_hub(self):
        for bad in ("1", True, -1, 1.5, bc.MAX_HUB_LEVEL + 1, [1]):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(SystemExit):
                    self.make(tmp, min_hub=bad)

    def test_apply_keeps_min_hub_and_a_rebuild_never_changes_it(self):
        # apply() rewrites every image entry through ENTRY_KEYS: a field the
        # builder sets but ENTRY_KEYS lacks is silently dropped from catalog.json.
        with tempfile.TemporaryDirectory() as tmp:
            item = self.make(tmp, min_hub=1)
        for field in item["entry"]:
            self.assertIn(field, builder.ENTRY_KEYS)
        catalog = catalog_with(other=[image_entry("other")])
        builder.apply(catalog, [item])
        v = catalog["apps"]["demo"]["versions"][0]
        self.assertEqual(v["min_hub"], 1)
        self.assertEqual(list(v).index("min_hub"), list(v).index("hub_api") + 1)
        self.assertEqual(builder.item_state(catalog, item, None)[0], builder.EXACT)
        before = copy.deepcopy(catalog)
        rebuild = {**item, "entry": {**item["entry"], "image": f"{bc.image_repo('demo')}@sha256:{'b' * 64}",
                                     "base": BASE2, "build": "gh-6.1"}}
        builder.apply(catalog, [rebuild])
        self.assertEqual(catalog["apps"]["demo"]["versions"][0]["min_hub"], 1)
        self.assertEqual(validate.check_immutable(catalog, before), [])
        # An existing entry without min_hub stays without it on a rebuild.
        plain = catalog_with(demo=[image_entry()])
        builder.apply(plain, [{**rebuild, "entry": {**rebuild["entry"], "version": "2.0.0"}}])
        self.assertNotIn("min_hub", plain["apps"]["demo"]["versions"][0])

    def test_validate_type_checks_min_hub(self):
        self.assertEqual(valid(catalog_with(demo=[image_entry(min_hub=1)])), [])
        for bad in (0, -1, "1", True, 1.5, None, bc.MAX_HUB_LEVEL + 1):
            with self.subTest(bad=bad):
                catalog = catalog_with(demo=[image_entry(min_hub=bad)])
                self.assertTrue(validate.check_schema(catalog))
                self.assertTrue(any("min_hub must be" in e for e in validate.check_semantics(catalog)))

    def test_schema_bound_matches_the_sdk_and_supervisor(self):
        prop = json.loads(bc.SCHEMA.read_text(encoding="utf-8"))["$defs"]["imageVersion"]["properties"]["min_hub"]
        self.assertEqual((prop["minimum"], prop["maximum"]), (1, bc.MAX_HUB_LEVEL))

    def test_scoped_ha_grants_need_min_hub(self):
        def errors(**extra):
            entry = image_entry(permissions=["alerts", self.SCOPED], **extra)
            return [e for e in validate.check_semantics(catalog_with(demo=[entry])) if "scoped ha.call" in e]
        self.assertTrue(errors())
        self.assertIn(f"min_hub >= {bc.SCOPED_HA_MIN_HUB}", errors()[0])
        self.assertTrue(errors(min_hub=0))
        self.assertTrue(errors(min_hub="1"))
        self.assertEqual(errors(min_hub=bc.SCOPED_HA_MIN_HUB), [])
        self.assertEqual(errors(min_hub=2), [])
        self.assertEqual(errors(yanked="bad build"), [])
        # Unscoped ha.call grants need nothing.
        plain = image_entry(permissions=["ha.call:light.turn_on"])
        self.assertEqual(valid(catalog_with(demo=[plain])), [])

    def test_scoped_grant_entry_end_to_end(self):
        # door-watch's shape: a scoped grant is valid schema-wise; without
        # min_hub only the min_hub rule fails, with min_hub 1 nothing does.
        perms = ["alerts", self.SCOPED, "ha.call:light.turn_on@light.porch"]
        bare = catalog_with(demo=[image_entry(permissions=perms)])
        self.assertEqual(validate.check_schema(bare), [])
        errs = validate.check_semantics(bare)
        self.assertEqual(len(errs), 1)
        self.assertIn("need min_hub >= 1", errs[0])
        self.assertEqual(valid(catalog_with(demo=[image_entry(permissions=perms, min_hub=1)])), [])
        # Built from artifacts, the same way build.yml does.
        with tempfile.TemporaryDirectory() as tmp:
            item = self.make(tmp, permissions=perms, min_hub=1)
        catalog = catalog_with(other=[image_entry("other")])
        builder.apply(catalog, [item])
        self.assertEqual(valid(catalog), [])
        # A scoped grant the SDK's table refuses fails the schema.
        wrong = catalog_with(demo=[image_entry(permissions=["ha.call:lock.unlock@lock.front"], min_hub=1)])
        self.assertTrue(validate.check_schema(wrong))
        # So does a grant with a trailing newline (jsonschema's ``$`` would take it).
        for tail in ("\n", "\r\n", " "):
            nl = catalog_with(demo=[image_entry(permissions=[self.SCOPED + tail], min_hub=1)])
            self.assertTrue(validate.check_schema(nl), repr(tail))

    def test_scoped_grants_are_refused_on_wheel_entries(self):
        # Hub API 1 wheel entries can't carry min_hub (the schema has no such field).
        wheel = image_entry(hub_api=1, permissions=["alerts", self.SCOPED])
        for k in ("kind", "image", "base", "build", "custom_base", "built_at", "attestation"):
            del wheel[k]
        wheel.update(requires_sdk=">=0.16,<0.20", requires=[], manifest_declared=True)
        catalog = catalog_with(demo=[wheel])
        self.assertEqual(validate.check_schema(catalog), [])
        self.assertTrue(any("only image versions carry" in e for e in validate.check_semantics(catalog)))
        wheel["yanked"] = "retired"
        self.assertEqual(valid(catalog), [])
        wheel.pop("yanked")
        wheel["permissions"] = ["alerts", "ha.call:light.turn_on"]
        self.assertEqual(valid(catalog), [])
        wheel["min_hub"] = 1
        self.assertTrue(validate.check_schema(catalog))

    def test_min_hub_is_immutable_once_published(self):
        base = catalog_with(demo=[image_entry()])
        added = copy.deepcopy(base)
        added["apps"]["demo"]["versions"][0]["min_hub"] = 1
        self.assertTrue(any("min_hub changed" in e for e in validate.check_immutable(added, base)))
        dropped = copy.deepcopy(base)
        base["apps"]["demo"]["versions"][0]["min_hub"] = 1
        self.assertTrue(any("min_hub changed" in e for e in validate.check_immutable(dropped, base)))


if __name__ == "__main__":
    unittest.main()
