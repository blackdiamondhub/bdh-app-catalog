#!/usr/bin/env python3
"""Daily dependency audit status for every app (audit-report.yml).

    python scripts/audit_report.py --sdk .sdk --pip-audit "venv/bin/python -m pip_audit" \
        --out audit-report [--budget 1200] [--scan-timeout 180] [--jobs 4]

For each app that isn't retired, audits the lock of its newest stable and
newest beta version (not yanked), plus the lock of every runtime base those
versions are built on, with bdh-sdk's builder/audit.py and this repo's
audit-exceptions.json, and writes one table. The switch from warn to fail
reads it: every row clean 7 days in a row.

Every lock audited is the one the catalogued image holds:

- an app's lock is its release's ``bdh-lock.txt`` only if its sha256 is the
  entry's ``lock_sha256`` (a release asset can be replaced after the build);
  otherwise it's copied out of the image by digest (scripts/lock_check.py).
  An entry without ``lock_sha256`` has no authenticated lock: not clean.
- a runtime base's lock is bdh-supervisor's runtime/requirements.txt at the
  commit that built that base digest (its ``sha-<commit>`` tag on GHCR),
  never main. A base that can't be traced to a commit is not clean.

A row is clean only if it would pass in fail mode (audit.py ``--mode fail``,
so a bad exception or an unusable scan is not clean); the report itself
never fails.

The run is bounded: ``--budget`` seconds overall, each lock fetch and scan
at most ``--scan-timeout`` (and never past the budget), ``--jobs`` at a
time. ``--out DIR`` gets ``audit-report.md`` and ``audit-report.json``
before the first scan (every row "not finished", which counts as a failed
scan) and again after each row, so a run that is cut off still leaves its
partial results.
"""
import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdhcatalog as bc  # noqa: E402
import lock_check  # noqa: E402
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


RUNTIME_PACKAGE = "/orgs/blackdiamondhub/packages/container/bdh-app-runtime/versions?per_page=100"
NOT_FINISHED = "scan failed (not finished)"


class Timeout(Exception):
    pass


def run_bounded(cmd, timeout, **kw):
    """subprocess.run with a hard timeout that also kills the command's
    children (audit.py runs pip-audit)."""
    if timeout <= 0:
        raise Timeout(f"no time left for {cmd[0]}")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True, **kw)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.communicate()
        raise Timeout(f"{Path(cmd[0]).name} took more than {timeout:.0f} s") from None
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def app_lock(repo, entry, dest, timeout, run=run_bounded, docker=None):
    """(path, problem): the lock the catalogued image holds, or why there is none."""
    want = entry.get("lock_sha256")
    if not want:
        return None, "no authenticated lock (the entry records no lock_sha256)"
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    asset = dest / "bdh-lock.txt"
    try:
        proc = run(["gh", "release", "download", f"v{entry['version']}", "-R", repo, "-p", "bdh-lock.txt",
                    "-D", str(dest), "--clobber"], timeout)
        if proc.returncode == 0 and asset.exists() and sha256_file(asset) == want:
            return asset, None
    except Timeout:
        pass
    # The release asset is missing or isn't the image's lock: read the image.
    asset.unlink(missing_ok=True)
    code, message = lock_check.check(entry, asset, run=docker or (lambda cmd, capture_output, text:
                                                                   run(cmd, timeout)))
    return (asset, None) if code == lock_check.OK else (None, message)


def runtime_commits(gh_api):
    """{base digest: commit} from the runtime package's ``sha-<commit>`` tags."""
    out = {}
    for page in gh_api(RUNTIME_PACKAGE):
        for v in page:
            tags = sorted(t for t in v.get("metadata", {}).get("container", {}).get("tags", [])
                          if t.startswith("sha-"))
            if tags:
                out[v["name"]] = tags[0][len("sha-"):]
    return out


def gh_api_pages(path, timeout=60):
    proc = run_bounded(["gh", "api", "--paginate", "--slurp", path], timeout)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip()[-300:])
    return json.loads(proc.stdout)


def runtime_lock(commit, dest, timeout, run=run_bounded):
    """(path, problem): runtime/requirements.txt at ``commit``."""
    proc = run(["gh", "api", "-H", "Accept: application/vnd.github.raw",
                f"repos/{RUNTIME_REPO}/contents/{RUNTIME_LOCK}?ref={commit}"], timeout)
    if proc.returncode:
        return None, f"cannot read {RUNTIME_REPO}/{RUNTIME_LOCK} at {commit[:12]}"
    path = Path(dest) / "requirements.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(proc.stdout)
    return path, None


def audit(sdk, pip_audit, lock, app, exceptions, work, timeout, run=run_bounded):
    """audit.py's result in fail mode (the report never fails on it)."""
    out = Path(work) / "result.json"
    out.unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"}
    try:
        run([sys.executable, str(Path(sdk) / "builder" / "audit.py"), "--lock", str(lock), "--app", app,
             "--mode", "fail", "--context", "build", "--exceptions", str(exceptions),
             "--pip-audit", pip_audit, "--json-out", str(out)], timeout, env=env)
    except Timeout as exc:
        return failed(f"scan timed out: {exc}")
    try:
        return json.loads(out.read_text())
    except (OSError, ValueError):
        return failed("audit.py wrote no result")


def failed(error):
    return {"status": "scan failed", "fail": True, "error": error, "findings": [], "excepted": [],
            "exception_problems": []}


def row(app, channel, version, result):
    findings = ", ".join(f"{f['package']} {f['version']} {f['id']}" for f in result.get("findings", []))
    problems = "; ".join(p["problem"] for p in result.get("exception_problems", []))
    status = result.get("status", "scan failed")
    # Clean means "would pass in fail mode": a clean scan with a bad exception isn't.
    if status == "clean" and result.get("fail", True):
        status = "bad exception" if problems else "scan failed"
    return {"app": app, "channel": channel, "version": version, "status": status,
            "excepted": len(result.get("excepted", [])), "detail": findings or result.get("error") or problems or ""}


def render(rows):
    clean = sum(r["status"] == "clean" for r in rows)
    lines = ["### Dependency audit, every app", "",
             (f"**{clean} of {len(rows)} locks clean** (clean = passes in fail mode; excepted findings count "
              "as clean). The switch to fail mode needs every row clean 7 days in a row."), "",
             "| App | Channel | Version | Status | Excepted | Detail |", "|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['app']} | {r['channel']} | {r['version']} | {r['status']} | {r['excepted']} | "
                     f"{r['detail'].replace('|', '/')[:200]} |")
    return "\n".join(lines) + "\n"


def plan(catalog, commits):
    """[(app, channel, version, job)]: job(work, timeout) -> (lock path, problem)."""
    jobs = []
    picked = pick_entries(catalog)
    for base in sorted({e.get("base") for _, _, e in picked if e.get("base")}):
        digest = bc.digest(base)
        channels = "/".join(sorted({ch for _, ch, e in picked if e.get("base") == base}))
        commit = commits.get(digest)
        if commit:
            jobs.append(("(runtime base)", channels, f"sha-{commit[:12]}",
                         lambda work, timeout, c=commit: runtime_lock(c, work, timeout)))
        else:
            jobs.append(("(runtime base)", channels, digest[7:19],
                         lambda work, timeout, d=digest: (None, f"base {d[:19]} has no sha-<commit> tag; "
                                                                "its lock can't be traced")))
    for app_id, ch, entry in picked:
        repo = catalog["apps"][app_id]["repo"]
        jobs.append((app_id, ch, entry["version"],
                     lambda work, timeout, r=repo, e=entry: app_lock(r, e, work, timeout)))
    return jobs


def run_report(jobs, scan, out_dir, budget, scan_timeout, workers, clock=time.monotonic):
    """Run ``scan(app, lock, work, timeout)`` for every job within ``budget``
    seconds, writing the report after each row. Returns the rows."""
    deadline = clock() + budget
    rows = [{"app": a, "channel": c, "version": v, "status": NOT_FINISHED, "excepted": 0, "detail": ""}
            for a, c, v, _ in jobs]
    lock = threading.Lock()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    def write():
        (out_dir / "audit-report.json").write_text(json.dumps(rows, indent=2) + "\n")
        (out_dir / "audit-report.md").write_text(render(rows))

    def one(i, work_root):
        app, ch, version, fetch = jobs[i]
        work = Path(work_root) / str(i)
        work.mkdir(parents=True, exist_ok=True)
        remaining = deadline - clock()
        if remaining <= 0:
            result = failed(f"not started: the {budget:.0f} s budget ran out")
        else:
            try:
                path, problem = fetch(work, min(scan_timeout, remaining))
            except Timeout as exc:
                path, problem = None, f"lock fetch timed out: {exc}"
            if path is None:
                result = failed(problem)
            else:
                remaining = deadline - clock()
                result = (scan(app if app != "(runtime base)" else "runtime", path, work, min(scan_timeout, remaining))
                          if remaining > 0 else failed(f"not scanned: the {budget:.0f} s budget ran out"))
        with lock:
            rows[i] = row(app, ch, version, result)
            write()

    with lock:
        write()
    with tempfile.TemporaryDirectory() as work_root, cf.ThreadPoolExecutor(max_workers=workers) as pool:
        for f in [pool.submit(one, i, work_root) for i in range(len(jobs))]:
            f.result()
    return rows


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sdk", required=True, help="a bdh-sdk checkout (builder/audit.py)")
    p.add_argument("--pip-audit", required=True, help="command that runs the pinned pip-audit")
    p.add_argument("--catalog", default=str(bc.CATALOG))
    p.add_argument("--out", default="audit-report", help="directory for audit-report.md and .json")
    p.add_argument("--budget", type=float, default=1200, help="seconds for the whole run")
    p.add_argument("--scan-timeout", type=float, default=180, help="seconds for one lock fetch or scan")
    p.add_argument("--jobs", type=int, default=4)
    args = p.parse_args(argv)
    catalog = bc.load_catalog(args.catalog)
    try:
        commits = runtime_commits(gh_api_pages)
    except (RuntimeError, Timeout, ValueError) as exc:
        print(f"::warning::cannot list the runtime image's tags ({exc}); runtime rows will not be clean")
        commits = {}

    def scan(app, lock, work, timeout):
        return audit(args.sdk, args.pip_audit, lock, app, policy.EXCEPTIONS, work, timeout)

    rows = run_report(plan(catalog, commits), scan, args.out, args.budget, args.scan_timeout, args.jobs)
    md = render(rows)
    print(md)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
