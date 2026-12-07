"""The audit and lock steps of build.yml and promote.yml, run as written.

Each test pulls a step's ``run:`` script out of the workflow and runs it in
bash with stub tools (docker, the pinned scanner, lock_check.py), so the
workflow paths are tested, not a copy of them.
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WF = ROOT / ".github" / "workflows"
HAS_BASH = shutil.which("bash") is not None

SCANNER = """#!/usr/bin/env bash
printf '%s\\n' "$@" > "$STUB_ARGS"
exit "${STUB_RC:-0}"
"""
# docker: create prints an id; cp copies $IMAGE_LOCK (if set) to the target;
# everything else succeeds.
DOCKER = """#!/usr/bin/env bash
echo "docker $*" >> "$DOCKER_LOG"
case "$1" in
  create) echo cid123 ;;
  cp) [ -n "${IMAGE_LOCK_SRC:-}" ] || exit 1; cp "$IMAGE_LOCK_SRC" "$3" ;;
  login) cat >/dev/null; exit "${LOGIN_RC:-0}" ;;
esac
exit 0
"""
LOCK_CHECK = """import os, sys
sys.exit(int(os.environ.get("LC_RC", "0")))
"""


def step(workflow, name):
    lines = (WF / workflow).read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == f"- name: {name}")
    step_indent = len(lines[start]) - len(lines[start].lstrip())
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].strip() and len(lines[i]) - len(lines[i].lstrip()) <= step_indent), len(lines))
    block = lines[start:end]
    run = next(i for i, line in enumerate(block) if line.strip() == "run: |")
    indent = len(block[run + 1]) - len(block[run + 1].lstrip())
    return "\n".join(line[indent:] for line in block[run + 1:]) + "\n"


def step_order(workflow):
    return [line.strip()[len("- name: "):] for line in (WF / workflow).read_text().splitlines()
            if line.strip().startswith("- name: ")]


@unittest.skipUnless(HAS_BASH, "needs bash")
class StepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.tmp / "scripts").mkdir()
        shutil.copy(ROOT / "scripts" / "audit_gate.sh", self.tmp / "scripts" / "audit_gate.sh")
        (self.tmp / "scripts" / "lock_check.py").write_text(LOCK_CHECK)
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        (bin_ / "docker").write_text(DOCKER)
        (bin_ / "docker").chmod(0o755)
        (self.tmp / "art").mkdir()
        (self.tmp / "art" / "bdh-lock.txt").write_text("idna==3.21 --hash=sha256:" + "ab" * 32 + "\n")
        self.args = self.tmp / "args"
        self.env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "APP": "weather", "VERSION": "2.3.0b1",
                    "AUDIT_MODE": "warn", "SDK_REF": "v0", "RUNNER_TEMP": str(self.tmp / "rt"),
                    "GITHUB_ENV": str(self.tmp / "github_env"), "GITHUB_ACTOR": "t", "GH_TOKEN": "x",
                    "DOCKER_LOG": str(self.tmp / "docker.log"), "STUB_ARGS": str(self.args)}
        (self.tmp / "rt").mkdir()

    def scanner(self):
        d = self.tmp / ".sdk" / "builder"
        d.mkdir(parents=True, exist_ok=True)
        (d / "audit.sh").write_text(SCANNER)

    def run_step(self, workflow, name, **env):
        p = subprocess.run(["bash", "-c", step(workflow, name)], check=False, cwd=self.tmp,
                           env={**self.env, **env}, capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

    def scanned(self):
        return self.args.read_text().split("\n")[:-1] if self.args.exists() else None

    # build.yml: Dependency audit

    def test_build_audit_warn_never_fails(self):
        self.scanner()
        for rc in (0, 1, 2, 3):
            with self.subTest(rc=rc):
                code, out = self.run_step("build.yml", "Dependency audit", STUB_RC=str(rc))
                self.assertEqual(code, 0, out)
                self.assertEqual(self.scanned(), ["art/bdh-lock.txt", "weather", "warn", "build"])

    def test_build_audit_fail_mode_fails_on_any_exit_and_a_missing_scanner(self):
        code, out = self.run_step("build.yml", "Dependency audit", AUDIT_MODE="fail")
        self.assertEqual(code, 1, out)
        self.assertIn("nothing can audit in fail mode", out)
        self.assertEqual(self.run_step("build.yml", "Dependency audit")[0], 0)
        self.scanner()
        for rc in (1, 3):
            with self.subTest(rc=rc):
                code, out = self.run_step("build.yml", "Dependency audit", AUDIT_MODE="fail", STUB_RC=str(rc))
                self.assertEqual(code, 1, out)
        self.assertEqual(self.run_step("build.yml", "Dependency audit", AUDIT_MODE="fail")[0], 0)

    # build.yml: Lock kept in the image (before Push)

    def test_a_matching_image_lock_is_recorded(self):
        code, out = self.run_step("build.yml", "Lock kept in the image",
                                  IMAGE_LOCK_SRC=str(self.tmp / "art" / "bdh-lock.txt"))
        self.assertEqual(code, 0, out)
        self.assertIn("IMAGE_LOCK=image-lock.txt", (self.tmp / "github_env").read_text())
        self.assertIn("docker rm -f cid123", (self.tmp / "docker.log").read_text())

    def test_a_different_image_lock_stops_the_build(self):
        other = self.tmp / "other.txt"
        other.write_text("idna==3.20 --hash=sha256:" + "cd" * 32 + "\n")
        for mode in ("warn", "fail"):
            with self.subTest(mode=mode):
                code, out = self.run_step("build.yml", "Lock kept in the image", AUDIT_MODE=mode,
                                          IMAGE_LOCK_SRC=str(other))
                self.assertEqual(code, 1, out)
                self.assertIn("not pushing", out)
                self.assertFalse((self.tmp / "github_env").exists())

    def test_no_image_lock_warns_in_warn_and_fails_in_fail(self):
        code, out = self.run_step("build.yml", "Lock kept in the image")
        self.assertEqual(code, 0, out)
        self.assertIn("no lock_sha256 recorded", out)
        code, out = self.run_step("build.yml", "Lock kept in the image", AUDIT_MODE="fail")
        self.assertEqual(code, 1, out)

    # promote.yml: Audit the candidate's own lock

    def test_promote_paths(self):
        step_name = "Audit the candidate's own lock"
        self.scanner()
        lock = str(self.tmp / "rt" / "bdh-lock.txt")
        cases = [  # (lock_check rc, scanner rc, mode, step exit, scanned)
            (0, 0, "warn", 0, True), (0, 1, "warn", 0, True), (0, 3, "warn", 0, True),
            (0, 0, "fail", 0, True), (0, 1, "fail", 1, True), (0, 3, "fail", 1, True),
            (3, 0, "warn", 0, False), (3, 0, "fail", 1, False),
            # 4: the check couldn't run (registry or Docker error): audit unavailable.
            (4, 0, "warn", 0, False), (4, 0, "fail", 1, False),
            (1, 0, "warn", 1, False), (1, 0, "fail", 1, False), (2, 0, "warn", 1, False),
        ]
        for lc, rc, mode, want, scanned in cases:
            with self.subTest(lock_check=lc, scanner=rc, mode=mode):
                self.args.unlink(missing_ok=True)
                code, out = self.run_step("promote.yml", step_name, LC_RC=str(lc), STUB_RC=str(rc), AUDIT_MODE=mode)
                self.assertEqual(code, want, out)
                self.assertEqual(self.scanned(), [lock, "weather", mode, "promote"] if scanned else None)
                if lc == 4 and mode == "warn":
                    self.assertIn("audit unavailable", out)

    def test_promote_a_failed_registry_login_is_not_fatal_in_warn_mode(self):
        self.scanner()
        step_name = "Audit the candidate's own lock"
        code, out = self.run_step("promote.yml", step_name, LOGIN_RC="1", LC_RC="4")
        self.assertEqual(code, 0, out)
        self.assertIn("docker login to ghcr.io failed", out)
        code, out = self.run_step("promote.yml", step_name, LOGIN_RC="1", LC_RC="4", AUDIT_MODE="fail")
        self.assertEqual(code, 1, out)


class WiringTests(unittest.TestCase):
    def test_build_audits_and_checks_the_lock_before_it_pushes(self):
        order = step_order("build.yml")
        push = order.index("Push")
        self.assertLess(order.index("Dependency audit"), push)
        self.assertLess(order.index("Lock kept in the image"), push)

    def test_promote_audits_before_it_opens_the_pr(self):
        order = step_order("promote.yml")
        self.assertLess(order.index("Audit the candidate's own lock"), order.index("Open the promotion PR"))

    def test_the_required_check_re_audits_promotions(self):
        # validate.yml's one job is the required check; the re-audit runs in it,
        # after the catalog is validated (and logged in to ghcr.io), on the base.
        order = step_order("validate.yml")
        self.assertLess(order.index("Base catalog"), order.index("Re-audit promotions"))
        self.assertLess(order.index("Validate catalog.json"), order.index("Re-audit promotions"))
        self.assertIn("docker login ghcr.io", step("validate.yml", "Validate catalog.json"))
        run = step("validate.yml", "Re-audit promotions")
        self.assertIn('python scripts/promotion_gate.py catalog.json --base "$RUNNER_TEMP/base.json" --sdk .sdk '
                      '--mode "$AUDIT_MODE"', run)
        text = (WF / "validate.yml").read_text()
        self.assertEqual(text.count("\n  validate:\n"), 1)
        self.assertIn("ref: v0", text)

    def test_one_audit_mode_everywhere(self):
        modes = {}
        for wf in ("build.yml", "promote.yml", "validate.yml"):
            lines = [l.strip() for l in (WF / wf).read_text().splitlines() if l.strip().startswith("AUDIT_MODE:")]
            self.assertEqual(len(lines), 1, wf)
            modes[wf] = lines[0].split(":", 1)[1].strip()
        self.assertEqual(len(set(modes.values())), 1, modes)

    def test_the_report_is_bounded_and_always_uploaded(self):
        text = (WF / "audit-report.yml").read_text()
        self.assertIn("timeout-minutes: 25", text)
        self.assertIn("--budget 1200", text)
        self.assertIn("packages: read", text)
        lines = text.splitlines()
        up = lines.index("      - name: Upload the report")
        self.assertIn("if: always()", lines[up + 1])

    def test_steps_run_under_errexit(self):
        for workflow, name in [("build.yml", "Dependency audit"), ("build.yml", "Lock kept in the image"),
                               ("promote.yml", "Audit the candidate's own lock"),
                               ("audit-report.yml", "Audit every app"),
                               ("validate.yml", "Re-audit promotions")]:
            with self.subTest(step=name):
                self.assertTrue(step(workflow, name).startswith("set -euo pipefail\n"))


if __name__ == "__main__":
    unittest.main()
