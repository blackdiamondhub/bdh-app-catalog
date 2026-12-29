#!/usr/bin/env python3
"""The catalog side of the platform image builder (.github/workflows/build.yml).

    builder.py plan [--apps a,b] [--rebuild-all] [--holds holds.json [--hold]]
        Decide what to build. Prints {"bases": {"stable": ..., "beta": ...},
        "hold": bool, "include": [...]} for a job matrix: per app repo, the newest release
        that publishes bdh-app.json and isn't in the catalog yet ("new";
        GitHub pre-releases count, so betas are built too), plus the newest
        image version of each channel (stable, and beta if newer) whose base
        is not its channel's current base ("rebuild"). Stable versions use
        bdh-app-runtime:hub-api-<N>, which only ever carries a final
        bdh-sdk; beta versions use hub-api-<N>-beta. Each item names its
        "base". --rebuild-all rebuilds each channel's newest image version.
        A held app (holds.json) is left out of every plan, new versions and
        rebuilds alike, unless its admit row names the version; --hold with
        exactly one held app in --apps plans it anyway, and build.yml
        publishes that run as a manual handoff (see plan()).

    builder.py entry --artifacts DIR --repo R --tag T --image REF@DIGEST \\
            --base REF@DIGEST --build ID --attestation-url URL -o entry.json
        The catalog entry for one built image (after build_app.sh merged the
        manifest into DIR/bdh-app.json).

    builder.py apply ENTRY.json...
        Put built entries into catalog.json. A rebuild replaces the image
        fields of its version (keeping its channel); a new version is added
        in the channel its version implies (a PEP 440 pre-release is beta),
        and the app is created if it is new. Prints the PR group (publish.py
        makes the run-owned branch from it), title and name note as GitHub
        outputs. build.yml publishes with scripts/publish.py, which applies
        the same way.

    A rebuild item in the plan carries "from": the values it will overwrite
    (REBUILD_FIELDS and the channel). item_state() compares main against the
    plan and the built result (exact, ready or conflict) before a group is
    published, whenever it is regenerated, and after it merges.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdhcatalog as bc  # noqa: E402
import policy  # noqa: E402
import registry  # noqa: E402

HUB_API = 2
APP_CONFIG = "bdh-app.json"
ENTRY_KEYS = ("version", "kind", "channel", "hub_api", "min_hub", "image", "base", "build", "wheel_url",
              "sha256", "permissions", "network", "lifecycle", "memory_mb", "companions", "provides",
              "custom_base", "changelog", "released_at", "built_at", "attestation", "lock_sha256", "yanked")


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gh(*args):
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def app_repos():
    out = gh("repo", "list", bc.ORG, "--limit", "200", "--no-archived", "--json", "name")
    return sorted(f"{bc.ORG}/{r['name']}" for r in json.loads(out) if bc.is_app_repo(r["name"]))


def newest_per_channel(tags):
    """The newest (PEP 440) stable and pre-release tag among ``tags``."""
    newest = {}
    for tag in tags:
        version = tag.removeprefix("v")
        try:
            key = bc.version_key(version)
        except ValueError:
            continue
        channel = bc.channel_for(version)
        if channel not in newest or key > newest[channel][0]:
            newest[channel] = (key, tag)
    return [newest[c][1] for c in bc.CHANNELS if c in newest]


def latest_releases(repo):
    """The newest stable release and the newest pre-release of ``repo`` that
    publish bdh-app.json. ``gh release view`` alone would only find the
    "latest" release, which GitHub never sets to a pre-release."""
    try:
        rels = json.loads(gh("release", "list", "-R", repo, "--limit", "100",
                             "--json", "tagName,isDraft"))
    except subprocess.CalledProcessError:
        return []
    tags = []
    for tag in newest_per_channel(r["tagName"] for r in rels if not r.get("isDraft")):
        try:
            rel = json.loads(gh("release", "view", tag, "-R", repo, "--json", "assets"))
        except subprocess.CalledProcessError:
            continue
        if APP_CONFIG in {a["name"] for a in rel["assets"]}:
            tags.append(tag)
    return tags


def _norm(name):
    return name.strip().lower().replace("-", "_")


def _is_new(app, version):
    """Whether a release not in the catalog yet should be added: a stable
    release must be newer than the app's stable versions, a pre-release newer
    than all of them (old releases that were never cataloged stay out)."""
    if app is None:
        return True
    if any(v["version"] == version for v in app["versions"]):
        return False
    key = bc.version_key(version)
    beta = bc.is_prerelease(version)
    return all(key > bc.version_key(v["version"]) for v in app["versions"]
               if beta or bc.channel(v) == bc.STABLE)


def _short(repo):
    return repo.split("/", 1)[1]


def plan(catalog, bases, releases, apps=None, rebuild_all=False, holds=None, hold=False):
    """``releases`` maps repo -> the tags that publish bdh-app.json (the
    newest stable release and the newest pre-release; a single tag is
    accepted too). At most one new version per app is planned per run,
    stable first; the next run picks up the other.

    ``bases`` maps channel -> runtime base (see current_bases(); a single
    ref is used for both). A version is built on, and compared against, the
    base of its channel, so a stable version never lands on the beta base
    (which may carry a pre-release bdh-sdk). Each planned item carries its
    ``base``.

    ``holds`` is main's holds.json. Every version of a held app, new or
    rebuilt, is dropped unless its ``admit`` names that version, in every
    run. The one exception is ``hold``: ``apps`` must name exactly one held
    app, and that app is planned as if it weren't held (build.yml then
    publishes the run as a manual handoff, never an auto-merge PR)."""
    if isinstance(bases, str):
        bases = {bc.STABLE: bases, bc.BETA: bases}
    holds = holds or {}
    include = []
    # Keyed by repo name without the org: entries made before the org rename
    # name the old org, the release list names the new one.
    # A retired app (renamed) no longer owns its repo; new releases go to the live id.
    by_repo = {_short(app["repo"]): (app_id, app) for app_id, app in catalog["apps"].items()
               if not bc.retired(app)}
    retired_repo = {_short(app["repo"]): app for app in catalog["apps"].values() if bc.retired(app)}
    wanted = {_norm(a) for a in apps or ()}

    def names(repo, app_id):
        short = _short(repo)
        return {_norm(app_id), _norm(short), _norm(bc.repo_app_name(short))}

    known = set()
    for repo in set(releases) | {app["repo"] for app in catalog["apps"].values()}:
        known |= names(repo, by_repo.get(_short(repo), (bc.repo_app_name(repo),))[0])
    unknown = sorted(wanted - known)
    if unknown:
        raise ValueError(f"unknown app(s): {', '.join(unknown)}")

    def selected(repo, app_id=None):
        return not wanted or bool(wanted & names(repo, app_id or ""))

    released = {repo: by_repo.get(_short(repo), (bc.repo_app_name(repo),))[0] for repo in releases}
    if hold:
        if len(wanted) != 1:
            raise ValueError("hold needs exactly one app in apps")
        hold_apps = {app_id for repo, app_id in released.items() if app_id in holds and selected(repo, app_id)}
        hold_apps |= {app_id for app_id, app in catalog["apps"].items()
                      if app_id in holds and selected(app["repo"], app_id)}
        if not hold_apps:
            raise ValueError(f"hold: {', '.join(sorted(wanted))} is not held in holds.json")
    else:
        hold_apps = frozenset()

    def allowed(app_id, version):
        """Not held, admitted by version, or the hold dispatch's own app."""
        return app_id not in holds or app_id in hold_apps or version in holds[app_id]["admit"]

    for repo, tags in sorted(releases.items()):
        app_id, app = by_repo.get(_short(repo), (None, None))
        app_id = app_id or bc.repo_app_name(repo)
        if not selected(repo, app_id):
            continue
        tags = [tags] if isinstance(tags, str) else tags
        tags = [t for t in tags if allowed(app_id, t.removeprefix("v"))]
        # Releases the retired app already published stay its own.
        old = retired_repo.get(_short(repo), {"versions": []})
        new = [t for t in tags if _is_new(app, t.removeprefix("v"))
               and not any(v["version"] == t.removeprefix("v") for v in old["versions"])]
        if new:
            tag = min(new, key=lambda t: bc.is_prerelease(t.removeprefix("v")))
            include.append({"repo": repo, "tag": tag, "app": app_id, "reason": "new",
                            "base": bases[bc.channel_for(tag.removeprefix("v"))]})
    planned = {_short(i["repo"]) for i in include}
    for app_id, app in sorted(catalog["apps"].items()):
        if _short(app["repo"]) in planned or not selected(app["repo"], app_id):
            continue
        images = [v for v in app["versions"] if bc.is_image(v) and not v.get("yanked")]
        if not images:
            continue
        # Stable hubs run the newest stable version, beta hubs the newest of all.
        targets = []
        stable = [v for v in images if bc.channel(v) == bc.STABLE]
        for group in (stable, images):
            if group:
                newest = max(group, key=lambda v: bc.version_key(v["version"]))
                if newest not in targets:
                    targets.append(newest)
        for newest in targets:
            if not allowed(app_id, newest["version"]):
                continue
            # The entry's channel, not its version: a promoted pre-release is stable.
            base = bases[bc.channel(newest)]
            # By digest: a base under the old org is the same image.
            if rebuild_all or bc.digest(newest["base"]) != bc.digest(base):
                include.append({"repo": bc.repo_with_org(app["repo"], bc.ORG), "tag": f"v{newest['version']}", "app": app_id,
                                "reason": "rebuild", "base": base, "from": originals(newest)})
    return include


def originals(entry):
    """What a rebuild will overwrite, as planned: the REBUILD_FIELDS and the
    channel. The rebuild may only land while they are all unchanged."""
    return {**{f: entry.get(f) for f in sorted(bc.REBUILD_FIELDS)}, "channel": bc.channel(entry)}


EXACT, READY, CONFLICT = "exact", "ready", "conflict"


def item_state(catalog, built, planned=None):
    """Where one built item stands against ``catalog`` (main), as
    ``(state, reason)``:

    exact     main already holds the intended result (skip it);
    ready     main is as planned, so the item can be applied;
    conflict  anything else, e.g. a concurrent promotion or rebuild of the
              same version, or a curated name that differs: fail loudly.

    A rebuild needs ``planned["from"]`` (see originals()); without it only
    exact or conflict is possible. The same comparison runs before a skip,
    before every (re)generated push and after the merge."""
    app_id, entry = built["app_id"], built["entry"]
    want_name = built["app"]["name"] if built.get("name_given") else None
    app = catalog.get("apps", {}).get(app_id)
    where = f"{app_id} {entry['version']}"
    if app is not None and not bc.same_repo(app["repo"], built["app"]["repo"]):
        return CONFLICT, f"{where}: app id belongs to {app['repo']}"
    current = next((v for v in (app or {}).get("versions", []) if v["version"] == entry["version"]), None)
    if want_name and app is not None and app.get("name") != want_name:
        return CONFLICT, f"{where}: the app is named {app.get('name')!r}, not the requested {want_name!r}"
    frm = (planned or {}).get("from")
    if frm is not None:
        if current is None:
            return CONFLICT, f"{where}: the version to rebuild is gone"
        if not bc.is_image(current):
            return CONFLICT, f"{where}: not an image entry"
        if bc.channel(current) != frm["channel"]:
            return CONFLICT, f"{where}: channel changed from {frm['channel']} to {bc.channel(current)} since the plan"
        if all(current.get(f) == entry.get(f) for f in bc.REBUILD_FIELDS):
            return EXACT, f"{where}: already rebuilt"
        changed = sorted(f for f in bc.REBUILD_FIELDS if current.get(f) != frm.get(f))
        if changed:
            return CONFLICT, f"{where}: {', '.join(changed)} changed since the plan"
        return READY, f"{where}: rebuild"
    want = {k: entry[k] for k in ENTRY_KEYS if k in entry}
    if current is not None:
        if current == want:
            return EXACT, f"{where}: already added"
        return CONFLICT, f"{where}: a different {entry['version']} is already in the catalog"
    if not _is_new(app, entry["version"]):
        return CONFLICT, f"{where}: no longer newer than the app's versions"
    return READY, f"{where}: new"


def current_bases(reg=None):
    """The runtime base per channel, by digest: stable versions build on
    bdh-app-runtime:hub-api-<N> (always a final bdh-sdk), beta versions on
    hub-api-<N>-beta (falls back to hub-api-<N> while that tag doesn't exist)."""
    reg = reg or registry.Registry()

    def resolve(tag):
        return f"{bc.BASE_REPO}@{reg.digest(f'{bc.BASE_REPO}:{tag}')}"

    stable = resolve(f"hub-api-{HUB_API}")
    try:
        beta = resolve(f"hub-api-{HUB_API}-beta")
    except registry.RegistryError as exc:
        if "HTTP 404" not in str(exc):
            raise
        beta = stable
    return {bc.STABLE: stable, bc.BETA: beta}


def app_info(wheel):
    """Display name, description and icon from the wheel (best effort).
    ``read`` says whether the wheel was read: an unreadable wheel says
    nothing about the icon, a readable one without an icon says "none"."""
    try:
        info = bc.read_wheel(wheel)
    except (bc.WheelError, zipfile.BadZipFile) as exc:
        print(f"warning: {exc}", file=sys.stderr)
        return {"read": False}
    return {**info, "read": True}


def make_entry(args):
    d = Path(args.artifacts)
    config = json.loads((d / APP_CONFIG).read_text(encoding="utf-8"))
    manifest = config.get("manifest")
    if not manifest:
        raise SystemExit(f"{APP_CONFIG} has no manifest; run build_app.sh first")
    if args.tag != f"v{config['version']}":
        raise SystemExit(f"tag {args.tag} does not match version {config['version']}")
    wheel = d / config["wheel"]
    if not re.fullmatch(re.escape(bc.image_repo(config["id"])) + r"@sha256:[0-9a-f]{64}", args.image):
        raise SystemExit(f"image {args.image} is not {bc.image_repo(config['id'])}@sha256:...")
    info = app_info(wheel)
    entry = {
        "version": config["version"],
        "kind": "image",
        "channel": bc.channel_for(config["version"]),
        "hub_api": manifest.get("api_version", HUB_API),
        "image": args.image,
        "base": args.base,
        "build": args.build,
        "wheel_url": f"{bc.release_url_prefix(args.repo)}{args.tag}/{wheel.name}",
        "sha256": bc.sha256_file(wheel),
        "permissions": sorted(set(manifest.get("permissions", []))),
        "network": manifest.get("network", bc.DEFAULTS["network"]),
        "lifecycle": manifest.get("lifecycle", bc.DEFAULTS["lifecycle"]),
        "memory_mb": manifest.get("memory_mb", bc.DEFAULT_MEMORY_MB),
        "companions": manifest.get("companions", []),
        "provides": sorted(set(manifest.get("provides", []))),
        "custom_base": bool(config.get("custom_base")),
        "changelog": args.changelog,
        "released_at": args.released_at,
        "built_at": now(),
        "attestation": {"url": args.attestation_url, "signer_workflow": bc.BUILDER_WORKFLOW},
    }
    # The hub level the version needs (PluginSpec.min_hub). The SDK writes it
    # only when set, and the entry carries it only then: absent means no
    # requirement, and the hub reads a stated 0 or null as "needs a newer hub".
    level = manifest.get("min_hub")
    if level is not None and level != 0:
        if bc.min_hub_problem(level):
            raise SystemExit(f"{config['id']} {config['version']}: manifest {bc.min_hub_problem(level)}")
        entry["min_hub"] = level
    # The lock the image keeps (/opt/bdh/bdh-lock.txt, copied out of the built
    # image by build.yml): promotion audits that copy against this hash.
    lock = getattr(args, "image_lock", None)
    if lock:
        if Path(lock).read_bytes() != (d / "bdh-lock.txt").read_bytes():
            raise SystemExit("the image's /opt/bdh/bdh-lock.txt is not the release's bdh-lock.txt")
        entry["lock_sha256"] = bc.sha256_file(Path(lock))
    # The name only seeds a NEW app (see apply): a curated name given to the
    # build (build.yml -f name=), else the first tile's title, else the id.
    name = (getattr(args, "name", "") or "").strip()
    if name and bc.name_problem(name):
        raise SystemExit(f"--name {name!r}: {bc.name_problem(name)}")
    app = {
        "name": name or info.get("title") or bc.default_name(config["id"]),
        "description": _description(info.get("summary") or ""),
        "repo": args.repo,
    }
    icon = bc.icon_url(args.repo, args.tag, info.get("icon_path"))
    if info.get("icon_path") and not icon:
        print(f"warning: {config['id']}: icon {info['icon_path']!r} is not one the hub draws; no icon",
              file=sys.stderr)
    if icon:
        app["icon"] = icon
    return {"app_id": config["id"], "app": app, "entry": entry,
            "tile_title": info.get("title"), "name_given": bool(name),
            "icon_known": bool(info.get("read"))}


def _description(summary):
    prefix = "Black Diamond Hub app:"
    summary = summary.strip()
    if summary.startswith(prefix):
        summary = summary[len(prefix):].strip()
        summary = summary[:1].upper() + summary[1:]
    return summary


def apply(catalog, built):
    """Merge built entries into ``catalog``; returns (rebuilds, news).

    A new app takes the built entry's name. After that the catalog owns the
    name: builds, rebuilds and promotions never change it, whatever the
    app's tiles say (rename with scripts/set_name.py or rename.yml).
    Description and icon follow the newest version: when the newest wheel
    was read and has no icon, the old icon goes (it would show an icon the
    app dropped); when the wheel couldn't be read, both are left alone."""
    rebuilds, news = [], []
    for item in built:
        app_id, entry = item["app_id"], item["entry"]
        app = catalog["apps"].get(app_id)
        if app is None:
            app = catalog["apps"][app_id] = {**item["app"], "versions": []}
        elif not bc.same_repo(app["repo"], item["app"]["repo"]):
            raise SystemExit(f"app id {app_id!r} belongs to {app['repo']}, not {item['app']['repo']}")
        existing = next((v for v in app["versions"] if v["version"] == entry["version"]), None)
        if existing is not None:
            if not bc.is_image(existing):
                raise SystemExit(f"{app_id} {entry['version']} is a wheel entry; bump the version")
            for field in bc.REBUILD_FIELDS:
                # lock_sha256 is absent when the image keeps no lock (built
                # with an older SDK template): drop the old image's value.
                if field in entry:
                    existing[field] = entry[field]
                else:
                    existing.pop(field, None)
            rebuilds.append(app_id)
        else:
            app["versions"].append(entry)
            news.append(app_id)
            newest = max(app["versions"], key=lambda v: bc.version_key(v["version"]))
            if newest is entry:
                if item["app"].get("description"):
                    app["description"] = item["app"]["description"]
                if item["app"].get("icon"):
                    app["icon"] = item["app"]["icon"]
                elif item.get("icon_known"):
                    app.pop("icon", None)
        app["versions"].sort(key=lambda v: bc.version_key(v["version"]), reverse=True)
        app["versions"] = [{k: v[k] for k in ENTRY_KEYS if k in v} if bc.is_image(v) else v
                           for v in app["versions"]]
        catalog["apps"][app_id] = {k: app[k] for k in ("name", "description", "icon", "repo", "versions")
                                   if k in app}
    return rebuilds, news


def outputs(base_catalog, catalog, built, rebuilds, news):
    """The PR group (``<id>-<version>`` or ``base-<digest12>``; publish.py
    makes the run-owned branch ``builder/<group>-r<run>-a<attempt>`` from
    it), the title and the name note."""
    entries = {i["app_id"]: i["entry"] for i in built}
    if news:
        app_id = news[0]
        group = f"{app_id}-{entries[app_id]['version']}"
        title = f"{app_id} {entries[app_id]['version']}"
    else:
        digest = next(iter(entries.values()))["base"].rsplit(":", 1)[1][:12]
        group = f"base-{digest}"
        title = f"Rebuild {', '.join(sorted(set(rebuilds)))} on base {digest}"
    return {"group": group, "title": title, "note": name_note(base_catalog, catalog, built)}


def name_note(base_catalog, catalog, built):
    """One line for the PR body when a build's tile title differs from the
    app's catalog name (the build keeps the catalog name), or a new app's name
    is made up from its id. Empty when there is nothing to say."""
    notes = []
    for item in built:
        app_id = item["app_id"]
        name = catalog["apps"].get(app_id, {}).get("name", "")
        tile = item.get("tile_title")
        if app_id not in base_catalog.get("apps", {}):
            if bc.id_derived(app_id, name):
                notes.append(f"New app {app_id} is named {name!r}, made up from its id: give it its "
                             f"brand name (gh workflow run build.yml -f apps={app_id} -f name=...).")
        elif tile and tile != name:
            notes.append(f"{app_id}: the tile says {tile!r}; the catalog keeps the name {name!r} "
                         f"(rename: gh workflow run rename.yml -f app={app_id} -f name=...).")
    return " ".join(dict.fromkeys(notes))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan")
    pl.add_argument("--apps", default="", help="comma-separated app ids or repo names (- and _ are interchangeable)")
    pl.add_argument("--rebuild-all", action="store_true")
    pl.add_argument("--catalog", default=str(bc.CATALOG), help="the catalog to plan against (build.yml: fresh main)")
    pl.add_argument("--main-sha", default="", help="the main commit --catalog came from (recorded in the plan)")
    pl.add_argument("--holds", default=str(bc.ROOT / "holds.json"),
                    help="main's holds.json (build.yml: from the same main commit; missing holds nothing)")
    pl.add_argument("--hold", action="store_true",
                    help="build the one held app named in --apps, for a manual handoff (never auto-merged)")
    en = sub.add_parser("entry")
    en.add_argument("--artifacts", required=True)
    en.add_argument("--repo", required=True)
    en.add_argument("--tag", required=True)
    en.add_argument("--image", required=True)
    en.add_argument("--base", required=True)
    en.add_argument("--build", required=True)
    en.add_argument("--attestation-url", required=True)
    en.add_argument("--changelog", default="")
    en.add_argument("--released-at", default=now())
    en.add_argument("--name", default="", help="display name for a NEW app (ignored for existing apps)")
    en.add_argument("--image-lock", help="the bdh-lock.txt copied out of the built image (records lock_sha256)")
    en.add_argument("-o", "--output", required=True)
    ap = sub.add_parser("apply")
    ap.add_argument("entries", nargs="+")
    ap.add_argument("--catalog", default=str(bc.CATALOG))
    ap.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    args = p.parse_args(argv)

    if args.cmd == "plan":
        catalog = bc.load_catalog(args.catalog)
        holds, errors = policy.load_holds(args.holds)
        if errors:
            # Fail closed: a hold that can't be read must not turn into no hold.
            raise SystemExit(f"holds: {'; '.join(errors)}")
        bases = current_bases()
        releases = {}
        for repo in app_repos():
            tags = latest_releases(repo)
            if tags:
                releases[repo] = tags
        apps = [a.strip() for a in args.apps.split(",") if a.strip()]
        include = plan(catalog, bases, releases, apps, args.rebuild_all, holds, args.hold)
        print(json.dumps({"bases": bases, "main_sha": args.main_sha, "hold": args.hold, "include": include}))
    elif args.cmd == "entry":
        Path(args.output).write_text(json.dumps(make_entry(args), indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.output}")
    else:
        built = [json.loads(Path(f).read_text(encoding="utf-8")) for f in args.entries]
        catalog = bc.load_catalog(args.catalog)
        base_catalog = json.loads(json.dumps(catalog))
        rebuilds, news = apply(catalog, built)
        bc.dump_catalog(catalog, args.catalog)
        out = outputs(base_catalog, catalog, built, rebuilds, news)
        for k, v in out.items():
            print(f"{k}={v}")
        if args.github_output:
            with open(args.github_output, "a", encoding="utf-8") as f:
                f.writelines(f"{k}={v}\n" for k, v in out.items())


if __name__ == "__main__":
    main()
