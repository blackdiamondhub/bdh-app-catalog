#!/usr/bin/env python3
"""Set an app's display name (and, rarely, its description) in catalog.json.

    python scripts/set_name.py sunpeaks_events "Sun Peaks Events"
    python scripts/set_name.py stays --description "The lodge's stays ..."

The catalog owns app names: the builder names a new app once (from
``build.yml -f name=``, else its first tile title, else its id) and never
renames it afterwards. This is the way to change a name later; CI runs it
from .github/workflows/rename.yml. Names are plain text in the brand's own
casing ("PETKIT", "UniFi Screens"), never the id reformatted.

``--description`` fixes the Store text now; it follows the newest version's
wheel summary, so change the app's summary too or the next build brings the
old text back (validate.py flags role words either way).
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdhcatalog as bc  # noqa: E402


def set_name(catalog, app_id, name):
    """Rename ``app_id``; returns the old name."""
    app = catalog["apps"].get(app_id)
    if app is None:
        raise SystemExit(f"no app {app_id!r} in the catalog (a new app takes its name from "
                         "gh workflow run build.yml -f apps=<id> -f name=...)")
    problem = bc.name_problem(name)
    if problem:
        raise SystemExit(f"{name!r}: {problem}")
    if bc.id_derived(app_id, name):
        print(f"warning: {name!r} is just the id {app_id!r} reformatted", file=sys.stderr)
    old = app["name"]
    app["name"] = name
    return old


def set_description(catalog, app_id, description):
    """Replace ``app_id``'s description; returns the old one."""
    app = catalog["apps"].get(app_id)
    if app is None:
        raise SystemExit(f"no app {app_id!r} in the catalog")
    description = " ".join(str(description).split())
    if not description or "<" in description or ">" in description:
        raise SystemExit(f"{description!r}: a description is non-empty plain text")
    old = app.get("description", "")
    app["description"] = description
    return old


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("app")
    p.add_argument("name", nargs="?", default="")
    p.add_argument("--description", default="")
    p.add_argument("--catalog", default=str(bc.CATALOG))
    args = p.parse_args(argv)
    if not args.name and not args.description:
        p.error("give a name, --description, or both")
    catalog = bc.load_catalog(args.catalog)
    changed = False
    if args.name:
        old = set_name(catalog, args.app, args.name)
        changed |= old != args.name
        print(f"{args.app}: {old!r} -> {args.name!r}")
    if args.description:
        old = set_description(catalog, args.app, args.description)
        changed |= old != catalog["apps"][args.app]["description"]
        print(f"{args.app} description: {old!r} -> {catalog['apps'][args.app]['description']!r}")
    if not changed:
        # Asking for what the catalog already says is not an error: say so and
        # leave catalog.json alone (rename.yml then opens no PR).
        print(f"{args.app}: nothing to change, the catalog already says that")
        return
    bc.dump_catalog(catalog, args.catalog)


if __name__ == "__main__":
    main()
