#!/usr/bin/env python3
"""Daily dependency audit status for every app (audit-report.yml).

    python scripts/audit_report.py --sdk .sdk --pip-audit "venv/bin/python -m pip_audit"

For each app that isn't retired, audits the lock of its newest stable and
newest beta version (not yanked), plus the runtime base's lock (bdh-supervisor
runtime/requirements.txt on main), with bdh-sdk's builder/audit.py in warn
mode and this repo's audit-exceptions.json, and prints one table. The table is
what the switch from warn to fail reads: every row "clean" (findings all
excepted counts as clean) for 7 days in a row.

The locks come from the release assets (``bdh-lock.txt``), which is cheap; a
promotion audits the lock inside the image instead (scripts/lock_check.py).
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdhcatalog as bc  # noqa: E402
import policy  # noqa: E402

RUNTIME_REPO = f"{bc.ORG}/bdh-supervisor"
RUNTIME_LOCK = "runtime/requirements.txt"


def pick_entries(catalog):
    """[(app_id, channel, entry)]: per app, the newest non-yanked version of each channel."""
    out = []
    for app_id in sorted(catalog.get("apps", {})):
        app = catalog["apps"][app_id]
        if bc.retired(app):
            continue
        for ch in bc.CHANNELS:
            live = [v for v in app["versions"] if bc.channel(v) == ch and not v.get("yanked") and bc.is_image(v)]
            if live:
                out.append((app_id, ch, max(live, key=lambda v: bc.version_key(v["version"]))))
    return out


def fetch_release_lock(repo, version, dest):
    proc = subprocess.run(["gh", "release", "download", f"v{version}", "-R", repo, "-p", "bdh-lock.txt",
                           "-D", str(dest), "--clobber"], capture_output=True, text=True, check=False)
    return None if proc.returncode else Path(dest) / "bdh-lock.txt"


def fetch_runtime_lock(dest):
    proc = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github.raw",
                           f"repos/{RUNTIME_REPO}/contents/{RUNTIME_LOCK}"], capture_output=True, text=True,
                          check=False)
    if proc.returncode:
        return None
    path = Path(dest) / "requirements.txt"
    path.write_text(proc.stdout)
    return path


def audit(sdk, pip_audit, lock, app, exceptions, work):
    out = Path(work) / "result.json"
    out.unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"}
    subprocess.run([sys.executable, str(Path(sdk) / "builder" / "audit.py"), "--lock", str(lock), "--app", app,
                    "--mode", "warn", "--context", "build", "--exceptions", str(exceptions),
                    "--pip-audit", pip_audit, "--json-out", str(out)], capture_output=True, text=True, env=env,
                   check=False)
    try:
        return json.loads(out.read_text())
    except (OSError, ValueError):
        return {"status": "scan failed", "error": "audit.py wrote no result", "findings": [], "excepted": [],
                "exception_problems": []}


def row(app, channel, version, result):
    findings = ", ".join(f"{f['package']} {f['version']} {f['id']}" for f in result.get("findings", []))
    problems = "; ".join(p["problem"] for p in result.get("exception_problems", []))
    return {"app": app, "channel": channel, "version": version, "status": result.get("status", "scan failed"),
            "excepted": len(result.get("excepted", [])), "detail": findings or result.get("error") or problems or ""}


def render(rows):
    clean = sum(r["status"] == "clean" for r in rows)
    lines = ["### Dependency audit, every app", "",
             (f"**{clean} of {len(rows)} locks clean** (excepted findings count as clean). "
              "The switch to fail mode needs every row clean 7 days in a row."), "",
             "| App | Channel | Version | Status | Excepted | Detail |", "|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['app']} | {r['channel']} | {r['version']} | {r['status']} | {r['excepted']} | "
                     f"{r['detail'].replace('|', '/')[:200]} |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sdk", required=True, help="a bdh-sdk checkout (builder/audit.py)")
    p.add_argument("--pip-audit", required=True, help="command that runs the pinned pip-audit")
    p.add_argument("--catalog", default=str(bc.CATALOG))
    args = p.parse_args(argv)
    catalog = bc.load_catalog(args.catalog)
    rows = []
    with tempfile.TemporaryDirectory() as work:
        lock = fetch_runtime_lock(work)
        rows.append(row("(runtime base)", "-", "main", audit(args.sdk, args.pip_audit, lock, "runtime",
                                                              policy.EXCEPTIONS, work) if lock else
                        {"status": "scan failed", "error": f"cannot read {RUNTIME_REPO}/{RUNTIME_LOCK}"}))
        for app_id, ch, entry in pick_entries(catalog):
            lock = fetch_release_lock(catalog["apps"][app_id]["repo"], entry["version"], work)
            result = (audit(args.sdk, args.pip_audit, lock, app_id, policy.EXCEPTIONS, work) if lock else
                      {"status": "scan failed", "error": "no bdh-lock.txt on the release"})
            rows.append(row(app_id, ch, entry["version"], result))
    md = render(rows)
    print(md)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
