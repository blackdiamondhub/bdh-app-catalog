#!/usr/bin/env python3
"""Re-audit every promotion in a change, in the required check (validate.yml).

    python scripts/promotion_gate.py catalog.json --base base.json --sdk .sdk --mode warn

For every image entry that is beta in ``--base`` and stable in ``catalog``
(a promotion, however the PR was made), this runs the promotion audit on
that entry's exact image digest in the catalog being validated (the merged
head): scripts/lock_check.py takes the lock out of the image and checks it
against the entry's ``lock_sha256``, then scripts/audit_gate.sh audits it
with the pinned bdh-sdk scanner. That is the path promote.yml runs before
it opens its PR; running it here means neither a hand-made promotion nor a
rebuild merged between promote.yml's audit and the merge goes unaudited.

- A verified mismatch (the image's lock differs from ``lock_sha256``, or the
  image has none although the entry records one) fails in every mode.
- No ``lock_sha256`` (nothing authenticated to audit) and "audit
  unavailable" (registry or Docker error) warn in ``warn`` mode and fail in
  ``fail`` mode.
- The scanner's verdict follows audit_gate.sh: warn never fails, fail fails.
- Waivers come only from ``--exceptions``: the base's audit-exceptions.json,
  never the change's own (a PR could otherwise waive its own finding). The
  scanner is given that file explicitly, so it neither reads the checkout's
  copy nor fetches one; a waiver has to merge in its own PR first.

Exit codes: 0 pass (or warn), 1 fail.
"""
import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdhcatalog as bc  # noqa: E402
import lock_check  # noqa: E402

GATE = Path(__file__).resolve().parent / "audit_gate.sh"


def promotions(catalog, base):
    """[(app_id, entry)]: image entries that go from beta in ``base`` to stable in ``catalog``."""
    out = []
    for app_id, app in sorted(catalog.get("apps", {}).items()):
        old = {v["version"]: v for v in (base or {}).get("apps", {}).get(app_id, {}).get("versions", [])}
        for v in app.get("versions", []):
            was = old.get(v["version"])
            if was is not None and bc.is_image(v) and bc.channel(was) == bc.BETA and bc.channel(v) == bc.STABLE:
                out.append((app_id, v))
    return out


def scan(sdk, lock, app_id, mode, exceptions):
    env = {**os.environ, "BDH_AUDIT_EXCEPTIONS": str(Path(exceptions).resolve())}
    return subprocess.run(["bash", str(GATE), str(sdk), str(lock), app_id, mode, "promote"],
                          check=False, env=env).returncode


def gate(catalog, base, sdk, mode, exceptions, docker=subprocess.run, scanner=scan, log=print):
    """0 or 1, logging one line per promotion. ``exceptions``: the base's audit-exceptions.json."""
    if not Path(exceptions).is_file():
        log(f"::error title=Promotion audit::no base exceptions file at {exceptions}")
        return 1
    found = promotions(catalog, base)
    if not found:
        log("promotion audit: no promotions in this change")
        return 0
    failed = False
    with tempfile.TemporaryDirectory() as tmp:
        for n, (app_id, entry) in enumerate(found):
            where = f"{app_id} {entry['version']} ({bc.digest(entry['image'])})"
            lock = Path(tmp) / f"{n}-bdh-lock.txt"
            code, message = lock_check.check(entry, lock, run=docker)
            if code == lock_check.OK:
                rc = scanner(sdk, lock, app_id, mode, exceptions)
                log(f"promotion audit: {where}: {message}; audited ({mode} mode), scanner gate exit {rc}")
                failed |= rc != 0
            elif code in (lock_check.ABSENT, lock_check.UNAVAILABLE):
                level = "error" if mode == "fail" else "warning"
                log(f"::{level} title=Promotion audit::{where}: {message}"
                    + ("" if mode == "fail" else "; not audited (warn mode)"))
                failed |= mode == "fail"
            else:
                log(f"::error title=Promotion audit::{where}: {message}")
                failed = True
    return 1 if failed else 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("catalog")
    p.add_argument("--base", required=True, help="the catalog.json this change is based on (empty: nothing to do)")
    p.add_argument("--sdk", required=True, help="a bdh-sdk checkout at v0 (builder/audit.sh)")
    p.add_argument("--mode", choices=["warn", "fail"], required=True)
    p.add_argument("--exceptions", required=True,
                   help="the BASE's audit-exceptions.json (validate.yml writes it from the base ref)")
    args = p.parse_args(argv)
    base_path = Path(args.base)
    if not base_path.exists() or not base_path.stat().st_size:
        print("promotion audit: no base catalog; nothing to compare")
        return 0
    return gate(bc.load_catalog(args.catalog), bc.load_catalog(base_path), args.sdk, args.mode, args.exceptions)


if __name__ == "__main__":
    sys.exit(main())
