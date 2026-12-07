#!/usr/bin/env python3
"""Promote a beta version to the stable channel in catalog.json.

A pre-release (e.g. 2.3.0b1) is added to the catalog as ``"channel": "beta"``,
so only beta hubs see it. Once it has proven itself there, promoting it flips
the entry to ``"stable"``: the same image (digest) then reaches every hub, no
rebuild. Run it through .github/workflows/promote.yml, which opens the PR:

    gh workflow run promote.yml -f app=weather -f version=2.3.0b1
    python scripts/promote.py weather 2.3.0b1          # locally

The PR's validation only passes if the version is built on the stable runtime
base (bdh-app-runtime:hub-api-<N>): a beta built on hub-api-<N>-beta while that
carries a pre-release bdh-sdk waits for the final SDK (and the builder's
rebuild onto it) before it can be promoted.

The entry records ``promoted_digest``: the image digest promote.yml audited
(``--audited-digest``, from lock_check.py). validate.py fails a change from
beta to stable unless the entry's image is that digest, so a rebuild that
lands between the audit and the merge can't ride along unaudited.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdhcatalog as bc  # noqa: E402


def promote(catalog, app_id, version, audited_digest=None):
    """Flip the entry to stable and record the digest that was audited
    (default: the entry's own, for callers that audit nothing)."""
    app = catalog["apps"].get(app_id)
    if app is None:
        raise SystemExit(f"no app {app_id!r} in the catalog")
    entry = next((v for v in app["versions"] if v["version"] == version.removeprefix("v")), None)
    if entry is None:
        raise SystemExit(f"{app_id} has no version {version!r}")
    if bc.channel(entry) != bc.BETA:
        raise SystemExit(f"{app_id} {entry['version']} is already {bc.channel(entry)}")
    if entry.get("yanked"):
        raise SystemExit(f"{app_id} {entry['version']} is yanked")
    current = bc.digest(entry["image"]) if bc.is_image(entry) else None
    if audited_digest is not None and audited_digest != current:
        raise SystemExit(f"{app_id} {entry['version']}: the audit checked {audited_digest}, "
                         f"the entry is {current}; run the promotion again")
    entry["channel"] = bc.STABLE
    if current:
        # Right after channel, as builder.ENTRY_KEYS orders it.
        items = [(k, v) for k, v in entry.items() if k != "promoted_digest"]
        entry.clear()
        for k, v in items:
            entry[k] = v
            if k == "channel":
                entry["promoted_digest"] = current
    return entry


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("app_id")
    p.add_argument("version")
    p.add_argument("--catalog", default=str(bc.CATALOG))
    p.add_argument("--audited-digest", help="the image digest the promotion audit checked (lock_check.py "
                                            "--digest-out); required for image entries")
    args = p.parse_args(argv)
    catalog = bc.load_catalog(args.catalog)
    entry = promote(catalog, args.app_id, args.version, args.audited_digest)
    if bc.is_image(entry) and not args.audited_digest:
        raise SystemExit("--audited-digest is required for an image entry (promote.yml passes it)")
    bc.dump_catalog(catalog, args.catalog)
    print(f"promoted {args.app_id} {entry['version']} to stable")


if __name__ == "__main__":
    main()
