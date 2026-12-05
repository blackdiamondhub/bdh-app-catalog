#!/usr/bin/env python3
"""Take the lock to audit at promotion out of the candidate image itself.

    python scripts/lock_check.py weather 2.3.0b1 -o lock.txt

Finds the version's entry, pulls its image by digest, copies
/opt/bdh/bdh-lock.txt out of it (``docker create`` + ``docker cp``; nothing
in the image runs) and checks the copy's sha256 against the entry's
``lock_sha256``, which the builder recorded for that digest. The audit then
reads this file, never a release asset (an asset can be replaced after the
build; the image digest can't).

Exit codes: 0 the lock is the one recorded; 1 it is not (or the image can't
be read); 3 there is nothing to check: the image predates the builder
keeping its lock (no ``lock_sha256`` or no file). promote.yml fails on 1,
and on 3 warns in ``warn`` mode and fails in ``fail`` mode.
"""
import argparse
import hashlib
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdhcatalog as bc  # noqa: E402

LOCK_PATH = "/opt/bdh/bdh-lock.txt"
OK, MISMATCH, ABSENT = 0, 1, 3


def docker(*args, run=subprocess.run):
    return run(["docker", *args], capture_output=True, text=True)


def find_entry(catalog, app_id, version):
    app = catalog.get("apps", {}).get(app_id)
    entry = next((v for v in (app or {}).get("versions", []) if v["version"] == version.removeprefix("v")), None)
    if entry is None or not bc.is_image(entry):
        raise SystemExit(f"{app_id} {version}: no image entry in the catalog")
    return entry


def extract(image, out, run=subprocess.run):
    """Copy LOCK_PATH out of ``image`` to ``out``. (found, problem)."""
    pulled = docker("pull", "-q", image, run=run)
    if pulled.returncode:
        return False, f"cannot pull {image}: {pulled.stderr.strip()[-300:]}"
    created = docker("create", image, run=run)
    if created.returncode:
        return False, f"cannot create a container from {image}: {created.stderr.strip()[-300:]}"
    cid = created.stdout.strip()
    try:
        copied = docker("cp", f"{cid}:{LOCK_PATH}", str(out), run=run)
        if copied.returncode:
            return False, ""
        return True, ""
    finally:
        docker("rm", "-f", cid, run=run)


def check(entry, out, run=subprocess.run):
    """(code, message)."""
    want = entry.get("lock_sha256")
    found, problem = extract(entry["image"], out, run=run)
    if problem:
        return MISMATCH, problem
    if not want and not found:
        return ABSENT, "the image predates the builder keeping its lock; nothing authenticated to audit"
    if not want:
        return ABSENT, "the entry records no lock_sha256 for this image; nothing authenticated to audit"
    if not found:
        return MISMATCH, f"the entry records lock_sha256 but the image has no {LOCK_PATH}"
    got = hashlib.sha256(Path(out).read_bytes()).hexdigest()
    if got != want:
        return MISMATCH, f"{LOCK_PATH} in the image is sha256 {got}, the entry records {want}"
    return OK, f"lock {got} matches the entry"


def main(argv=None, run=subprocess.run):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("app_id")
    p.add_argument("version")
    p.add_argument("-o", "--output", required=True)
    p.add_argument("--catalog", default=str(bc.CATALOG))
    args = p.parse_args(argv)
    entry = find_entry(bc.load_catalog(args.catalog), args.app_id, args.version)
    code, message = check(entry, args.output, run=run)
    print(f"{args.app_id} {entry['version']} ({bc.digest(entry['image'])}): {message}")
    return code


if __name__ == "__main__":
    sys.exit(main())
