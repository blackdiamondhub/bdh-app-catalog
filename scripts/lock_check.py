#!/usr/bin/env python3
"""Take the lock to audit at promotion out of the candidate image itself.

    python scripts/lock_check.py weather 2.3.0b1 -o lock.txt

Finds the version's entry, pulls its image by digest, copies
/opt/bdh/bdh-lock.txt out of it (``docker create`` + ``docker cp``; nothing
in the image runs) and checks the copy's sha256 against the entry's
``lock_sha256``, which the builder recorded for that digest. The audit then
reads this file, never a release asset (an asset can be replaced after the
build; the image digest can't).

An entry without ``lock_sha256`` has nothing authenticated to compare with,
so its image isn't touched at all.

``--digest-out FILE`` writes the digest of the entry this checked
(``sha256:...``), whatever the outcome; promote.py records it in the entry
as ``promoted_digest`` and validate.py fails the promotion if the entry's
image is any other digest by the time it merges.

Exit codes: 0 the lock is the one recorded; 1 a verified mismatch (the
image's copy differs from ``lock_sha256``, or the image has no copy although
the entry records one); 3 there is nothing to check (no ``lock_sha256``);
4 the check couldn't run (registry or Docker error). promote.yml always
fails on 1; on 3 and 4 it warns in ``warn`` mode and fails in ``fail`` mode.
"""
import argparse
import hashlib
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdhcatalog as bc  # noqa: E402

LOCK_PATH = "/opt/bdh/bdh-lock.txt"
OK, MISMATCH, ABSENT, UNAVAILABLE = 0, 1, 3, 4
# What docker cp says when the path isn't in the image (a verified absence);
# any other cp failure is the check not running.
_NOT_IN_IMAGE = re.compile(r"Could not find the file|No such container:path|no such file or directory", re.I)


def docker(*args, run=subprocess.run):
    return run(["docker", *args], capture_output=True, text=True)


def find_entry(catalog, app_id, version):
    app = catalog.get("apps", {}).get(app_id)
    entry = next((v for v in (app or {}).get("versions", []) if v["version"] == version.removeprefix("v")), None)
    if entry is None or not bc.is_image(entry):
        raise SystemExit(f"{app_id} {version}: no image entry in the catalog")
    return entry


def extract(image, out, run=subprocess.run):
    """Copy LOCK_PATH out of ``image`` to ``out``. (found, problem): ``problem``
    is set when the check couldn't run, never for a file the image lacks."""
    try:
        pulled = docker("pull", "-q", image, run=run)
        if pulled.returncode:
            return False, f"cannot pull {image}: {pulled.stderr.strip()[-300:]}"
        created = docker("create", image, run=run)
        if created.returncode:
            return False, f"cannot create a container from {image}: {created.stderr.strip()[-300:]}"
    except OSError as exc:
        return False, f"cannot run docker: {exc}"
    cid = created.stdout.strip()
    try:
        copied = docker("cp", f"{cid}:{LOCK_PATH}", str(out), run=run)
        if copied.returncode:
            if _NOT_IN_IMAGE.search(copied.stderr or ""):
                return False, ""
            return False, f"cannot copy {LOCK_PATH} out of {image}: {(copied.stderr or '').strip()[-300:]}"
        return True, ""
    finally:
        docker("rm", "-f", cid, run=run)


def check(entry, out, run=subprocess.run):
    """(code, message)."""
    want = entry.get("lock_sha256")
    if not want:
        # Nothing authenticated to compare with: don't touch the registry.
        return ABSENT, "the entry records no lock_sha256 for this image; nothing authenticated to audit"
    found, problem = extract(entry["image"], out, run=run)
    if problem:
        return UNAVAILABLE, f"audit unavailable: {problem}"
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
    p.add_argument("--digest-out", help="write the checked entry's image digest here (promote.py records it)")
    args = p.parse_args(argv)
    entry = find_entry(bc.load_catalog(args.catalog), args.app_id, args.version)
    if args.digest_out:
        Path(args.digest_out).write_text(bc.digest(entry["image"]) + "\n")
    code, message = check(entry, args.output, run=run)
    print(f"{args.app_id} {entry['version']} ({bc.digest(entry['image'])}): {message}")
    return code


if __name__ == "__main__":
    sys.exit(main())
