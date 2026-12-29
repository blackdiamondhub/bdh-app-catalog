#!/usr/bin/env python3
"""Validate catalog.json.

Offline checks: the JSON Schema, plus what a schema can't say -- versions are
unique and newest first, wheel URLs point at the app's own repo and the tag
for that version, each repo holds one app id, image entries name
``ghcr.io/<org>/bdh-app-<their id>`` (org: blackdiamondlodge or its new name
blackdiamondhub), and a hub API 2+ version is
an image (a hub API 2+ wheel may only remain as a yanked entry), and a
pre-release version (aN/bN/rcN) declares its ``channel`` while a final
version is never beta. App names are plain text and not made up from the id
(``DEFAULT_NAME_OK`` lists the ids whose id-derived name is right, each in
its reviewed spelling), and names and descriptions never use the retired
role words "owner(s)" or "dashboard(s)" (the hub's test_role_names rule:
the Store shows this text to people). While ``ENFORCE_NAMES`` is off the
id-derived and role-word rules only warn, so a new app's first builder PR
or an unrelated build is never blocked; markup or empty names always fail.

``--base OLD.json`` also enforces immutability: a published version keeps its
wheel_url, sha256 and manifest and is never removed (set ``yanked``
instead). An image entry may be rebuilt: image, base, build, built_at and
attestation change together. A version is added in the channel it implies
(a pre-release is beta) and its channel may only change from beta to stable
(scripts/promote.py).

``--pr`` adds the rule for pull requests (against ``--base``): a PR changes
one app, unless it is the builder's base bump (every change is a rebuild of
an existing version onto one new base). New or widened permissions are
approved by the hub admin at install/update time, not here.

``--head-ref BRANCH --head-message FILE`` (with ``--pr``) adds the builder
rule for PRs from ``builder/*`` branches: the branch is run-owned
(``builder/<group>-r<run>-a<attempt>``) and the PR changes exactly the items
its head commit's ``Builder-Item`` trailers list (see check_builder). A
consistency check against runs overwriting each other, not authentication.

``--holds FILE`` (with ``--base``) enforces ``holds.json`` as read from the
PR's base SHA (on pushes, the commit before), never the head's: a new or
changed version of a held app needs that base's ``admit`` row for its
version and exact image digest (check_holds). So a PR that lifts its own
hold, or admits itself, still fails. ``--base-holds FILE`` is holds.json
from the same commit as ``--base``; a change that edits holds.json and
catalog.json together fails (hold changes are their own PR).

The repo's ``egress-baseline.json`` and ``audit-exceptions.json`` are
checked with the repo's catalog.json (or ``--policy-root DIR``): see
scripts/policy.py.

``--network`` downloads the wheels of new/changed versions (all of them
without ``--base``), checks their sha256, that the wheel's PluginSpec id and
version match the entry, and runs ``gh attestation verify`` for versions
that carry an attestation. For image entries it also verifies the image's
attestation (signer: the builder workflow), its app/version labels, and that
its layers start with its base's layers. With ``--pr`` it also requires a
version that becomes stable (added or promoted), and a stable version that is
rebuilt, to be on the current stable runtime base
(``bdh-app-runtime:hub-api-<N>``, never a pre-release bdh-sdk).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdhcatalog as bc  # noqa: E402
import policy  # noqa: E402
import registry  # noqa: E402

# Fields of a published version that may still change.
MUTABLE = {"changelog", "yanked", "attestation"}

# App names are curated (scripts/set_name.py, build.yml -f name=): a name
# that is only the id reformatted ("Sunpeaks Events", "Rheem Hpwh") is a
# placeholder the builder made up. These ids were checked and their
# id-derived name IS the right one, in exactly the spelling given (an
# exception covers that spelling only). Add an id here only after checking
# the brand's own casing.
DEFAULT_NAME_OK = {
    "announcements": "Announcements",
    "cameras": "Cameras",
    "feedback": "Feedback",
    "fireplace": "Fireplace",
    "flights": "Flights",
    "gemstone": "Gemstone",
    "generac": "Generac",
    "inventory": "Inventory",
    "lift_status": "Lift Status",
    "pagliacci": "Pagliacci",
    "restaurants": "Restaurants",
    "road_conditions": "Road Conditions",
    "roborock": "Roborock",
    "sentinel": "Sentinel",
    "shuttle": "Shuttle",
    "speakers": "Speakers",
    "stays": "Stays",
    "timers": "Timers",
    "vacation_mode": "Vacation Mode",
    "voice": "Voice",
    "weather": "Weather",
}

# Id-derived names are errors unless the id is in DEFAULT_NAME_OK: a new
# app needs its brand name before it reaches the Store.
ENFORCE_NAMES = True

# Ids the hub keeps for itself (vault and settings owner "hub", built-in
# Django apps). Mirrors broker.models.RESERVED_APP_IDS in BlackDiamondHub.
RESERVED_APP_IDS = frozenset({
    "hub", "settings", "hub_settings", "display", "broker", "hub_mcp",
    "admin", "auth", "contenttypes", "sessions", "messages", "staticfiles",
    "channels", "daphne", "social_django",
})


def check_schema(catalog):
    import jsonschema

    schema = json.loads(bc.SCHEMA.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    return [
        f"schema: {'/'.join(str(p) for p in err.absolute_path) or '<root>'}: {err.message}"
        for err in sorted(validator.iter_errors(catalog), key=lambda e: list(e.absolute_path))
    ]


def check_semantics(catalog):
    errors = []
    repos = {}
    for app_id, app in catalog.get("apps", {}).items():
        if app_id.lower().replace("-", "_") in RESERVED_APP_IDS:
            errors.append(f"{app_id}: id is reserved for the hub")
        repo = app.get("repo", "")
        # Versions published before the org rename keep the old org in their
        # URLs, so every URL may name the repo under any org in ORGS.
        alts = tuple(bc.repo_with_org(repo, o) for o in bc.ORGS) if "/" in repo else (repo,)
        name = repo.split("/", 1)[-1]
        # A retired app (every version yanked, e.g. after a rename) leaves its repo to the new id.
        if not bc.retired(app):
            if name in repos:
                errors.append(f"{app_id}: repo {repo} already holds app {repos[name]!r}")
            repos[name] = app_id
        if "icon" in app and bc.icon_problem(app["icon"], repo):
            errors.append(f"{app_id}: {bc.icon_problem(app['icon'], repo)}")

        seen = set()
        keys = []
        for v in app.get("versions", []):
            version = v.get("version", "")
            where = f"{app_id} {version}"
            if version in seen:
                errors.append(f"{where}: duplicate version")
            seen.add(version)
            try:
                keys.append(bc.version_key(version))
            except ValueError as exc:
                errors.append(f"{where}: {exc}")
                continue
            if bc.is_prerelease(version):
                if "channel" not in v:
                    errors.append(f"{where}: a pre-release version must declare its channel")
            elif bc.channel(v) == bc.BETA:
                errors.append(f"{where}: only pre-release versions (aN/bN/rcN) can be beta")
            url = v.get("wheel_url", "")
            prefixes = [f"{bc.release_url_prefix(r)}v{version}/" for r in alts]
            prefix = next((p for p in prefixes if url.startswith(p)), prefixes[-1])
            if not url.startswith(prefix):
                errors.append(f"{where}: wheel_url must start with {prefix}")
            else:
                parts = unquote(url[len(prefix):]).split("-")
                if len(parts) < 2 or parts[1] != version:
                    errors.append(f"{where}: wheel filename is not for version {version}")
            if bc.is_image(v):
                name = v.get("image", "").split("@", 1)[0]
                if name not in bc.image_repos(app_id):
                    errors.append(f"{where}: image must be {bc.image_repo(app_id)}@sha256:<digest>, not {name}")
                if "min_hub" in v and bc.min_hub_problem(v["min_hub"]):
                    errors.append(f"{where}: {bc.min_hub_problem(v['min_hub'])} (leave it out for no requirement)")
                scoped = bc.scoped_ha(v.get("permissions"))
                if scoped and not v.get("yanked") and not (
                        "min_hub" in v and not bc.min_hub_problem(v["min_hub"])
                        and v["min_hub"] >= bc.SCOPED_HA_MIN_HUB):
                    errors.append(f"{where}: scoped ha.call grants ({', '.join(scoped)}) need "
                                  f"min_hub >= {bc.SCOPED_HA_MIN_HUB} (PluginSpec.min_hub), or older hubs "
                                  "would offer the version")
            else:
                att = v.get("attestation")
                if att and not att.get("url", "").startswith(tuple(
                        f"https://github.com/{bc.repo_with_org(repo, o)}/attestations/" for o in bc.ORGS)):
                    errors.append(f"{where}: attestation is not from {repo}")
                if v.get("hub_api", 1) >= 2 and not v.get("yanked"):
                    errors.append(f"{where}: hub API {v['hub_api']} versions must be kind image "
                                  "(built by .github/workflows/build.yml); yank this wheel entry")
                scoped = bc.scoped_ha(v.get("permissions"))
                if scoped and not v.get("yanked"):
                    errors.append(f"{where}: scoped ha.call grants ({', '.join(scoped)}) need min_hub, "
                                  "which only image versions carry; build it as an image")
        if keys != sorted(keys, reverse=True):
            errors.append(f"{app_id}: versions must be ordered newest first")
    return errors


def check_names(catalog):
    """Display names: plain text, and not made up from the id unless the id
    is in DEFAULT_NAME_OK. Offline: needs nothing but catalog.json, so it
    also covers metadata-only PRs (renames). Retired apps are skipped."""
    problems = []
    for app_id, app in catalog.get("apps", {}).items():
        if bc.retired(app):
            continue
        name = app.get("name", "")
        problem = bc.name_problem(name)
        if problem:
            problems.append(f"{app_id}: {problem}")
        elif bc.id_derived(app_id, name) and DEFAULT_NAME_OK.get(app_id) != name:
            problems.append(
                f"{app_id}: name {name!r} is made up from the id; give it its brand name "
                f"(existing app: gh workflow run rename.yml -f app={app_id} -f name=...; new app: "
                f"gh workflow run build.yml -f apps={app_id} -f name=...), or, if {name!r} is right, "
                f"add {app_id!r}: {name!r} to DEFAULT_NAME_OK in scripts/validate.py")
    return problems


# The hub's roles are "guest" and "admin" (bdh_sdk.plugins.ROLES); it once had
# "owner" and "dashboard" modes. Mirrors BlackDiamondHub hub/tests/test_role_names.py.
ROLE_WORDS = re.compile(r"\b(owner(?:s|'s)?|dashboards?)\b", re.IGNORECASE)
ROLE_WORD_HINT = "retired role word"


def check_words(catalog):
    """Names and descriptions people read in the Store: no "owner(s)" or
    "dashboard(s)" (say admin or staff; status or overview). Offline."""
    problems = []
    for app_id, app in catalog.get("apps", {}).items():
        if bc.retired(app):
            continue
        for field in ("name", "description"):
            text = app.get(field)
            m = ROLE_WORDS.search(text) if isinstance(text, str) else None
            if m:
                problems.append(f"{app_id}: {field} uses the {ROLE_WORD_HINT} {m.group(0)!r}: {text!r} "
                                f"(say admin or staff, status or overview; fix the app's summary too, "
                                f"or the next build brings it back)")
    return problems


def check_immutable(catalog, base):
    errors = []
    for app_id, old_app in base.get("apps", {}).items():
        app = catalog.get("apps", {}).get(app_id)
        if app is None:
            errors.append(f"{app_id}: app removed (yank its versions instead)")
            continue
        if not bc.same_repo(app.get("repo"), old_app.get("repo")):
            errors.append(f"{app_id}: repo changed from {old_app.get('repo')}")
        new_versions = {v["version"]: v for v in app.get("versions", [])}
        for old in old_app.get("versions", []):
            new = new_versions.get(old["version"])
            where = f"{app_id} {old['version']}"
            if new is None:
                errors.append(f"{where}: version removed (set yanked instead)")
                continue
            if bc.is_image(old) != bc.is_image(new):
                errors.append(f"{where}: kind changed; published versions are immutable")
                continue
            mutable = MUTABLE | (bc.REBUILD_FIELDS if bc.is_image(old) else set())
            if bc.channel(old) != bc.channel(new) and \
                    (bc.channel(old), bc.channel(new)) != (bc.BETA, bc.STABLE):
                errors.append(f"{where}: channel changed from {bc.channel(old)} to {bc.channel(new)}; "
                              "a version may only be promoted from beta to stable")
            for field in set(old) | set(new):
                if field in mutable or field == "channel":
                    continue
                # Moving a URL to the renamed org is not a change.
                if not bc.org_moved(old.get(field), new.get(field), field):
                    errors.append(f"{where}: {field} changed; published versions are immutable")
            if bc.is_image(old):
                rebuilt = {f for f in bc.REBUILD_FIELDS
                           if not bc.org_moved(old.get(f), new.get(f), f)}
                if rebuilt and "image" not in rebuilt:
                    errors.append(f"{where}: {', '.join(sorted(rebuilt))} changed without a new image")
            elif "attestation" in old and old["attestation"] != new.get("attestation"):
                errors.append(f"{where}: attestation changed or removed")
    for app_id, app in catalog.get("apps", {}).items():
        old_app = base.get("apps", {}).get(app_id, {})
        old_versions = {v["version"] for v in old_app.get("versions", [])}
        for v in app.get("versions", []):
            if v["version"] in old_versions:
                continue
            try:
                want = bc.channel_for(v["version"])
            except ValueError:
                continue
            if bc.channel(v) != want:
                errors.append(f"{app_id} {v['version']}: a new version is added as {want} "
                              "(promote it later with scripts/promote.py)")
    return errors


def is_base_bump(catalog, base):
    """Every change is a rebuild of an existing image version onto one base."""
    bases = set()
    for app_id, app in catalog.get("apps", {}).items():
        old_app = base.get("apps", {}).get(app_id)
        if old_app is None:
            return False
        if {k: v for k, v in app.items() if k != "versions"} != \
                {k: v for k, v in old_app.items() if k != "versions"}:
            return False
        old = {v["version"]: v for v in old_app.get("versions", [])}
        if set(old) != {v["version"] for v in app.get("versions", [])}:
            return False
        for v in app.get("versions", []):
            o = old[v["version"]]
            if o == v:
                continue
            if not bc.is_image(v) or {f for f in set(o) | set(v) if o.get(f) != v.get(f)} - bc.REBUILD_FIELDS:
                return False
            bases.add(v.get("base"))
    return len(bases) == 1


def is_org_rewrite(catalog, base):
    """Every change only moves the old org's names and URLs to the new org
    (the one-off catalog rewrite after the org rename)."""
    apps, old = catalog.get("apps", {}), base.get("apps", {})
    return set(apps) == set(old) and bc.org_moved(old, apps)


def check_pr(catalog, base):
    """Rules for a pull request against ``base`` (see the module docs)."""
    errors = []
    base = base or {"apps": {}}
    changed = sorted(app_id for app_id in set(catalog.get("apps", {})) | set(base.get("apps", {}))
                     if catalog["apps"].get(app_id) != base["apps"].get(app_id))
    if len(changed) > 1 and not is_base_bump(catalog, base) and not is_org_rewrite(catalog, base):
        errors.append(f"this PR changes {len(changed)} apps ({', '.join(changed)}); "
                      "change one app per PR (only the builder's base bump may change several)")
    return errors


BUILDER_BRANCH = re.compile(r"^builder/(?P<group>.+)-r(?P<run>\d+)-a(?P<attempt>\d+)$")
_TRAILER = re.compile(r"^(Builder-[A-Za-z-]+):[ \t]*(.*?)[ \t]*$", re.M)
_ITEM = re.compile(r"^(?P<kind>rebuild|new) (?P<app>[a-z0-9_-]+)@(?P<version>\S+) "
                   r"image=sha256:(?P<image>[0-9a-f]{64})(?: base=sha256:(?P<base>[0-9a-f]{64}))?$")
APP_FIELDS = ("name", "description", "icon", "repo")


def check_builder(catalog, base, head_ref, message):
    """Rules for a PR from a ``builder/*`` branch (build.yml, scripts/publish.py):
    the branch is run-owned (``builder/<group>-r<run>-a<attempt>``), its head
    commit carries ``Builder-Run: <run>-a<attempt>`` once and one
    ``Builder-Item`` per item, and the PR changes exactly those items: a
    rebuild only its REBUILD_FIELDS (to the image and base in its trailer, in
    its channel), a new version only its own entry (and its app's fields).
    So a run can't drop or overwrite entries outside its scope. This checks
    consistency; it doesn't authenticate the run."""
    if not (head_ref or "").startswith("builder/"):
        return []
    m = BUILDER_BRANCH.match(head_ref)
    if not m:
        return [f"{head_ref}: not a run-owned builder branch (builder/<group>-r<run>-a<attempt>); "
                "re-run build.yml instead of reusing an old builder branch"]
    errors = []
    found = _TRAILER.findall(message or "")
    runs = [v for k, v in found if k == "Builder-Run"]
    if runs != [f"{m['run']}-a{m['attempt']}"]:
        errors.append(f"{head_ref}: needs exactly one 'Builder-Run: {m['run']}-a{m['attempt']}' trailer, "
                      f"found {runs or 'none'}")
    handoffs = [v for k, v in found if k == "Builder-Handoff"]
    if handoffs and handoffs != ["manual"]:
        errors.append(f"{head_ref}: Builder-Handoff must appear at most once, as 'manual'")
    for k, _ in found:
        if k not in ("Builder-Run", "Builder-Item", "Builder-Handoff"):
            errors.append(f"{head_ref}: unknown trailer {k}")
    items = {}
    for k, v in found:
        if k != "Builder-Item":
            continue
        it = _ITEM.match(v)
        if not it or (it["kind"] == "rebuild") != bool(it["base"]):
            errors.append(f"{head_ref}: malformed trailer 'Builder-Item: {v}'")
            continue
        key = (it["app"], it["version"])
        if key in items:
            errors.append(f"{head_ref}: {key[0]} {key[1]} is listed twice")
        items[key] = it
    if not items:
        errors.append(f"{head_ref}: no Builder-Item trailer")
    if errors:
        return errors

    base = base or {"apps": {}}
    old_apps, new_apps = base.get("apps", {}), catalog.get("apps", {})
    old = {(a, v["version"]): v for a, app in old_apps.items() for v in app.get("versions", [])}
    new = {(a, v["version"]): v for a, app in new_apps.items() for v in app.get("versions", [])}
    changed = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
    for key in sorted(changed - set(items)):
        errors.append(f"{key[0]} {key[1]}: changed, but not one of this run's items "
                      f"({', '.join(f'{a}@{v}' for a, v in sorted(items))})")
    for key in sorted(set(items) - changed):
        errors.append(f"{key[0]} {key[1]}: listed in Builder-Item but not changed")
    for key, it in sorted(items.items()):
        if key not in changed:
            continue
        where = f"{key[0]} {key[1]}"
        o, n = old.get(key), new.get(key)
        if n is None:
            errors.append(f"{where}: removed by a builder PR")
            continue
        if bc.digest(n.get("image", "")) != f"sha256:{it['image']}":
            errors.append(f"{where}: image is {n.get('image')}, the trailer says sha256:{it['image']}")
        if it["kind"] == "rebuild":
            if o is None:
                errors.append(f"{where}: a rebuild of a version that isn't in the catalog")
                continue
            extra = sorted(f for f in set(o) | set(n) if o.get(f) != n.get(f) and f not in bc.REBUILD_FIELDS)
            if extra:
                errors.append(f"{where}: a rebuild may change only {', '.join(sorted(bc.REBUILD_FIELDS))}, "
                              f"not {', '.join(extra)}")
            if bc.digest(n.get("base", "")) != f"sha256:{it['base']}":
                errors.append(f"{where}: base is {n.get('base')}, the trailer says sha256:{it['base']}")
        elif o is not None:
            errors.append(f"{where}: listed as new but already in the base catalog")
    new_item_apps = {a for (a, _), it in items.items() if it["kind"] == "new"}
    for app_id in sorted(set(old_apps) | set(new_apps)):
        o, n = old_apps.get(app_id, {}), new_apps.get(app_id, {})
        if any(o.get(f) != n.get(f) for f in APP_FIELDS) and app_id not in new_item_apps:
            errors.append(f"{app_id}: app fields changed, but this run adds no version of it")
    return errors


def check_stable_bases(catalog, base, stable_base):
    """Rules for a pull request: a version that becomes stable (added,
    promoted) or a stable version that is rebuilt must sit on the current
    stable runtime base (bdh-app-runtime:hub-api-<N>, which only carries a
    final bdh-sdk). The beta base may carry a pre-release SDK; a version built
    on it reaches stable hubs only once rebuilt on the stable base."""
    if base is None:
        return []
    errors = []
    old = {(app_id, v["version"]): v for app_id, app in base.get("apps", {}).items()
           for v in app.get("versions", [])}
    for app_id, _app, v in changed_versions(catalog, base):
        if not bc.is_image(v) or v.get("yanked") or bc.channel(v) != bc.STABLE:
            continue
        o = old.get((app_id, v["version"]))
        if o is not None and bc.is_image(o) and bc.channel(o) == bc.STABLE \
                and bc.digest(o["base"]) == bc.digest(v["base"]):
            continue
        if bc.digest(v["base"]) != bc.digest(stable_base):
            errors.append(f"{app_id} {v['version']}: a stable version must be built on the stable runtime base "
                          f"(bdh-app-runtime:hub-api-N, now {stable_base}), not {v['base']}: the beta base may carry "
                          "a pre-release bdh-sdk. A beta built on it can be promoted once the SDK release is final "
                          "and the builder has rebuilt it on the new base")
    return errors


def check_image(app_id, v, reg):
    """The registry side of an image entry: labels and the base layer prefix."""
    try:
        config = reg.config(v["image"])
        base = reg.config(v["base"])
        registry.check_built_on(config, base)
    except registry.RegistryError as exc:
        return [f"{app_id} {v['version']}: {exc}"]
    errors = []
    lab = registry.labels(config)
    for key, want in (("org.blackdiamondlodge.bdh.app", app_id),
                      ("org.blackdiamondlodge.bdh.version", v["version"])):
        if lab.get(key) != want:
            errors.append(f"{app_id} {v['version']}: image label {key} is {lab.get(key)!r}, not {want!r}")
    return errors


def changed_versions(catalog, base):
    old = {
        (app_id, v["version"]): v
        for app_id, app in (base or {}).get("apps", {}).items()
        for v in app.get("versions", [])
    }
    for app_id, app in catalog.get("apps", {}).items():
        for v in app.get("versions", []):
            if base is None or old.get((app_id, v["version"])) != v:
                yield app_id, app, v


def gh_verify(subject, repo, signer):
    cmd = ["gh", "attestation", "verify", subject, "--repo", repo, "--signer-workflow", signer]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        return (result.stderr or result.stdout).strip()[-500:]
    return None


def attested_repo(repo, signer):
    """``repo`` under the org named by ``signer``.

    The signing certificate records the org at signing time, so an entry
    signed before the org rename verifies against the old org's repo name.
    """
    return bc.repo_with_org(repo, signer.split("/", 1)[0])


def check_network(catalog, base, reg=None):
    errors = []
    reg = reg or registry.Registry()
    with tempfile.TemporaryDirectory() as tmp:
        for app_id, app, v in changed_versions(catalog, base):
            where = f"{app_id} {v['version']}"
            if bc.is_image(v) and not v.get("yanked"):
                errors += check_image(app_id, v, reg)
                signer = v.get("attestation", {}).get("signer_workflow", bc.BUILDER_WORKFLOW)
                problem = gh_verify(f"oci://{v['image']}", attested_repo(bc.CATALOG_REPO, signer), signer)
                if problem:
                    errors.append(f"{where}: image attestation did not verify: {problem}")
                else:
                    print(f"{where}: image attestation verified")
            path = Path(tmp) / Path(unquote(urlparse(v["wheel_url"]).path)).name
            try:
                with urllib.request.urlopen(v["wheel_url"], timeout=60) as resp, open(path, "wb") as f:
                    while chunk := resp.read(1 << 20):
                        f.write(chunk)
            except OSError as exc:
                errors.append(f"{where}: download failed: {exc}")
                continue
            digest = bc.sha256_file(path)
            if digest != v["sha256"]:
                errors.append(f"{where}: wheel sha256 is {digest}, catalog says {v['sha256']}")
                continue
            try:
                info = bc.read_wheel(path)
            except bc.WheelError as exc:
                errors.append(f"{where}: {exc}")
                continue
            if info["id"] != app_id or info["version"] != v["version"]:
                errors.append(f"{where}: wheel is {info['id']} {info['version']}")
            att = v.get("attestation")
            if att and not bc.is_image(v):
                signer = att["signer_workflow"]
                problem = gh_verify(str(path), attested_repo(app["repo"], signer), signer)
                if problem:
                    errors.append(f"{where}: attestation did not verify: {problem}")
                else:
                    print(f"{where}: attestation verified")
            print(f"{where}: sha256 ok")
    return errors


def widens(prior, v):
    """True when ``v`` makes the same entry installable where ``prior`` wasn't:
    another channel (promote.py flips only the channel) or yanked -> not yanked."""
    return bc.channel(v) != bc.channel(prior) or (bool(prior.get("yanked")) and not v.get("yanked"))


def check_holds(catalog, base, holds):
    """Held apps (``holds``: the PR base's holds.json, never the head's): a
    new or changed version is accepted only if ``admit`` maps that version
    to its exact image digest. A version already in ``base`` with the same
    image may still be yanked or change metadata (a changelog) without one,
    but anything that makes it installable where it wasn't (a promotion to
    another channel, an unyank) needs the same admission as a new entry."""
    errors = []
    old = {(app_id, v["version"]): v for app_id, app in base.get("apps", {}).items() for v in app.get("versions", [])}
    for app_id, _, v in changed_versions(catalog, base):
        if app_id not in holds:
            continue
        where = f"{app_id} {v['version']}"
        prior = old.get((app_id, v["version"]))
        if prior is not None and prior.get("image") == v.get("image") and not widens(prior, v):
            continue
        want = holds[app_id]["admit"].get(v["version"])
        got = bc.digest(v["image"]) if bc.is_image(v) else None
        if want is None:
            errors.append(f"{where}: {app_id} is held (holds.json on the base) and {v['version']} has no admit row")
        elif got != want:
            errors.append(f"{where}: {app_id} is held; admit allows {want}, this entry's image is {got}")
    return errors


def check_holds_unchanged(catalog, base, head_holds, base_holds):
    """A change to holds.json is its own PR: never with a catalog.json change."""
    if head_holds != base_holds and catalog != base:
        return ["holds.json and catalog.json change in the same PR; change holds.json in its own PR"]
    return []


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("catalog", nargs="?", default=str(bc.CATALOG))
    p.add_argument("--base", help="the catalog.json this change is based on")
    p.add_argument("--holds", help="holds.json to enforce, from the PR's base SHA (pushes: the commit before); "
                                   "never the head's. A missing file holds nothing.")
    p.add_argument("--base-holds", help="holds.json from the same commit as --base, to detect a PR that "
                                        "changes holds.json (default: --holds)")
    p.add_argument("--network", action="store_true", help="download and verify changed wheels and images")
    p.add_argument("--pr", action="store_true", help="apply the pull request rules against --base")
    p.add_argument("--head-ref", default="", help="the PR's head branch (builder/* PRs: run-owned, see check_builder)")
    p.add_argument("--head-message", help="file with the PR head commit's message (its Builder-* trailers)")
    p.add_argument("--policy-root", help="directory holding egress-baseline.json and audit-exceptions.json "
                                         "(default: the repo's, when validating the repo's catalog.json)")
    args = p.parse_args(argv)

    catalog = bc.load_catalog(args.catalog)
    base = None
    if args.base and Path(args.base).exists() and Path(args.base).stat().st_size:
        base = bc.load_catalog(args.base)

    errors = check_schema(catalog)
    if not errors:
        errors += check_semantics(catalog)
    warnings = []
    if not errors:
        names = check_names(catalog) + check_words(catalog)
        # Empty or markup names are always errors; id-derived names and role words wait for the gate.
        hard = [n for n in names if "made up from the id" not in n and ROLE_WORD_HINT not in n]
        errors += hard + ([n for n in names if n not in hard] if ENFORCE_NAMES else [])
        warnings = [] if ENFORCE_NAMES else [n for n in names if n not in hard]
    if not errors:
        text = Path(args.catalog).read_text(encoding="utf-8")
        if text != bc.render_catalog(json.loads(text)):
            errors.append("not in canonical form; run scripts/add_version.py or "
                          "python -c \"import sys; sys.path.insert(0, 'scripts'); import bdhcatalog as b; "
                          "b.dump_catalog(b.load_catalog())\"")
    policy_root = args.policy_root or (bc.ROOT if Path(args.catalog).resolve() == bc.CATALOG.resolve() else None)
    if not errors and policy_root:
        errs, warns = policy.check_all(catalog, policy_root)
        errors += errs
        warnings += warns
    if not errors and base is not None:
        errors += check_immutable(catalog, base)
    if not errors and base is not None and args.holds:
        holds, errs = policy.load_holds(args.holds)
        errors += [f"base {e}" for e in errs]
        if not errs:
            errors += check_holds(catalog, base, holds)
            base_holds, errs = policy.load_holds(args.base_holds) if args.base_holds else (holds, [])
            errors += [f"base {e}" for e in errs]
            head_root = Path(args.policy_root) if args.policy_root else Path(args.catalog).resolve().parent
            head_holds, herrs = policy.load_holds(head_root / policy.HOLDS.name)
            errors += [e for e in herrs if e not in errors]
            if not errs and not herrs:
                errors += check_holds_unchanged(catalog, base, head_holds, base_holds)
    if not errors and args.pr:
        errors += check_pr(catalog, base)
    if not errors and args.pr and args.head_ref:
        message = Path(args.head_message).read_text(encoding="utf-8") if args.head_message else ""
        errors += check_builder(catalog, base, args.head_ref, message)
    if not errors and args.network:
        errors += check_network(catalog, base)
    if not errors and args.pr and args.network:
        import builder
        errors += check_stable_bases(catalog, base, builder.current_bases()[bc.STABLE])

    for warn in warnings:
        print(f"::warning file=catalog.json::{warn}" if "GITHUB_ACTIONS" in os.environ else f"warning: {warn}")
    for err in errors:
        print(f"::error file=catalog.json::{err}" if "GITHUB_ACTIONS" in os.environ else err)
    if errors:
        print(f"{len(errors)} problem(s) found", file=sys.stderr)
        return 1
    apps = catalog["apps"]
    print(f"catalog ok: {len(apps)} apps, {sum(len(a['versions']) for a in apps.values())} versions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
