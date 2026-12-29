"""Shared helpers for reading app wheels and editing catalog.json.

Stdlib only, so the release workflow can run it without installing anything.
"""
import ast
import configparser
import email.parser
import hashlib
import json
import os
import re
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "catalog.json"
SCHEMA = ROOT / "schema" / "catalog.schema.json"

SCHEMA_VERSION = 1
# The GitHub org was renamed from blackdiamondlodge to blackdiamondhub.
# Published entries keep the org they were made under, so validation accepts
# every org in ORGS while new entries are generated under ORG (the new org).
ORGS = ("blackdiamondlodge", "blackdiamondhub")
OLD_ORG, NEW_ORG = ORGS
ORG = os.environ.get("BDH_ORG") or NEW_ORG
if ORG not in ORGS:
    raise RuntimeError(f"BDH_ORG={ORG!r} is not one of {', '.join(ORGS)}")
ENTRY_POINT_GROUP = "blackdiamondhub.plugins"
SIGNER_WORKFLOW = f"{ORG}/bdh-sdk/.github/workflows/app-release.yml"
CATALOG_REPO = f"{ORG}/bdh-app-catalog"
BUILDER_WORKFLOW = f"{CATALOG_REPO}/.github/workflows/build.yml"
IMAGE_PREFIX = f"ghcr.io/{ORG}/"
BASE_REPO = f"{IMAGE_PREFIX}bdh-app-runtime"
SIGNER_WORKFLOWS = tuple(f"{o}/bdh-sdk/.github/workflows/app-release.yml" for o in ORGS)
BUILDER_WORKFLOWS = tuple(f"{o}/bdh-app-catalog/.github/workflows/build.yml" for o in ORGS)
# Fields of an image entry that a rebuild (same release, new base) changes.
REBUILD_FIELDS = {"image", "base", "build", "built_at", "attestation", "lock_sha256"}

# Mirrors bdh_sdk.plugins / bdh_sdk.provides so a wheel can be read without
# importing it (or the SDK).
NETWORKS = {"NETWORK_NONE": "none", "NETWORK_OUTBOUND": "outbound", "NETWORK_LAN": "lan"}
LIFECYCLES = {"LIFECYCLE_ALWAYS": "always", "LIFECYCLE_ON_DEMAND": "on_demand"}
CAPABILITIES = {"STATS": "stats", "BACKGROUNDS": "backgrounds", "SAVER": "saver", "SEASON": "season"}
COMPANIONS = ("go2rtc", "aec")
DEFAULT_MEMORY_MB = 96
DEFAULTS = {
    "permissions": [],
    "network": "outbound",
    "lifecycle": "on_demand",
    "memory_mb": DEFAULT_MEMORY_MB,
    "companions": [],
}
MANIFEST_FIELDS = tuple(DEFAULTS)
# bdh-sdk 0.20.0 introduced API_VERSION 2 (RPC transport, container runtime).
API2_MIN_SDK = (0, 20)

# ``min_hub``: the hub level an image version needs beyond hub_api. The SDK
# writes it into the manifest (PluginSpec.min_hub, only when set); the hub
# (broker.catalog.HUB_LEVEL, served at /_broker/level) hides an entry above
# its level and the supervisor refuses it. Level 1 brought scoped Home
# Assistant grants (ha.call:<domain>.<service>@<target>), so a version that
# asks for one needs min_hub >= 1. The bound matches the SDK and supervisor.
MAX_HUB_LEVEL = 10_000
SCOPED_HA_MIN_HUB = 1


def min_hub_problem(level):
    """Why ``level`` isn't a valid min_hub (a whole number 1..MAX_HUB_LEVEL), or None."""
    if not isinstance(level, int) or isinstance(level, bool) or not 1 <= level <= MAX_HUB_LEVEL:
        return f"min_hub must be a whole number from 1 to {MAX_HUB_LEVEL}, not {level!r}"
    return None


def scoped_ha(permissions):
    """The scoped ha.call grants (``ha.call:<d>.<s>@<target>``) in ``permissions``."""
    if not isinstance(permissions, list):
        return []
    return [p for p in permissions if isinstance(p, str) and p.startswith("ha.call:") and "@" in p]


VERSION_RE = re.compile(r"^(\d+(?:\.\d+)*)(?:(a|b|rc)(\d+))?$")
_PRE_ORDER = {"a": 0, "b": 1, "rc": 2, None: 3}
# Release channels. A PEP 440 pre-release (aN/bN/rcN) is published as a beta;
# promote.py may later move it to stable (same image). Absent means stable.
STABLE, BETA = "stable", "beta"
CHANNELS = (STABLE, BETA)


def version_key(version):
    """Sort key for the X.Y.Z[aN|bN|rcN] versions the catalog accepts."""
    m = VERSION_RE.match(version)
    if not m:
        raise ValueError(f"unsupported version {version!r}")
    release = tuple(int(p) for p in m.group(1).split("."))
    release += (0,) * (4 - len(release))
    return release, _PRE_ORDER[m.group(2)], int(m.group(3) or 0)


def is_prerelease(version):
    m = VERSION_RE.match(version)
    if not m:
        raise ValueError(f"unsupported version {version!r}")
    return m.group(2) is not None


def channel_for(version):
    """The channel a version is first published in."""
    return BETA if is_prerelease(version) else STABLE


def channel(entry):
    return entry.get("channel", STABLE)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_catalog(path=CATALOG):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def render_catalog(catalog):
    """The canonical text of catalog.json: apps by id, versions newest first."""
    catalog["apps"] = dict(sorted(catalog["apps"].items()))
    for app in catalog["apps"].values():
        app["versions"].sort(key=lambda v: version_key(v["version"]), reverse=True)
    return json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"


def dump_catalog(catalog, path=CATALOG):
    Path(path).write_text(render_catalog(catalog), encoding="utf-8", newline="\n")


#: Repo name prefixes of the org's app repos: apps, and connectors (apps that
#: read vendor appliances for the hub, kind="connector"). Both build as images
#: named after the app id (bdh-app-<id>).
REPO_PREFIXES = ("bdh-app-", "bdh-connector-")
NOT_APP_REPOS = frozenset({"bdh-app-catalog"})


def is_app_repo(name):
    """Whether the org repo ``name`` (no owner) holds an app or a connector."""
    return name.startswith(REPO_PREFIXES) and name not in NOT_APP_REPOS


def repo_app_name(repo):
    """``owner/bdh-app-snow-report`` or ``bdh-connector-x`` without owner and prefix."""
    name = repo.split("/", 1)[-1]
    for prefix in REPO_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def image_repo(app_id):
    return f"{IMAGE_PREFIX}bdh-app-{app_id}"


def image_repos(app_id):
    """Every accepted image repo for ``app_id``, one per org in ORGS."""
    return tuple(f"ghcr.io/{o}/bdh-app-{app_id}" for o in ORGS)


def repo_with_org(repo, org):
    """``owner/name`` moved under ``org``."""
    return f"{org}/{repo.split('/', 1)[1]}"


def same_repo(a, b):
    """``a`` and ``b`` are the same repo, possibly under different orgs in ORGS."""
    if a == b:
        return True
    try:
        (oa, na), (ob, nb) = a.split("/", 1), b.split("/", 1)
    except (AttributeError, ValueError):
        return False
    return na == nb and oa in ORGS and ob in ORGS


_OLD_ORG_PATH = re.compile(rf"(?<![\w.-]){OLD_ORG}/")


def org_moved(old, new, key=None):
    """``new`` is ``old`` with zero or more old-org paths moved to the new org.

    One-way: moving back to the old org (a name anyone could claim after the
    rename) is a change. ``attestation`` records name the org that signed them
    and must stay exactly as published."""
    if old == new:
        return True
    if key == "attestation":
        return False
    if isinstance(old, str) and isinstance(new, str):
        return _OLD_ORG_PATH.sub(f"{NEW_ORG}/", old) == new
    if isinstance(old, dict) and isinstance(new, dict):
        return set(old) == set(new) and all(org_moved(old[k], new[k], k) for k in old)
    if isinstance(old, list) and isinstance(new, list):
        return len(old) == len(new) and all(org_moved(o, n, key) for o, n in zip(old, new))
    return False


def digest(ref):
    """The ``sha256:...`` part of ``name@sha256:...`` (``ref`` if there is none)."""
    return ref.rsplit("@", 1)[-1] if isinstance(ref, str) else ref


def is_image(entry):
    return entry.get("kind") == "image"


def retired(app):
    """Every version is yanked: the app is gone (e.g. renamed) and no longer holds its repo."""
    versions = app.get("versions") or []
    return bool(versions) and all(v.get("yanked") for v in versions)


def default_name(app_id):
    """The name a builder would make up from an id ("sunpeaks_events" ->
    "Sunpeaks Events"). Only a placeholder: a catalog name is curated."""
    return app_id.replace("_", " ").replace("-", " ").title()


def id_derived(app_id, name):
    """Whether ``name`` is just ``app_id`` reformatted (the id itself, or its
    words title-cased or lower-cased). A brand casing such as "PETKIT" for
    ``petkit`` is a curated name, not a derived one."""
    words = app_id.replace("-", "_").split("_")
    forms = {app_id, default_name(app_id), " ".join(words), "-".join(words), "_".join(words)}
    return name.strip() in forms


NAME_MAX = 40


def name_problem(name):
    """Why ``name`` can't be a display name (None if it can). Names are plain
    text: the hub escapes them, but control characters and markup never
    belong in one."""
    if not isinstance(name, str) or not name.strip():
        return "name is empty"
    if name != name.strip():
        return "name has leading or trailing spaces"
    if len(name) > NAME_MAX:
        return f"name is longer than {NAME_MAX} characters"
    if any(ord(c) < 32 or ord(c) == 127 for c in name) or "<" in name or ">" in name:
        return "name has control characters or markup"
    return None


ICON_HOST = "raw.githubusercontent.com"
_ICON_PATH = re.compile(r"^/[A-Za-z0-9._/-]+\.svg$")


def icon_problem(icon, repo):
    """Why ``icon`` can't be an app's catalog icon (None if it can). The same
    rule as the hub's ``broker.names.catalog_icon``, so the catalog never
    publishes an icon the hub would refuse: an ``https`` SVG on
    raw.githubusercontent.com, in the app's own repo (either org), at a ref
    and a plain path, with no query, fragment or dot segments."""
    if not isinstance(icon, str) or not icon:
        return "icon is not a URL"
    if not isinstance(repo, str) or "/" not in repo:
        return "app has no repo to check the icon against"
    try:
        parts = urlsplit(icon)
    except ValueError:
        return "icon is not a URL"
    if parts.scheme != "https" or parts.netloc != ICON_HOST:
        return f"icon must be https://{ICON_HOST}/..."
    if parts.query or parts.fragment:
        return "icon has a query or fragment"
    path = parts.path
    if not _ICON_PATH.match(path) or "/../" in path or "/./" in path or "//" in path:
        return "icon must be a plain .svg path"
    segs = path.split("/")
    if len(segs) < 5 or segs[1] not in ORGS or segs[2] != repo.split("/", 1)[1]:
        return f"icon is not from {repo}"
    return None


def icon_url(repo, tag, icon_path):
    """The catalog icon URL for ``icon_path`` in a release, or None when the
    hub wouldn't draw it (not an SVG, say): "no icon" rather than a broken one."""
    if not icon_path:
        return None
    url = f"https://{ICON_HOST}/{repo}/{tag}/{icon_path}"
    return None if icon_problem(url, repo) else url


def release_url_prefix(repo):
    return f"https://github.com/{repo}/releases/download/"


def normalize_dist(name):
    return re.sub(r"[-_.]+", "-", name).lower()


class WheelError(Exception):
    pass


def _literal(node, names=None):
    """Evaluate a literal, or a bare/attribute name found in ``names``."""
    if names is not None:
        if isinstance(node, ast.Name) and node.id in names:
            return names[node.id]
        if isinstance(node, ast.Attribute) and node.attr in names:
            return names[node.attr]
    return ast.literal_eval(node)


def _call_name(node):
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name):
            return node.func.id
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
    return None


def _find_spec_call(source, attr, filename):
    tree = ast.parse(source, filename)
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        if any(isinstance(t, ast.Name) and t.id == attr for t in targets):
            if _call_name(node.value) == "PluginSpec":
                return node.value
    raise WheelError(f"{filename}: no `{attr} = PluginSpec(...)` at module level")


def parse_requirement(req):
    """Split a Requires-Dist value into (name, specifier), ignoring markers."""
    req = req.split(";", 1)[0].strip()
    m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?\s*(.*)$", req)
    if not m:
        return req, ""
    spec = m.group(3).strip()
    if spec.startswith("(") and spec.endswith(")"):
        spec = spec[1:-1].strip()
    return m.group(1), spec


def _min_version(specifier):
    for part in specifier.split(","):
        part = part.strip()
        for op in (">=", "==", "~="):
            if part.startswith(op):
                nums = re.match(r"\d+(?:\.\d+)*", part[len(op):].strip())
                if nums:
                    return tuple(int(p) for p in nums.group(0).split("."))
    return None


def read_wheel(path):
    """Return what the catalog needs from a built app wheel.

    The PluginSpec is read with ``ast`` rather than imported, so the wheel's
    code never runs. Manifest fields that are not literals (or known SDK
    constants) raise WheelError; pass ``--manifest`` to add_version.py then.
    """
    path = Path(path)
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        tops = {n.split("/", 1)[0] for n in names}
        dist_info = sorted(t for t in tops if t.endswith(".dist-info"))
        if len(dist_info) != 1:
            raise WheelError(f"{path.name}: expected one .dist-info directory, found {dist_info}")
        dist_info = dist_info[0]
        meta = email.parser.Parser().parsestr(zf.read(f"{dist_info}/METADATA").decode("utf-8"))

        ep_name = f"{dist_info}/entry_points.txt"
        if ep_name not in names:
            raise WheelError(f"{path.name}: no entry_points.txt (not a hub app)")
        eps = configparser.ConfigParser(delimiters=("=",))
        eps.optionxform = str
        eps.read_string(zf.read(ep_name).decode("utf-8"))
        if not eps.has_section(ENTRY_POINT_GROUP) or len(eps.items(ENTRY_POINT_GROUP)) != 1:
            raise WheelError(f"{path.name}: needs exactly one [{ENTRY_POINT_GROUP}] entry point")
        (ep_id, target), = eps.items(ENTRY_POINT_GROUP)
        module, _, attr = target.strip().partition(":")
        module_file = module.replace(".", "/") + ".py"
        if module_file not in names:
            module_file = module.replace(".", "/") + "/__init__.py"
        if module_file not in names:
            raise WheelError(f"{path.name}: entry point module {module!r} not in wheel")
        source = zf.read(module_file).decode("utf-8")
        call = _find_spec_call(source, attr or "spec", module_file)

        kw = {k.arg: k.value for k in call.keywords if k.arg}
        try:
            spec_id = _literal(kw["id"])
        except (KeyError, ValueError) as exc:
            raise WheelError(f"{module_file}: PluginSpec id must be a string literal") from exc
        if spec_id != ep_id.strip():
            raise WheelError(f"entry point name {ep_id!r} != PluginSpec id {spec_id!r}")

        manifest, declared = dict(DEFAULTS), []
        resolvers = {"network": NETWORKS, "lifecycle": LIFECYCLES,
                     "memory_mb": {"DEFAULT_MEMORY_MB": DEFAULT_MEMORY_MB}}
        for field in MANIFEST_FIELDS:
            if field not in kw:
                continue
            try:
                value = _literal(kw[field], resolvers.get(field))
            except ValueError as exc:
                raise WheelError(f"{module_file}: PluginSpec {field} is not a literal; pass --manifest") from exc
            if field == "permissions":
                value = sorted(set(value))
            elif field == "companions":
                value = list(value)
            manifest[field] = value
            declared.append(field)

        provides = []
        if "provides" in kw:
            node = kw["provides"]
            if not isinstance(node, ast.Dict):
                raise WheelError(f"{module_file}: PluginSpec provides must be a dict literal; pass --manifest")
            try:
                provides = sorted(_literal(k, CAPABILITIES) for k in node.keys)
            except ValueError as exc:
                raise WheelError(f"{module_file}: unknown provides key; pass --manifest") from exc
        manifest["provides"] = provides

        title = icon = None
        tiles = kw.get("tiles")
        if isinstance(tiles, (ast.Tuple, ast.List)):
            for tile in tiles.elts:
                if _call_name(tile) != "Tile":
                    continue
                tkw = {k.arg: k.value for k in tile.keywords if k.arg}
                try:
                    if "title" in tkw:
                        title = _literal(tkw["title"])
                    elif tile.args:
                        title = _literal(tile.args[0])
                    if "icon" in tkw:
                        icon = _literal(tkw["icon"])
                except ValueError:
                    pass
                break
        icon_path = None
        if isinstance(icon, str) and "/" in icon:
            candidate = f"{module.split('.', 1)[0]}/static/{icon}"
            if candidate in names:
                icon_path = candidate
        if icon_path is None:
            # Tile-less apps (connectors, quick actions) still ship the
            # conventional tile icon for the Store and Settings.
            candidate = f"{module.split('.', 1)[0]}/static/{spec_id}/hub/icon.svg"
            if candidate in names:
                icon_path = candidate

        requires = meta.get_all("Requires-Dist") or []
        sdk_spec = ""
        others = []
        for req in requires:
            if "extra ==" in req:
                continue
            name, spec = parse_requirement(req)
            if normalize_dist(name) == "bdh-sdk":
                sdk_spec = spec
            else:
                others.append(req.split(";", 1)[0].strip())

        hub_api = None
        if "api_version" in kw:
            try:
                hub_api = _literal(kw["api_version"], {"API_VERSION": None})
            except ValueError as exc:
                raise WheelError(f"{module_file}: PluginSpec api_version is not a literal") from exc
        if hub_api is None:
            # Unset (or API_VERSION): the app targets the API of the SDK it is
            # built against, so infer it from the minimum bdh-sdk it allows.
            min_sdk = _min_version(sdk_spec) if sdk_spec else None
            hub_api = 2 if min_sdk and min_sdk[:2] >= API2_MIN_SDK else 1

    return {
        "id": spec_id,
        "dist_name": meta["Name"],
        "version": meta["Version"],
        "summary": meta.get("Summary") or "",
        "title": title,
        "icon_path": icon_path,
        "requires_sdk": sdk_spec,
        "requires": others,
        "hub_api": hub_api,
        "manifest": manifest,
        "manifest_declared": declared,
    }
