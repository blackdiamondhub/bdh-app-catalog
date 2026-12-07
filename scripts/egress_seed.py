"""Propose egress-baseline.json entries from what the hubs saw.

    python scripts/egress_seed.py --report mi=mi.json --report sp=sp.json \\
        [--app ID ...] [--empty ID ...] [--write] [--review review.md]

Each ``--report`` is one hub's ``connection_report`` result (the hub's
read-only MCP tool, or its handler run in the hub; ``days`` 7 or more). The
script never talks to a hub: collecting the reports is a separate, read-only
step, so this runs anywhere and its output depends only on its inputs.

Per catalog app it proposes the union, across the hubs, of the domains the app
connected to (outcome ok), on top of what the baseline already lists. It never
removes a listed domain and keeps an entry's note. A domain is held out, and
shown in the review instead, when:

- any of its rows had the asked-for name differ from the TLS name (mismatch);
- it is an address or a placeholder, not a name;
- it isn't in canonical form (egress_names.canonical_host).

An app gets no entry (it stays unseeded, so the hub pushes nothing for it)
when no hub could see it (``lan``: host networking bypasses the gateway), it
has no internet access (``none``), or no hub saw a connection, unless it is
named with ``--empty``: then it is seeded with what it has, possibly nothing,
and any domain it later uses is New.

It refuses reports that can't support a seed: reporting off, a window under
``--min-days``, or an app whose domain list was cut short by the tool's limit.
Without ``--write`` it changes nothing and prints the review. With it, it
rewrites egress-baseline.json in canonical form and checks it with policy.py.
"""
import argparse
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdhcatalog as bc  # noqa: E402
import egress_names  # noqa: E402
import policy  # noqa: E402

MAX_DOMAINS = 200  # schema/egress-baseline.schema.json
MAX_NOTE = 300
STALE_HOURS = 2


class SeedError(Exception):
    pass


def load_report(path):
    """The tool's result object; an MCP ``tools/call`` envelope is unwrapped."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("result", "structuredContent"):
        if isinstance(data, dict) and isinstance(data.get(key), dict) and "apps" not in data:
            data = data[key]
    if isinstance(data, dict) and "apps" not in data and isinstance(data.get("content"), list):
        texts = [c.get("text") for c in data["content"] if isinstance(c, dict) and c.get("type") == "text"]
        if len(texts) == 1:
            try:
                data = json.loads(texts[0])
            except ValueError:
                pass
    if not isinstance(data, dict) or not isinstance(data.get("apps"), list):
        raise SeedError(f"{path}: not a connection_report result")
    return data


def check_report(site, report, min_days, now):
    """(errors, warnings) about whether this hub's report can seed."""
    errors, warnings = [], []
    if report.get("reporting") != "on":
        errors.append(f"{site}: connection reports are {report.get('reporting')!r}, not on")
    days = report.get("days")
    if not isinstance(days, int) or days < min_days:
        errors.append(f"{site}: a {days}-day report; need at least {min_days}")
    last = report.get("last_report")
    if not last:
        errors.append(f"{site}: no report has arrived")
    else:
        age = now - dt.datetime.fromisoformat(last.replace("Z", "+00:00"))
        if age > dt.timedelta(hours=STALE_HOURS):
            warnings.append(f"{site}: the last report is {age.total_seconds() / 3600:.1f} h old")
    if report.get("name_lookup_check") not in ("ok", None):
        warnings.append(f"{site}: the name lookup check is {report.get('name_lookup_check')!r}")
    for app in report["apps"]:
        if app.get("visible") and app.get("domains_total", 0) > len(app.get("domains") or []):
            errors.append(f"{site}: {app['app']}: {app['domains_total']} domains, the report holds "
                          f"{len(app['domains'])}; ask for that app alone")
    return errors, warnings


def _held(row):
    d = row.get("domain")
    if not isinstance(d, str) or d in egress_names.SENTINELS:
        return "a placeholder, not a name"
    if egress_names.is_ip(d):
        return "an address, not a name"
    if egress_names.canonical_host(d) != d:
        return "not a canonical name"
    if row.get("mismatch_rows"):
        return "asked-for name and TLS name differed"
    if not row.get("connections"):
        return "no connections"
    return ""


def propose(reports, baseline, catalog, apps=None, empty=(), today=None):
    """(new baseline, review rows). ``reports`` is ``{site: report}``.

    Review rows, one per (app, domain) or per app without domains:
    ``{"app", "domain", "decision", "why", "sites": {site: row}}``.
    """
    today = today or dt.date.today()
    known = catalog.get("apps", {})
    wanted = set(apps) if apps else None
    seen = {}  # app -> {"networks": {site: net}, "visible": {site: bool}, "domains": {domain: {site: row}}}
    unknown = set()
    for site, report in sorted(reports.items()):
        for app in report["apps"]:
            app_id = app.get("app")
            if wanted is not None and app_id not in wanted:
                continue
            if app_id not in known:
                unknown.add(app_id)
                continue
            s = seen.setdefault(app_id, {"networks": {}, "visible": {}, "domains": {}})
            s["networks"][site] = app.get("network")
            s["visible"][site] = bool(app.get("visible"))
            for row in app.get("domains") or []:
                s["domains"].setdefault(row.get("domain"), {})[site] = row
    for app_id in empty:
        if app_id not in known:
            raise SeedError(f"--empty {app_id}: not an app in catalog.json")
        seen.setdefault(app_id, {"networks": {}, "visible": {}, "domains": {}})

    out = json.loads(json.dumps(baseline))
    review = []
    sites = sorted(reports)
    for app_id in sorted(unknown):
        review.append({"app": app_id, "domain": "", "decision": "skip", "why": "not an app in catalog.json",
                       "sites": {}})
    for app_id in sorted(seen):
        s = seen[app_id]
        listed = set((out["apps"].get(app_id) or {}).get("domains") or [])
        add, held = set(), []
        for domain in sorted(s["domains"], key=str):
            rows = s["domains"][domain]
            whys = {_held(r) for r in rows.values()} - {""}
            if domain in listed:
                review.append({"app": app_id, "domain": domain, "decision": "listed",
                               "why": "already in the baseline", "sites": rows})
            elif whys:
                held.append(domain)
                review.append({"app": app_id, "domain": str(domain), "decision": "held",
                               "why": "; ".join(sorted(whys)), "sites": rows})
            else:
                add.add(domain)
                review.append({"app": app_id, "domain": domain, "decision": "add", "why": "", "sites": rows})
        nets = set(s["networks"].values())
        if not add and app_id not in listed_apps(out) and app_id not in empty:
            if s["visible"] and not any(s["visible"].values()):
                why = "not visible (local network access bypasses the gateway)"
            elif nets == {"none"}:
                why = "no internet access"
            else:
                why = "no connections seen" + (" (some held)" if held else "")
            review.append({"app": app_id, "domain": "", "decision": "unseeded", "why": why, "sites": {}})
            continue
        domains = sorted(listed | add)
        if len(domains) > MAX_DOMAINS:
            raise SeedError(f"{app_id}: {len(domains)} domains, over the {MAX_DOMAINS} a baseline entry holds")
        entry = dict(out["apps"].get(app_id) or {})
        note = entry.get("note") or (f"Seeded {today.isoformat()} from {', '.join(sites)} connection reports "
                                     f"({min(r['days'] for r in reports.values())} days).")
        entry = {"domains": domains, "note": note[:MAX_NOTE]}
        out["apps"][app_id] = entry
        if not add and app_id in empty:
            review.append({"app": app_id, "domain": "", "decision": "empty",
                           "why": "seeded on request; every domain it uses is New", "sites": {}})
    out["apps"] = dict(sorted(out["apps"].items()))
    return out, review


def listed_apps(baseline):
    return set(baseline.get("apps") or {})


def _size(n):
    n = n or 0
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def render_review(reports, review, errors=(), warnings=()):
    sites = sorted(reports)
    lines = ["# Egress baseline seed: review", ""]
    for site in sites:
        r = reports[site]
        lines.append(f"- **{site}**: reporting {r.get('reporting')}, {r.get('days')} days, last report "
                     f"{r.get('last_report')}, name lookup check {r.get('name_lookup_check')}")
    for e in errors:
        lines.append(f"- ERROR: {e}")
    for w in warnings:
        lines.append(f"- warning: {w}")
    counts = {}
    for row in review:
        counts[row["decision"]] = counts.get(row["decision"], 0) + 1
    lines += ["", "Totals: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())), ""]
    head = "| app | domain | decision | " + " | ".join(f"{s} conns / sent / recv / last" for s in sites) + " | why |"
    lines += [head, "|" + "---|" * (4 + len(sites))]
    for row in review:
        cells = []
        for s in sites:
            r = row["sites"].get(s)
            cells.append(f"{r.get('connections', 0)} / {_size(r.get('sent_bytes'))} / "
                         f"{_size(r.get('received_bytes'))} / {(r.get('last_seen') or '')[:16]}" if r else "-")
        lines.append(f"| {row['app']} | {row['domain'] or '-'} | {row['decision']} | " + " | ".join(cells)
                     + f" | {row['why']} |")
    return "\n".join(lines) + "\n"


def main(argv=None, now=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--report", action="append", required=True, metavar="SITE=PATH",
                   help="a hub's connection_report result (repeat per hub)")
    p.add_argument("--app", action="append", help="only these apps (default: every app in the reports)")
    p.add_argument("--empty", action="append", default=[], help="seed this app even with no domains")
    p.add_argument("--min-days", type=int, default=7, help="the report window it needs (default 7)")
    p.add_argument("--catalog", default=str(bc.CATALOG))
    p.add_argument("--baseline", default=str(policy.BASELINE))
    p.add_argument("--review", help="write the review (markdown) here as well as printing it")
    p.add_argument("--write", action="store_true", help="rewrite --baseline with the proposal")
    args = p.parse_args(argv)
    now = now or dt.datetime.now(dt.timezone.utc)

    reports = {}
    for spec in args.report:
        site, sep, path = spec.partition("=")
        if not sep or not site or site in reports:
            p.error(f"--report {spec!r}: want a unique SITE=PATH")
        reports[site] = load_report(path)
    errors, warnings = [], []
    for site, report in sorted(reports.items()):
        e, w = check_report(site, report, args.min_days, now)
        errors += e
        warnings += w
    baseline, errs = policy.load(args.baseline)
    if errs:
        raise SeedError("; ".join(errs))
    catalog = bc.load_catalog(args.catalog)
    proposal, review = propose(reports, baseline, catalog, args.app, args.empty, now.date())
    errors += policy.check_baseline(proposal, catalog)
    text = render_review(reports, review, errors, warnings)
    sys.stdout.write(text)
    if args.review:
        Path(args.review).write_text(text, encoding="utf-8")
    if errors:
        return 1
    if args.write:
        Path(args.baseline).write_text(policy.render(proposal), encoding="utf-8")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SeedError as exc:
        print(f"egress_seed: {exc}", file=sys.stderr)
        sys.exit(2)
