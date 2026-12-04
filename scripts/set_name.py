#!/usr/bin/env python3
"""Set an app's display name in catalog.json.

    python scripts/set_name.py sunpeaks_events "Sun Peaks Events"

The catalog owns app names: the builder names a new app once (from
``build.yml -f name=``, else its first tile title, else its id) and never
renames it afterwards. This is the way to change a name later; CI runs it
from .github/workflows/rename.yml. Names are plain text in the brand's own
casing ("PetKit", "UniFi Screens"), never the id reformatted.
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


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("app")
    p.add_argument("name")
    p.add_argument("--catalog", default=str(bc.CATALOG))
    args = p.parse_args(argv)
    catalog = bc.load_catalog(args.catalog)
    old = set_name(catalog, args.app, args.name)
    bc.dump_catalog(catalog, args.catalog)
    print(f"{args.app}: {old!r} -> {args.name!r}")


if __name__ == "__main__":
    main()
