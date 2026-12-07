"""Checks for the catalog's two policy files next to catalog.json.

``egress-baseline.json``: per app, the registrable domains it is expected to
connect to. Hubs fetch it with the catalog and mark these domains "catalog"
in the app's Talks to list (no notice). Domains must be in the one canonical
form every repo shares (``egress_names.canonical_host``: lower-case, IDNA
A-labels, DNS label grammar, or an IP literal), sorted and unique, and the
app must be in the catalog. Grouping into registrable domains needs the
Public Suffix List, which lives in the hub; this file only lists the result.

``audit-exceptions.json``: advisories the dependency audit (bdh-sdk
``builder/audit.py``) accepts. Each names the advisory, the app (or "*"),
the package and its exact locked version(s), who approved it and when; it
lasts at most 90 days. Structure errors fail validation; an exception that
has expired only warns here (the audit itself stops honouring it).
"""
import datetime as dt
import json
from pathlib import Path

import bdhcatalog as bc
import egress_names

ROOT = bc.ROOT
BASELINE = ROOT / "egress-baseline.json"
EXCEPTIONS = ROOT / "audit-exceptions.json"
BASELINE_SCHEMA = ROOT / "schema" / "egress-baseline.schema.json"
EXCEPTIONS_SCHEMA = ROOT / "schema" / "audit-exceptions.schema.json"
MAX_EXCEPTION_DAYS = 90


def _schema_errors(data, schema_path, label):
    import jsonschema

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    return [f"{label}: {'/'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}"
            for e in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path))]


def render(data):
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def load(path):
    """(data, errors): a missing file, or one that isn't a JSON object, is an
    error (both files are required). ``data`` is a dict or None."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        return None, [f"{Path(path).name}: cannot read ({type(exc).__name__})"]
    try:
        data = json.loads(text)
    except ValueError as exc:
        return None, [f"{Path(path).name}: not JSON ({exc})"]
    if not isinstance(data, dict):
        # null, a list or a scalar would skip every check below.
        return None, [f"{Path(path).name}: must be a JSON object, not {type(data).__name__}"]
    if text != render(data):
        return data, [f"{Path(path).name}: not in canonical form (2-space JSON, one trailing newline)"]
    return data, []


def check_baseline(baseline, catalog):
    errors = _schema_errors(baseline, BASELINE_SCHEMA, "egress-baseline.json")
    if errors:
        return errors
    apps = catalog.get("apps", {})
    for app_id, entry in baseline["apps"].items():
        where = f"egress-baseline.json: {app_id}"
        if app_id not in apps:
            errors.append(f"{where}: not an app in catalog.json")
        domains = entry["domains"]
        for d in domains:
            canon = egress_names.canonical_host(d)
            if canon != d:
                errors.append(f"{where}: {d!r} is not a canonical host name"
                              + (f" (write {canon!r})" if canon and canon not in egress_names.SENTINELS else ""))
        if domains != sorted(domains):
            errors.append(f"{where}: domains must be sorted")
    if list(baseline["apps"]) != sorted(baseline["apps"]):
        errors.append("egress-baseline.json: apps must be sorted by id")
    return errors


def check_exceptions(data, catalog, today=None):
    """(errors, warnings)."""
    errors = _schema_errors(data, EXCEPTIONS_SCHEMA, "audit-exceptions.json")
    if errors:
        return errors, []
    today = today or dt.date.today()
    apps = catalog.get("apps", {})
    warnings, seen = [], set()
    for n, e in enumerate(data["exceptions"]):
        where = f"audit-exceptions.json: #{n} {e['id']} {e['package']}"
        if e["app"] != "*" and e["app"] not in apps:
            errors.append(f"{where}: app {e['app']!r} is not in catalog.json")
        try:
            approved, expires = dt.date.fromisoformat(e["approved"]), dt.date.fromisoformat(e["expires"])
        except ValueError:
            errors.append(f"{where}: approved/expires is not a real date")
            continue
        if expires < approved:
            errors.append(f"{where}: expires before it was approved")
        elif (expires - approved).days > MAX_EXCEPTION_DAYS:
            errors.append(f"{where}: lasts {(expires - approved).days} days (at most {MAX_EXCEPTION_DAYS})")
        if approved > today:
            errors.append(f"{where}: approved in the future")
        if expires < today:
            warnings.append(f"{where}: expired {expires.isoformat()}; no longer honoured (remove it or renew it)")
        versions = e["version"] if isinstance(e["version"], list) else [e["version"]]
        key = (e["id"], e["app"], e["package"].lower(), tuple(sorted(versions)))
        if key in seen:
            errors.append(f"{where}: duplicate exception")
        seen.add(key)
    return errors, warnings


def check_all(catalog, root=ROOT, today=None):
    """(errors, warnings) for both files under ``root``."""
    errors, warnings = [], []
    baseline, errs = load(Path(root) / BASELINE.name)
    errors += errs
    if not errs:
        errors += check_baseline(baseline, catalog)
    exceptions, errs = load(Path(root) / EXCEPTIONS.name)
    errors += errs
    if not errs:
        e, w = check_exceptions(exceptions, catalog, today)
        errors += e
        warnings += w
    return errors, warnings
