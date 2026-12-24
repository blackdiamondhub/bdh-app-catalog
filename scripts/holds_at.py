#!/usr/bin/env python3
"""Write holds.json as it is at one commit (validate.yml).

    holds_at.py REF -o FILE

validate.py enforces holds from the PR's base, never its head, so the
workflow passes the PR's base SHA (``github.event.pull_request.base.sha``),
or the commit before a push. ``REF`` must be a commit in this clone: a
missing commit is an error, never "no holds". A commit that predates
holds.json holds nothing (writes ``{}``).
"""
import argparse
import subprocess
import sys


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def holds_at(ref, cwd=None):
    """holds.json's text at ``ref``; ``"{}\\n"`` if the commit has none."""
    if not ref or git("cat-file", "-e", f"{ref}^{{commit}}", cwd=cwd).returncode != 0:
        raise SystemExit(f"holds_at: {ref!r} is not a commit in this clone")
    shown = git("show", f"{ref}:holds.json", cwd=cwd)
    if shown.returncode != 0:
        if git("cat-file", "-e", f"{ref}:holds.json", cwd=cwd).returncode == 0:
            raise SystemExit(f"holds_at: cannot read holds.json at {ref}")
        return "{}\n"
    return shown.stdout


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("ref")
    p.add_argument("-o", "--output", required=True)
    p.add_argument("-C", dest="cwd", default=None, help="the repo (default: the current directory)")
    args = p.parse_args(argv)
    text = holds_at(args.ref, args.cwd)
    with open(args.output, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    print(f"holds.json at {args.ref[:12]}: {'none' if text.strip() == '{}' else 'present'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
