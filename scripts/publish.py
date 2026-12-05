#!/usr/bin/env python3
"""Publish the builder's catalog changes from run-owned branches (build.yml).

    publish.py publish --plan plan.json --entries DIR --run-id N --attempt N [--handoff]
        One group at a time (each new version, then one group per rebuild
        base): fetch main, check every item against it (builder.item_state),
        commit the group onto main on ``builder/<group>-r<run>-a<attempt>``,
        open its PR, arm squash auto-merge and wait for the merge. When main
        moves under a waiting PR (BEHIND/DIRTY), the group is regenerated on
        the new main and pushed with a lease. After the merge every item must
        be on main as built. Anything else fails loudly: a conflict (main no
        longer holds what was planned, e.g. a concurrent promotion), an item
        set that would change, a failed check, a PR closed by someone else, a
        rejected lease, or the wait budget running out. The budget covers the
        whole run: once it is spent no group starts (they are reported as
        unfinished) and every poll is bounded by the time left. Items already
        on main exactly as built are skipped. --handoff (no CATALOG_PR_TOKEN)
        pushes the branch with ``Builder-Handoff: manual`` for a human to open.

    publish.py cleanup --run-id N --attempt N
        Close this attempt's open PRs (auto-merge disarmed first) and delete
        its branches, except manual handoffs. build.yml runs it with
        ``if: always()``.

    publish.py reconcile [--run-id N]
        Before planning: close the PRs and delete the bare ``builder/*``
        branches of runs that have finished. Ownership: a run-owned name
        (``-r<run>-a<attempt>``) whose head commit has exactly one matching
        Builder-Run trailer, or for legacy names a single "Built by
        .../actions/runs/<id>" line. Manual handoffs, branches of active runs
        and branches with no, an ambiguous or a contradicting owner are left
        alone (logged).

Closing never deletes a branch by itself: the PR is closed, GitHub must
report it closed, and only then is the branch deleted with a lease against
the SHA that was checked, so a branch that moved in between is kept.

Branch names never repeat between runs or attempts, a run never adopts
another run's PR and never force-pushes over a branch it did not write
(--force-with-lease), so concurrent or overlapping runs can't drop each
other's entries. The commit trailers (Builder-Run, Builder-Item) let
validate.py check that the PR changes exactly its own items; they are a
consistency check, not authentication.
"""
import argparse
import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdhcatalog as bc  # noqa: E402
import builder  # noqa: E402
import validate  # noqa: E402

PREFIX = "builder/"
OWNED = re.compile(r"^builder/(?P<group>.+)-r(?P<run>\d+)-a(?P<attempt>\d+)$")
BUILT_BY = re.compile(r"/actions/runs/(\d+)")
RUN_TRAILER = re.compile(r"^Builder-Run:(.*)$", re.M)
RUN_VALUE = re.compile(r"(\d+)-a(\d+)")
GONE = ("CLOSED", "MERGED")
HANDOFF = "Builder-Handoff: manual"
ACTIVE = {"queued", "in_progress", "waiting", "pending", "requested"}
FAILED_CHECKS = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
BOT = ("bdh-builder[bot]", "41898282+github-actions[bot]@users.noreply.github.com")


class PublishError(Exception):
    pass


class Budget:
    """Seconds left until a fixed deadline, recomputed on every call (pass a
    call as each command's timeout). Raises PublishError once used up."""

    def __init__(self, seconds, clock=time.monotonic, what="budget"):
        self.seconds, self.clock, self.what = seconds, clock, what
        self.deadline = clock() + seconds

    def __call__(self):
        left = self.deadline - self.clock()
        if left <= 0:
            raise PublishError(f"{self.what} budget ({self.seconds:.0f}s) used up; "
                               "the rest is left for the next reconcile")
        return left


def branch_name(group, run_id, attempt):
    return f"{PREFIX}{group}-r{run_id}-a{attempt}"


def owner(branch, message="", pr_body=""):
    """(run_id, attempt or None) owning a builder branch, or None when it is
    missing or ambiguous. A run-owned name needs exactly one raw Builder-Run
    trailer in its head commit ``message`` (identical duplicates count as
    ambiguous), naming the same run and attempt; a legacy name needs no
    trailer and exactly one "Built by .../actions/runs/<id>" across the
    message and ``pr_body``. The PR body never supplies a trailer."""
    lines = [s.strip() for s in RUN_TRAILER.findall(message or "")]
    if len(lines) > 1:
        return None
    m = OWNED.match(branch)
    if m:
        suffix = (int(m["run"]), int(m["attempt"]))
        v = RUN_VALUE.fullmatch(lines[0]) if lines else None
        return suffix if v and (int(v[1]), int(v[2])) == suffix else None
    if lines:
        return None
    runs = set(BUILT_BY.findall(f"{message or ''}\n{pr_body or ''}"))
    if len(runs) == 1:
        return int(runs.pop()), None
    return None


def trailers(run_id, attempt, built, handoff=False):
    lines = [f"Builder-Run: {run_id}-a{attempt}"]
    for b in built:
        e = b["entry"]
        image = bc.digest(e["image"])
        if b["reason"] == "rebuild":
            lines.append(f"Builder-Item: rebuild {b['app_id']}@{e['version']} image={image} "
                         f"base={bc.digest(e['base'])}")
        else:
            lines.append(f"Builder-Item: new {b['app_id']}@{e['version']} image={image}")
    if handoff:
        lines.append(HANDOFF)
    return "\n".join(lines)


# --- adapters (tests replace them) -------------------------------------------

class Git:
    """git in the checkout, against ``origin``."""

    def __init__(self, cwd="."):
        self.cwd = str(cwd)

    def _run(self, *args, check=True, env=None, timeout=None):
        try:
            r = subprocess.run(["git", "-c", f"user.name={BOT[0]}", "-c", f"user.email={BOT[1]}", *args],
                               cwd=self.cwd, capture_output=True, text=True, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise PublishError(f"git {' '.join(args[:2])}: no answer within {timeout:.0f}s") from None
        if check and r.returncode:
            raise PublishError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
        return r

    def fetch_main(self, timeout=None):
        self._run("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main", timeout=timeout)
        return self._run("rev-parse", "refs/remotes/origin/main").stdout.strip()

    def catalog(self, sha):
        return json.loads(self._run("show", f"{sha}:catalog.json").stdout)

    def commit(self, parent, catalog, message):
        self._run("checkout", "-q", "-f", "--detach", parent)
        bc.dump_catalog(catalog, Path(self.cwd) / "catalog.json")
        r = subprocess.run(["git", "-c", f"user.name={BOT[0]}", "-c", f"user.email={BOT[1]}",
                            "commit", "-q", "-a", "-F", "-"], cwd=self.cwd, input=message,
                           capture_output=True, text=True)
        if r.returncode:
            raise PublishError(f"git commit: {(r.stderr or r.stdout).strip()}")
        return self._run("rev-parse", "HEAD").stdout.strip()

    def push(self, branch, sha, expect, timeout=None):
        """Push ``sha`` to ``branch`` only if it is at ``expect`` (None: absent)."""
        r = self._run("push", "-q", f"--force-with-lease=refs/heads/{branch}:{expect or ''}",
                      "origin", f"{sha}:refs/heads/{branch}", check=False, timeout=timeout)
        return r.returncode == 0

    def delete(self, branch, expect, timeout=60):
        r = self._run("push", "-q", f"--force-with-lease=refs/heads/{branch}:{expect}",
                      "origin", f":refs/heads/{branch}", check=False, timeout=timeout)
        return r.returncode == 0

    def builder_refs(self, timeout=None):
        out = self._run("ls-remote", "--heads", "origin", f"refs/heads/{PREFIX}*", timeout=timeout).stdout
        refs = {}
        for line in out.splitlines():
            sha, ref = line.split("\t")
            refs[ref.removeprefix("refs/heads/")] = sha
        return refs

    def message(self, sha, timeout=60):
        self._run("fetch", "-q", "origin", sha, check=False, timeout=timeout)
        r = self._run("log", "-1", "--format=%B", sha, check=False)
        return r.stdout if r.returncode == 0 else ""


class GitHub:
    """gh in the checkout's repo."""

    def _gh(self, *args, check=True, timeout=None):
        try:
            r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise PublishError(f"gh {' '.join(args[:3])}: no answer within {timeout:.0f}s") from None
        if check and r.returncode:
            raise PublishError(f"gh {' '.join(args[:3])}: {(r.stderr or r.stdout).strip()}")
        return r

    def pr_create(self, branch, title, body, timeout=None):
        url = self._gh("pr", "create", "--head", branch, "--base", "main", "--title", title,
                       "--body", body, timeout=timeout).stdout.strip().splitlines()[-1]
        return int(url.rstrip("/").rsplit("/", 1)[1]), url

    def pr_arm(self, number, timeout=None):
        # --delete-branch here only acts when GitHub merges the PR.
        self._gh("pr", "merge", str(number), "--squash", "--auto", "--delete-branch", timeout=timeout)

    def pr_view(self, number, timeout=None):
        return json.loads(self._gh("pr", "view", str(number), "--json",
                                   "state,mergeStateStatus,autoMergeRequest,statusCheckRollup,headRefOid",
                                   timeout=timeout).stdout)

    def pr_close(self, number, left=None):
        """Disarm and close, leaving the branch (the caller deletes it by
        lease). Returns the state GitHub reports afterwards."""
        left = left or Budget(180, what="close")
        # The time left is recomputed for each command; PublishError once it is used up.
        self._gh("pr", "merge", str(number), "--disable-auto", check=False, timeout=left())
        self._gh("pr", "close", str(number), check=False, timeout=left())
        r = self._gh("pr", "view", str(number), "--json", "state", check=False, timeout=left())
        try:
            return json.loads(r.stdout)["state"]
        except (ValueError, KeyError):
            return "UNKNOWN"

    def open_builder_prs(self, timeout=None):
        out = self._gh("pr", "list", "--state", "open", "--limit", "200", "--json",
                       "number,headRefName,headRefOid,body,isCrossRepository", timeout=timeout).stdout
        return [p for p in json.loads(out)
                if p["headRefName"].startswith(PREFIX) and not p.get("isCrossRepository")]

    def run(self, run_id, timeout=60):
        r = self._gh("api", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}", check=False, timeout=timeout)
        if r.returncode:
            return None
        data = json.loads(r.stdout)
        return {"status": data["status"], "attempt": data["run_attempt"]}


# --- publish -----------------------------------------------------------------

def load_groups(plan_items, built):
    """[(group, [built item + its plan item])], new versions first, then one
    group per rebuild base. Raises when a built entry wasn't planned."""
    by_key = {(i["repo"].split("/", 1)[1], i["tag"]): i for i in plan_items}
    news, rebuilds = [], {}
    for b in built:
        key = (b["app"]["repo"].split("/", 1)[1], f"v{b['entry']['version']}")
        planned = by_key.get(key)
        if planned is None:
            raise PublishError(f"{b['app_id']} {b['entry']['version']}: built but not in the plan")
        b = {**b, "reason": planned["reason"], "planned": planned}
        if planned["reason"] == "new":
            news.append([b])
        else:
            rebuilds.setdefault(b["entry"]["base"], []).append(b)
    groups = news + [sorted(g, key=lambda b: b["app_id"]) for _, g in sorted(rebuilds.items())]
    return groups


def generate(main_catalog, group):
    """(catalog, states) for ``group`` applied to ``main_catalog``."""
    states = {}
    for b in group:
        states[b["app_id"], b["entry"]["version"]] = builder.item_state(main_catalog, b, b["planned"])
    catalog = copy.deepcopy(main_catalog)
    ready = [b for b in group if states[b["app_id"], b["entry"]["version"]][0] == builder.READY]
    rebuilds, news = builder.apply(catalog, ready) if ready else ([], [])
    return catalog, states, (rebuilds, news)


def check_local(base, catalog, branch, message):
    """validate.py on the generated tree before pushing it."""
    with tempfile.TemporaryDirectory() as tmp:
        b, c, m = Path(tmp, "base.json"), Path(tmp, "catalog.json"), Path(tmp, "msg.txt")
        bc.dump_catalog(base, b)
        bc.dump_catalog(catalog, c)
        m.write_text(message, encoding="utf-8")
        if validate.main([str(c), "--base", str(b), "--pr", "--head-ref", branch, "--head-message", str(m)]):
            raise PublishError(f"{branch}: the generated catalog does not validate (see above)")


def failed_checks(view):
    bad = []
    for c in view.get("statusCheckRollup") or []:
        result = (c.get("conclusion") or c.get("state") or "").upper()
        if result in FAILED_CHECKS:
            bad.append(f"{c.get('name') or c.get('context')}={result}")
    return bad


class Publisher:
    def __init__(self, git, gh, run_id, attempt, handoff=False, budget=1800, sleep=time.sleep,
                 clock=time.monotonic, log=print, server="", repo=""):
        self.git, self.gh = git, gh
        self.run_id, self.attempt, self.handoff = run_id, attempt, handoff
        self.budget, self.sleep, self.clock, self.log = budget, sleep, clock, log
        self.run_url = f"{server}/{repo}/actions/runs/{run_id}"
        self.compare = f"{server}/{repo}/compare/main..."
        self.summary = []

    def _state_or_fail(self, states, branch):
        conflicts = [r for s, r in states.values() if s == builder.CONFLICT]
        if conflicts:
            raise PublishError(f"{branch}: main no longer holds what was planned: " + "; ".join(conflicts))

    def _tree(self, main, group, branch):
        cat = self.git.catalog(main)
        catalog, states, (rebuilds, news) = generate(cat, group)
        self._state_or_fail(states, branch)
        return cat, catalog, states, rebuilds, news

    def publish_group(self, group):
        ids = [f"{b['app_id']}@{b['entry']['version']}" for b in group]
        main = self.git.fetch_main(timeout=self._left())
        base_cat = self.git.catalog(main)
        catalog, states, (rebuilds, news) = generate(base_cat, group)
        if all(s == builder.EXACT for s, _ in states.values()):
            self.log(f"skip {', '.join(ids)}: already on main as built")
            self.summary.append(f"- {', '.join(ids)}: already on main")
            return "exact"
        self._state_or_fail(states, ", ".join(ids))
        out = builder.outputs(base_cat, catalog, group, rebuilds, news)
        branch = branch_name(out["group"], self.run_id, self.attempt)
        done = [r for s, r in states.values() if s == builder.EXACT]
        if done:
            raise PublishError(f"{branch}: part of the group is already on main ({'; '.join(done)}); "
                               "re-run build.yml for the rest")
        title = out["title"]
        message = (f"{title}\n\nBuilt by {self.run_url}\n\n"
                   f"{trailers(self.run_id, self.attempt, group, self.handoff)}\n")
        check_local(base_cat, catalog, branch, message)
        head = self.git.commit(main, catalog, message)
        # Every remote mutation checks the budget first and is bounded by what is left.
        if not self.git.push(branch, head, None, timeout=self._left()):
            raise PublishError(f"{branch}: already exists; a run never reuses a branch")
        if self.handoff:
            self.log(f"::warning::no CATALOG_PR_TOKEN: open the PR for {branch} by hand")
            self.summary.append(f"- [{title}]({self.compare}{branch}?expand=1) (manual handoff: open the PR by hand)")
            return "handoff"
        body = f"Built by {self.run_url} (smoke reports in the run summary)."
        if out["note"]:
            body += f" Name: {out['note']}"
        try:
            number, url = self.gh.pr_create(branch, title, body, timeout=self._left())
        except PublishError:
            # Deleting the head branch also closes a PR the timed-out call may have opened.
            self.git.delete(branch, head)
            raise
        self.log(f"{branch}: opened {url}")
        self.summary.append(f"- [{title}]({url})")
        self.head = head
        try:
            self.gh.pr_arm(number, timeout=self._left())
            self._wait(group, branch, number, url, main, head, message)
        except PublishError:
            self._abandon(branch, number, url)
            raise
        return "merged"

    def _abandon(self, branch, number, url):
        """Close our PR and, only once GitHub says it is closed, delete the
        branch by lease against our last push. Its own small budget, since
        the run's may be spent; what it can't do is left for cleanup."""
        left = Budget(180, self.clock, what="close")
        try:
            state = self.gh.pr_close(number, left=left)
            if state not in GONE:
                self.log(f"::warning::{url}: still {state} after closing; {branch} left for the next reconcile")
                return
            if not self.git.delete(branch, self.head, timeout=left()):
                self.log(f"{branch}: not deleted (moved or already gone)")
        except PublishError as exc:
            self.log(f"::warning::{url}: {exc}")

    def _left(self):
        left = self.deadline - self.clock()
        if left <= 0:
            raise PublishError(f"the run's {self.budget // 60} min budget is spent")
        return left

    def _wait(self, group, branch, number, url, pushed_on, head, message):
        delay = 15
        ours = {head}
        while True:
            try:
                self.sleep(min(delay, self._left()))
                delay = min(delay * 2, 60)
                view = self.gh.pr_view(number, timeout=self._left())
            except PublishError as exc:
                raise PublishError(f"{url}: not merged: {exc}") from None
            if view["state"] == "MERGED":
                main = self.git.fetch_main(timeout=max(self.deadline - self.clock(), 30))
                cat = self.git.catalog(main)
                missing = [r for s, r in (builder.item_state(cat, b, b["planned"]) for b in group)
                           if s != builder.EXACT]
                if missing:
                    raise PublishError(f"{url} merged but main does not hold the result: " + "; ".join(missing))
                self.log(f"{url}: merged; {len(group)} item(s) on main")
                return
            if view["state"] == "CLOSED":
                raise PublishError(f"{url}: closed by someone else")
            # The PR's head may lag our last push for a moment; anything else is someone else's push.
            if view.get("headRefOid") and view["headRefOid"] not in ours:
                raise PublishError(f"{url}: someone else pushed to {branch}")
            if view.get("headRefOid") != head:
                continue
            bad = failed_checks(view)
            if bad:
                raise PublishError(f"{url}: checks failed: {', '.join(bad)}")
            if view.get("mergeStateStatus") in ("BEHIND", "DIRTY"):
                main = self.git.fetch_main(timeout=self._left())
                if main == pushed_on:
                    continue
                base_cat, catalog, states, _, _ = self._tree(main, group, branch)
                if any(s != builder.READY for s, _ in states.values()):
                    raise PublishError(f"{branch}: the item set would change on the new main: "
                                       + "; ".join(r for s, r in states.values() if s != builder.READY))
                check_local(base_cat, catalog, branch, message)
                new_head = self.git.commit(main, catalog, message)
                if not self.git.push(branch, new_head, head, timeout=self._left()):
                    raise PublishError(f"{branch}: lease rejected; someone else moved the branch")
                self.log(f"{branch}: regenerated on {main[:12]}")
                head, pushed_on = new_head, main
                self.head = head
                ours.add(head)
                self.gh.pr_arm(number, timeout=self._left())
                delay = 15
            elif not view.get("autoMergeRequest"):
                self.gh.pr_arm(number, timeout=self._left())

    def publish(self, groups):
        # One budget for the whole run (the job's timeout-minutes is a little longer). Once it
        # is spent no group starts; those left are reported as unfinished.
        self.deadline = self.clock() + self.budget
        failures = []
        for group in groups:
            ids = ", ".join(f"{b['app_id']}@{b['entry']['version']}" for b in group)
            if self.clock() >= self.deadline:
                why = f"unfinished {ids}: not started, the run's {self.budget // 60} min budget is spent"
                self.log(f"::error::{why}")
                self.summary.append(f"- UNFINISHED {ids}: not started (budget spent); re-run build.yml")
                failures.append(why)
                continue
            try:
                self.publish_group(group)
            except PublishError as exc:
                self.log(f"::error::{exc}")
                self.summary.append(f"- FAILED {ids}: {exc}")
                failures.append(str(exc))
        return failures


# --- cleanup and reconcile ---------------------------------------------------

def _close(git, gh, branch, sha, pr, log, why, left=None):
    """Close ``pr`` and delete ``branch`` by lease against ``sha``. True only
    when both are done (or weren't there). ``left`` (a Budget) bounds each
    command and raises PublishError once it is used up."""
    left = left or Budget(180, what="close")
    if pr is not None and sha is not None and pr.get("headRefOid") not in (None, sha):
        log(f"keep {branch}: PR #{pr['number']} head and the branch differ (moving)")
        return False
    if pr is not None:
        log(f"close #{pr['number']} ({branch}): {why}")
        state = gh.pr_close(pr["number"], left=left)
        if state not in GONE:
            log(f"::warning::#{pr['number']} ({branch}): still {state} after closing; branch left")
            return False
    if sha is not None and not git.delete(branch, sha, timeout=left()):
        log(f"{branch}: not deleted (moved since it was listed, or already gone)")
        return False
    return True


def cleanup(git, gh, run_id, attempt, log=print, budget=300, clock=time.monotonic):
    """This attempt's leftovers, within its own ``budget`` (seconds), apart
    from the publish budget. The time left is recomputed before every
    command; once it is used up the rest is left for the next run's
    reconcile."""
    left = Budget(budget, clock, what="cleanup")

    try:
        refs = git.builder_refs(timeout=left())
        prs = {p["headRefName"]: p for p in gh.open_builder_prs(timeout=left())}
        for branch in sorted(set(refs) | set(prs)):
            m = OWNED.match(branch)
            if not m or (int(m["run"]), int(m["attempt"])) != (run_id, attempt):
                continue
            sha = refs.get(branch)
            message = git.message(sha or prs[branch]["headRefOid"], timeout=left())
            if HANDOFF in message:
                log(f"keep {branch}: manual handoff")
                continue
            if owner(branch, message) != (run_id, attempt):
                log(f"keep {branch}: its Builder-Run trailer does not name this attempt")
                continue
            _close(git, gh, branch, sha, prs.get(branch), log, "this attempt is ending", left=left)
    except PublishError as exc:
        log(f"::warning::{exc}")
        return False
    return True


def reconcile(git, gh, current_run=None, log=print):
    """Returns the branches closed or deleted."""
    refs = git.builder_refs()
    prs = {p["headRefName"]: p for p in gh.open_builder_prs()}
    closed = []
    runs = {}
    for branch in sorted(set(refs) | set(prs)):
        sha = refs.get(branch)
        pr = prs.get(branch)
        message = git.message(sha or pr["headRefOid"])
        if HANDOFF in message:
            log(f"keep {branch}: manual handoff")
            continue
        who = owner(branch, message, (pr or {}).get("body") or "")
        if who is None:
            log(f"keep {branch}: no single owning run")
            continue
        run_id, attempt = who
        if run_id == current_run:
            log(f"keep {branch}: this run")
            continue
        if run_id not in runs:
            runs[run_id] = gh.run(run_id)
        info = runs[run_id]
        if info is None:
            log(f"keep {branch}: run {run_id} not found")
            continue
        active = info["status"] in ACTIVE and (attempt is None or info["attempt"] == attempt)
        if active:
            log(f"keep {branch}: run {run_id} is {info['status']}")
            continue
        try:
            done = _close(git, gh, branch, sha, pr, log, f"run {run_id} attempt {attempt or '?'} has finished")
        except PublishError as exc:
            log(f"::warning::{branch}: {exc}")
            continue
        if done:
            closed.append(branch)
    return closed


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pu = sub.add_parser("publish")
    pu.add_argument("--plan", required=True)
    pu.add_argument("--entries", required=True)
    pu.add_argument("--run-id", type=int, required=True)
    pu.add_argument("--attempt", type=int, required=True)
    pu.add_argument("--handoff", action="store_true", help="no PR token: push for a human to open the PR")
    pu.add_argument("--budget", type=int, default=1800, help="seconds to wait for this run's PRs, in all")
    cl = sub.add_parser("cleanup")
    cl.add_argument("--run-id", type=int, required=True)
    cl.add_argument("--attempt", type=int, required=True)
    cl.add_argument("--budget", type=int, default=300, help="seconds for cleanup, apart from the publish budget")
    rc = sub.add_parser("reconcile")
    rc.add_argument("--run-id", type=int)
    args = p.parse_args(argv)
    git, gh = Git(), GitHub()
    if args.cmd == "cleanup":
        cleanup(git, gh, args.run_id, args.attempt, budget=args.budget)
        return 0
    if args.cmd == "reconcile":
        reconcile(git, gh, args.run_id)
        return 0
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    built = [json.loads(f.read_text(encoding="utf-8")) for f in sorted(Path(args.entries).glob("*.json"))
             if f.name.startswith(("new-", "rebuild-"))]
    groups = load_groups(plan["include"], built)
    done = {(b["app"]["repo"].split("/", 1)[1], f"v{b['entry']['version']}") for b in built}
    pub = Publisher(git, gh, args.run_id, args.attempt, args.handoff, args.budget,
                    server=os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
                    repo=os.environ.get("GITHUB_REPOSITORY", bc.CATALOG_REPO))
    failures = pub.publish(groups)
    unbuilt = [f"{i['app']} {i['tag']}" for i in plan["include"]
               if (i["repo"].split("/", 1)[1], i["tag"]) not in done]
    if unbuilt:
        pub.summary.append(f"- not built (see the build jobs): {', '.join(unbuilt)}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### Catalog\n" + "\n".join(pub.summary) + "\n")
    print("\n".join(pub.summary))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
