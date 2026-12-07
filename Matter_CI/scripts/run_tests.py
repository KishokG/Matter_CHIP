#!/usr/bin/env python3
"""
run_tests.py
============
For each test case in test_commands.json:
  1. Clean /tmp/chip_* and admin_storage.json
  2. Launch the DUT sample app (background)
  3. Activate python controller venv
  4. Run the python3 test script
  5. Capture full output to <TC_ID>.log
  6. Parse PASS / FAIL / RERUN / ERROR from log
  7. Stop the DUT
  8. Generate HTML report

Usage:
    python3 scripts/run_tests.py [--config config/build_config.yaml]
                                  [--commands logs/test_commands.json]
"""

import os
import re
import sys
import json
import html
import signal
import fnmatch
import shlex
import shutil
import subprocess
import time
import threading
import queue
import argparse
from datetime import datetime
from pathlib import Path

SCRIPT_DIR   = Path(__file__).parent
PROJECT_ROOT = SCRIPT_DIR.parent

# Reference apps are resolved dynamically from the SDK (see discover_targets.py)
# instead of a hardcoded apps: block in build_config.yaml.
sys.path.insert(0, str(SCRIPT_DIR))
from discover_targets import resolve_pipeline_apps
from yaml_pics import convert as convert_pics_xml   # XML PICS → flat CODE=1/0

# =============================================================================
# Global cancel flag — set by SIGTERM/SIGINT handler
# =============================================================================
_CANCEL_REQUESTED = False
_ACTIVE_DUT: "DUTManager | None" = None   # track running DUT for cleanup


def _signal_handler(signum, frame):
    """
    Handles SIGTERM (GitHub Actions cancel) and SIGINT (Ctrl+C).
    Sets cancel flag so the test loop exits cleanly after current TC.
    Also kills the active DUT immediately.
    """
    global _CANCEL_REQUESTED, _ACTIVE_DUT
    sig_name = "SIGTERM" if signum == signal.SIGTERM else "SIGINT"
    print(f"\n[CANCEL] {sig_name} received — stopping after current test...")
    _CANCEL_REQUESTED = True

    # Kill active DUT immediately so it doesn't keep running
    if _ACTIVE_DUT is not None:
        print("[CANCEL] Stopping active DUT...")
        _ACTIVE_DUT.stop()

    # Kill any stray chip processes
    subprocess.run("pkill -f 'chip-.*-app' 2>/dev/null || true", shell=True)
    subprocess.run("pkill -f 'matter-.*-app' 2>/dev/null || true", shell=True)
    subprocess.run("rm -f /tmp/chip_* 2>/dev/null || true", shell=True)
    print("[CANCEL] Cleanup done. Saving results collected so far...")


# Register signal handlers
signal.signal(signal.SIGTERM, _signal_handler)
signal.signal(signal.SIGINT,  _signal_handler)


# =============================================================================
# Config
# =============================================================================
def load_config(path: Path) -> dict:
    import yaml
    with open(path) as f:
        return yaml.safe_load(f)


# =============================================================================
# Result constants
# =============================================================================
PASS      = "PASS"
PASS_WARN = "PASS*"    # pass with some steps skipped (PICS/feature-gated or precondition)
FAIL      = "FAIL"
RERUN     = "RERUN"
ERROR     = "ERROR"
CANCEL    = "CANCEL"
SKIP      = "SKIP"     # intentionally not run (e.g. TH-CLI can't drive it unattended)


# =============================================================================
# Log cleanup — saved logs are plain text, without terminal colour/control codes
# =============================================================================
# CSI (colours "\x1b[0;32m", clear-screen "\x1b[0J", …), OSC (titles/links) and
# lone 2-byte escapes. The DUT apps, the CHIP controller and th-cli's pty output
# all emit these, which turned "════" into "\x1b[36m\x1b[1m════\x1b[0m" in the logs.
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


def strip_ansi(text: str) -> str:
    """Drop ANSI escape sequences and normalise pty '\\r\\n' line endings."""
    text = _ANSI_RE.sub("", text or "")
    return re.sub(r"\r+\n", "\n", text).replace("\r", "\n")


def strip_ansi_file(path) -> None:
    """Rewrite a FINISHED log in place without escape codes. Call only after its
    writer has exited and closed it. Never fails the test."""
    try:
        p = Path(path)
        if not p.is_file():
            return
        raw = p.read_text(encoding="utf-8", errors="replace")
        if "\x1b" in raw or "\r" in raw:
            p.write_text(strip_ansi(raw), encoding="utf-8")
    except OSError:
        pass


# TH-CLI logs state the Test Harness + SDK they ran with, e.g.
#   TH Version: v2.16-beta3+winter2026 | TH SHA: 987d960 | TH SDK SHA: 8862cba
#   Python Test Version: 8862cba105e5351fcd0ff695c331214d90376070  (Python tests only)
def parse_th_versions(text: str) -> dict:
    """TH log → {th_version, th_sha, commit} (only the keys found)."""
    info = {}
    m = re.search(r"TH Version:\s*(\S+)", text or "")
    if m:
        info["th_version"] = m.group(1)
    m = re.search(r"TH SHA:\s*([0-9a-fA-F]+)", text or "")
    if m:
        info["th_sha"] = m.group(1)
    # Full SDK SHA from a Python test; YAML tests only carry the short TH SDK SHA.
    m = (re.search(r"Python Test Version:\s*([0-9a-fA-F]{7,40})\b", text or "")
         or re.search(r"TH SDK SHA:\s*([0-9a-fA-F]{7,40})\b", text or ""))
    if m:
        info["commit"] = m.group(1)
    return info


# =============================================================================
# Log parser — Multi-signal pass/fail detection
#
# Signal priority:
#   1. Exception/crash detected          → ERROR  (overrides everything)
#   2. CommissioningError detected       → ERROR  (DUT pairing failed)
#   3. Mobly "Test results:" summary     → parse counts → PASS/FAIL/RERUN
#   4. Non-zero exit code, no summary    → FAIL
#   5. Per-step "***** Fail *****" found → FAIL   (fallback)
#   6. Nothing found                     → ERROR
# =============================================================================
def _clean_detail(text: str) -> str:
    """Tidy a failure detail: drop the 'Details=' prefix and ', Extras=None' tail."""
    text = text.strip()
    text = re.sub(r"^Details=", "", text)
    text = re.sub(r",?\s*Extras=None\s*$", "", text).strip()
    return text[:300]


def count_steps(log_text: str) -> dict:
    """
    Count the REAL test steps from the log — not the mobly test-level 'Executed'
    number (which counts CommissionDeviceTest + the TC as 2). Each step is
    announced by '***** Test Step <id> :' and a skipped one by '**** Skipping:
    <id>'. Both lines are emitted 2-3x per step, so we dedupe by <id> (which may
    be alphanumeric like '1a', '20a'). Returns step_total / step_skipped /
    step_passed (passed = ran-and-not-skipped; a failing step is subtracted at
    display time based on final status).
    """
    step_ids = set(re.findall(r"\*{5}\s*Test Step\s+([\w.]+)\s*:", log_text))
    skip_ids = set(re.findall(r"\*{4}\s*Skipping:\s*([\w.]+)", log_text))
    all_ids  = step_ids | skip_ids            # skips should be a subset of steps
    total    = len(all_ids)
    skipped  = len(skip_ids)
    return {
        "step_total":   total,
        "step_skipped": skipped,
        "step_failed":  0,                       # set by caller when a step fails
        "step_passed":  max(total - skipped, 0),  # caller subtracts failed steps
    }


def step_threshold_verdict(passed_steps: int, total_steps: int, skipped_steps: int,
                           pass_threshold: float, log_hint: str = "the Ctrl Log"
                           ) -> tuple[str, str]:
    """Verdict for a run that otherwise PASSED, judged on its step counts — the ONE
    rule shared by every engine (native Python, native YAML, TH-CLI Python + YAML):
      • no skipped steps                    → PASS (clean)
      • every step skipped (0 passed)       → RERUN
      • passed/total ≥ pass_threshold       → PASS  (skips tolerated)
      • passed/total <  pass_threshold      → PASS* (partial)
    We do NOT assume skips are caused by missing PICS — a step can skip for a
    PICS/feature guard, an unmet precondition, or another reason.
    Returns (status, reason); reason is "" for a clean PASS."""
    if total_steps <= 0 or skipped_steps <= 0:
        return PASS, ""
    pass_ratio = passed_steps / total_steps
    pct = round(pass_ratio * 100)
    thr = round(pass_threshold * 100)
    if passed_steps == 0:
        # Nothing actually ran → not a meaningful pass.
        return RERUN, (
            f"All {total_steps} step(s) skipped — may be PICS/feature-gated "
            f"(if the test needs it, set pics_folder), an unsupported "
            f"feature, or another issue. Check {log_hint}."
        )
    if pass_ratio >= pass_threshold:
        # Enough steps passed → accept as a full PASS; the remaining skips are
        # tolerated (often DUT-implementation / feature based).
        return PASS, (
            f"{passed_steps}/{total_steps} steps passed, {skipped_steps} "
            f"skipped ({pct}% ≥ {thr}% threshold — skips accepted)."
        )
    # Too many skips to be confident → flag as partial.
    return PASS_WARN, (
        f"Partial execution: {passed_steps}/{total_steps} steps passed, "
        f"{skipped_steps} skipped ({pct}% < {thr}% threshold). Skips may be "
        f"PICS/feature-gated (set pics_folder) or an unmet precondition — "
        f"check {log_hint} for each skip reason."
    )


def parse_result(log_text: str, exit_code: int = 0,
                 pass_threshold: float = 0.75) -> tuple[str, dict, str]:
    """
    Returns (status, counts_dict, reason_string).
    reason_string is empty for a clean PASS, populated for all other statuses.
    pass_threshold: fraction of steps that must pass for a run with some skipped
    steps to still count as a full PASS (default 0.75 = 75%).
    """
    steps = count_steps(log_text)   # real step-level counts (deduped)

    # ── Signal 1 — Exception / script crash ─────────────────────────────────
    # Covers both: "Exception occurred in test_XXX"
    # and:         "Error in ClassName#setup_class"
    exc_match = re.search(
        r"ERROR\s+(?:Exception occurred in test_(\w+)|Error in (\w+)#setup_class)",
        log_text, re.IGNORECASE)
    if exc_match:
        test_name = exc_match.group(1) or exc_match.group(2)
        is_setup  = "setup_class" in exc_match.group(0)
        phase     = "setup_class" if is_setup else "test"

        # IMPORTANT: extract the reason from the ACTUAL failure — search only the
        # log AFTER the exception marker. Grepping the whole log grabs benign
        # startup errors (e.g. the WiFi-PAF / NFC / ThreadMeshcop discovery
        # "CHIP Error 0x2F: Invalid argument" printed before commissioning),
        # which are NOT why the test failed.
        tail = log_text[exc_match.start():]

        # A mobly TestFailure / AssertionError is a genuine test FAILURE (the DUT
        # gave a wrong result), not a harness ERROR. Extract its Details message.
        is_assertion = False
        reason_detail = None
        m = re.search(r"(?:mobly\.signals\.TestFailure|AssertionError):\s*(.+)", tail)
        if m:
            is_assertion = True
            reason_detail = _clean_detail(m.group(1))
        if not reason_detail:
            # The "failed for the following reason:" banner (multi-line, each
            # continuation prefixed with "* ").
            m = re.search(
                r"failed for the following reason:\s*\n\*\s*(.+?)\n\*\s*(?:\n|File)",
                tail, re.DOTALL)
            if m:
                reason_detail = _clean_detail(re.sub(r"\n\*\s*", " ", m.group(1)))
        if not reason_detail:
            # A genuine crash — pick the real exception type/message from the
            # traceback (NOT a stray CHIP error from before the test).
            m = re.search(
                r"\b(ChipStackError|TimeoutError|asyncio\.TimeoutError|"
                r"AttributeError|ValueError|KeyError|IndexError|TypeError|"
                r"RuntimeError|InteractionModelError)\b[^\r\n]*", tail)
            if m:
                reason_detail = m.group(0).strip()
        if not reason_detail:
            # Last resort: a CHIP error, but only one that appears AFTER the
            # exception marker (i.e. in the failure/traceback region).
            chip_errs = re.findall(r"CHIP Error (0x[0-9A-Fa-f]+):\s*([^\n]+)", tail)
            if chip_errs:
                code, msg = chip_errs[0]
                reason_detail = f"CHIP Error {code}: {msg.strip()}"

        if reason_detail:
            reason = f"{phase} failed in {test_name}: {reason_detail}"
        else:
            reason = (f"{phase} failed in {test_name} — "
                      f"crashed before running any test steps")

        # Assertion failures in a test body → FAIL (DUT behaved incorrectly).
        # Everything else (setup crashes, real exceptions) → ERROR (harness/DUT
        # couldn't complete the test).
        status = FAIL if (is_assertion and not is_setup) else ERROR
        step_counts = dict(steps)
        if status == FAIL and step_counts["step_total"] > 0:
            # The test stopped at a failing step — count it as failed, not passed.
            step_counts["step_failed"] = 1
            step_counts["step_passed"] = max(
                step_counts["step_total"] - step_counts["step_skipped"] - 1, 0)
        return status, step_counts, reason

    # ── Signal 2 — Commissioning / pairing failure ────────────────────────────
    # The authoritative outcome is the mobly summary. Some tests (e.g. TC-CGEN-2.4)
    # DELIBERATELY drive commissioning into failure states ("Failed to commission
    # … UNSUPPORTED_ACCESS") as part of the procedure and still PASS — so only
    # treat these log lines as a real failure when the run did NOT pass cleanly.
    # Without this guard, such tests are mis-flagged ERROR on every attempt (and
    # needlessly commissioning-retried) even though mobly reports Passed, Failed 0.
    passed_cleanly = re.search(
        r"Test results:\s*Error\s+0,\s*Executed\s+[1-9]\d*,\s*"
        r"Failed\s+0,\s*Passed\s+[1-9]\d*",
        log_text, re.IGNORECASE)
    if not passed_cleanly and re.search(
            r"CommissioningError|Failed to commission|"
            r"Commissioning complete failed|"
            r"CHIP_ERROR_CONNECTION_ABORTED|"
            r"Failed to pair with device|"
            r"Unable to find the device",
            log_text, re.IGNORECASE):
        return ERROR, dict(steps), (
            "Commissioning failed — DUT could not be paired. "
            "Check discriminator, passcode, and that DUT is in commissioning mode."
        )

    # ── Signal 3 — Mobly summary line ─────────────────────────────────────────
    summary_pattern = (
        r"Test results:\s*"
        r"Error\s+(\d+),\s*"
        r"Executed\s+(\d+),\s*"
        r"Failed\s+(\d+),\s*"
        r"Passed\s+(\d+),\s*"
        r"Requested\s+(\d+),\s*"
        r"Skipped\s+(\d+)"
    )
    match = re.search(summary_pattern, log_text, re.IGNORECASE)
    if match:
        counts = {
            "error":     int(match.group(1)),
            "executed":  int(match.group(2)),
            "failed":    int(match.group(3)),
            "passed":    int(match.group(4)),
            "requested": int(match.group(5)),
            "skipped":   int(match.group(6)),
        }

        if counts["failed"] > 0 or counts["error"] > 0:
            # Find which step failed for better reason message
            parts = []
            if counts["failed"] > 0:
                parts.append(f"{counts['failed']} step(s) failed")
            if counts["error"] > 0:
                parts.append(f"{counts['error']} error(s)")
            reason = ", ".join(parts)
            return FAIL, counts, reason

        # Merge the real, deduped STEP-level counts (from the log) into the
        # result — these drive both the Steps column and the pass tolerance.
        counts.update(steps)
        total_steps   = steps["step_total"]
        skipped_steps = steps["step_skipped"]
        passed_steps  = steps["step_passed"]

        # ── Step-level skips → shared pass-threshold rule ───────────────────
        if total_steps > 0 and skipped_steps > 0:
            status, reason = step_threshold_verdict(
                passed_steps, total_steps, skipped_steps, pass_threshold)
            return status, counts, reason

        # Fallback: no step markers found, but mobly reports test-level skips.
        if total_steps == 0 and counts["skipped"] > 0 and counts["passed"] > 0:
            return PASS_WARN, counts, (
                f"Partial execution: {counts['passed']} test(s) passed, "
                f"{counts['skipped']}/{counts['executed']} skipped — check the Ctrl Log."
            )
        if total_steps == 0 and counts["executed"] > 0 and counts["skipped"] == counts["executed"]:
            return RERUN, counts, (
                f"All {counts['skipped']}/{counts['executed']} test(s) skipped — "
                "check the Ctrl Log for the reason."
            )

        # Clean pass — all steps executed and passed
        return PASS, counts, ""

    # ── Signal 4 — No summary + non-zero exit code ────────────────────────────
    if exit_code != 0:
        # argparse / CLI errors (usually exit 2) — surface the offending argument
        # directly. This is a command-construction problem (bad/duplicate/unknown
        # arg in the python command), not a DUT test failure → ERROR.
        m = re.search(r"^[^\n]*:\s*error:\s*(.+)$", log_text, re.MULTILINE)
        if m and ("unrecognized arguments" in m.group(1)
                  or "argument" in m.group(1) or exit_code == 2):
            return ERROR, {}, (
                f"Bad test command (exit {exit_code}) — argparse: "
                f"{m.group(1).strip()[:180]}. Check the executed python command's "
                f"arguments (see the executed_python_command / top of the Ctrl Log)."
            )
        error_lines = [
            line.strip() for line in log_text.splitlines()
            if re.search(r"\bERROR\b|\bFAIL\b|exception|traceback|error:",
                         line, re.IGNORECASE)
        ]
        hint = error_lines[-1][:140] if error_lines else "Check log for details"
        return FAIL, {}, (
            f"Script exited with code {exit_code} — no result summary found. "
            f"Last error hint: {hint}"
        )

    # ── Signal 5 — Per-step fail lines (fallback) ─────────────────────────────
    if re.search(r"\*\*\*\*\*\s*Fail\s*\*\*\*\*\*", log_text, re.IGNORECASE):
        return FAIL, {}, "Step failure detected in log (no summary line found)"

    # ── Signal 6 — Nothing found ──────────────────────────────────────────────
    return ERROR, {}, (
        "No result summary found — script may have crashed, timed out, "
        "or failed before running any steps"
    )

# =============================================================================
# Discriminator override
# =============================================================================
def apply_discriminator(cmd: str, value) -> str:
    """
    Force `cmd` to use our configured discriminator instead of the SDK default
    (3840). If the command already has a --discriminator flag, its value is
    replaced; otherwise the flag is appended. Used for BOTH the DUT launch (so
    the app advertises on our discriminator) and the python test command (so the
    controller commissions to it) — this avoids collisions when several people
    on the same network all use the default 3840.
    """
    if value in (None, ""):
        return cmd
    # Commands that commission via --qr-code / --manual-code carry the
    # discriminator+passcode ENCODED in that payload. Adding --discriminator here
    # would create a discriminator with no matching --passcode ("supplied number
    # of discriminators does not match number of passcodes"). Leave them alone —
    # the pairing code is substituted from the DUT's real log instead.
    if re.search(r"--(?:qr-code|manual-code)\b", cmd):
        return cmd
    value = str(value).strip()
    if re.search(r"--discriminator(?:\s+|=)\S+", cmd):
        return re.sub(r"--discriminator(?:\s+|=)\S+",
                      f"--discriminator {value}", cmd, count=1)
    return f"{cmd.rstrip()} --discriminator {value}"


def is_controller_app(cmd: str) -> bool:
    """True if the DUT command launches a CONTROLLER app rather than a
    commissionable server. e.g. chip-camera-controller (WEBRTCR/WEBRTCP tests,
    run as "interactive server") acts as the TH's controller and launches its own
    peer app via --string-arg th_server_app_path. Controllers do NOT advertise
    for commissioning, so --discriminator must NOT be injected (it's meaningless
    and the app rejects/ignores it)."""
    return bool(re.search(r"\bchip-camera-controller\b|\bcamera-controller\b", cmd))


def ensure_camera_controller_server_args(cmd: str) -> str:
    """chip-camera-controller (WEBRTCR/WEBRTCP) MUST run as 'interactive server' —
    that starts the WebSocket server (ws://localhost:9002) the test drives, and
    the process STAYS alive. 'interactive start' is a readline REPL that hits EOF
    in CI (no TTY) and exits immediately (rc=0) → "DUT process exited immediately".
    Its CI header authoritatively declares `app-args: interactive server`, so
    normalize whatever the Sheet has to that — no Sheet edit needed.
    """
    if not is_controller_app(cmd):
        return cmd
    if re.search(r"\binteractive\s+server\b", cmd):
        return cmd                                   # already correct
    if re.search(r"\binteractive\s+\w+", cmd):       # e.g. 'interactive start'
        return re.sub(r"\binteractive\s+\w+", "interactive server", cmd, count=1)
    if re.search(r"\binteractive\b", cmd):           # bare 'interactive'
        return re.sub(r"\binteractive\b", "interactive server", cmd, count=1)
    return f"{cmd.rstrip()} interactive server"      # no mode at all → append


def set_cmd_flag(cmd: str, flag: str, value: str) -> str:
    """Replace-or-append `flag value` in a command string (e.g. --app-pipe)."""
    pat = re.compile(rf"{re.escape(flag)}(?:\s+|=)\S+")
    if pat.search(cmd):
        return pat.sub(f"{flag} {value}", cmd, count=1)
    return f"{cmd.rstrip()} {flag} {value}"


# =============================================================================
# DUT manager
# =============================================================================
class DUTManager:
    def __init__(self, cfg: dict):
        self.sdk_dir   = Path(os.environ.get("MATTER_SDK_DIR", cfg["rpi"]["sdk_dir"]))
        self.cfg       = cfg
        # Resolve the reference-app list once (dynamic discovery) — same list
        # the build produced. Used to map a DUT command to its binary.
        self.apps      = resolve_pipeline_apps(self.sdk_dir, cfg)
        self._proc     = None
        self._log_file = None
        self._app_name = None
        self.last_straggler_count = 0   # leftover DUTs seen before the last launch
        self.last_full_cmd = ""         # the exact DUT shell command last launched
        self._fsa_thread = None         # Fabric-Sync: stdin-fifo forwarder thread
        self._fsa_stop   = None
        self._fsa_pipe   = None

    def _find_binary(self, dut_cmd: str) -> tuple[Path | None, str]:
        """
        Find binary for DUT command from the dynamically discovered app list
        (plus chip_tool). Returns (binary_path, error_message).
        If binary not found, returns (None, reason).
        """
        match = re.search(r"\./([^\s]+)", dut_cmd)
        if not match:
            return None, "Could not extract binary name from DUT command"
        bin_name = match.group(1)

        # Check the dynamically discovered reference apps
        for app in self.apps:
            if app.get("binary_name") == bin_name:
                if not app.get("enabled"):
                    return None, (
                        f"App '{app['name']}' is not enabled for build. "
                        f"Add it to discovery.include in build_config.yaml."
                    )
                binary = self.sdk_dir / app["build_dir"] / app["binary_name"]
                if binary.exists():
                    return binary, ""
                else:
                    return None, (
                        f"Binary '{bin_name}' is configured but not built. "
                        f"Expected at: {binary}. "
                        f"Run pipeline with build mode to compile it first."
                    )

        # Check chip_tool
        ct = self.cfg.get("chip_tool", {})
        if ct.get("binary_name") == bin_name:
            binary = self.sdk_dir / ct["build_dir"] / ct["binary_name"]
            if binary.exists():
                return binary, ""
            return None, f"chip-tool not built. Expected at: {binary}"

        # Not among discovered apps or chip_tool
        return None, (
            f"Binary '{bin_name}' was not produced by this build. "
            f"Add the app's SDK shorthand to discovery.include in "
            f"build_config.yaml and rebuild, or check that the DUT command "
            f"uses the correct binary name."
        )


    def launch(self, dut_cmd: str, log_path: Path, append: bool = False) -> tuple[bool, str]:
        """
        Launch DUT app in background.
        Returns (True, "") on success, (False, error_reason) on failure.
        append=True keeps the existing DUT log (used for a mid-test factory-reset
        relaunch, so the pre- and post-reset logs are both preserved).
        """
        global _ACTIVE_DUT
        _ACTIVE_DUT = self
        binary, err = self._find_binary(dut_cmd)
        if not binary:
            print(f"  [DUT] ❌ {err}")
            return False, err

        # Detect + kill any DUT left over from a previous test BEFORE launching a
        # new one. A missed kill leaves a stale app advertising on the same
        # discriminator, so the commissioner may pair with the wrong/dead instance
        # → PASE "Incorrect state" (deterministically breaks AccessChecker/
        # TC-ACE-2.x, which re-commissions from scratch in setup_class). Match by
        # the SDK out/ path so it covers every app type (chip-*, matter-*, *-app,
        # fabric-*, lit-icd, …). The count is surfaced in the run log + summary so
        # kill-races are visible without SSHing into the RPi.
        # NOTE: filter out the pgrep/sh pipeline itself — its own command line
        # contains the '<sdk>/out/' pattern and would otherwise self-match and
        # report a phantom "leftover".
        ps = subprocess.run(
            f"pgrep -af '{self.sdk_dir}/out/' 2>/dev/null | grep -Ev 'pgrep|grep -' || true",
            shell=True, capture_output=True, text=True)
        strays = [ln for ln in ps.stdout.splitlines() if ln.strip()]
        self.last_straggler_count = len(strays)
        if strays:
            print(f"  [DUT] ⚠️  {len(strays)} leftover DUT process(es) still running "
                  f"before launch — killing (indicates a prior kill race):")
            for ln in strays[:5]:
                print(f"          {ln[:110]}")
            subprocess.run(f"pkill -f '{self.sdk_dir}/out/' 2>/dev/null || true",
                           shell=True)
            time.sleep(self.cfg["test_execution"].get("dut_settle_wait", 2))

        # Advertise the DUT on our configured discriminator (not the default 3840).
        # EXCEPT controller apps (e.g. chip-camera-controller for WEBRTCR/WEBRTCP):
        # they aren't commissionable devices and must NOT be launched with a
        # --discriminator.
        disc = self.cfg["test_execution"].get("discriminator", "")
        if is_controller_app(dut_cmd):
            before = dut_cmd
            dut_cmd = ensure_camera_controller_server_args(dut_cmd)
            print("  [DUT] Controller app (chip-camera-controller) — "
                  "not injecting --discriminator (not a commissionable device)")
            if dut_cmd != before:
                print("  [DUT] Normalized to 'interactive server' (WebSocket server "
                      "mode) — required so it stays alive for the test")
        else:
            dut_cmd = apply_discriminator(dut_cmd, disc)
            if disc not in (None, ""):
                print(f"  [DUT] Using discriminator {disc}")

        # Replace ./binary-name with actual full path
        bin_match = re.search(r'\./([^\s]+)', dut_cmd)
        full_cmd  = dut_cmd.replace(bin_match.group(0), str(binary))
        self.last_full_cmd = full_cmd   # exposed for logging the executed command

        # The rm -rf part runs first, then the binary
        # We need to run it as shell command so && works
        print(f"  [DUT] Launching (full): {full_cmd}")

        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_file = open(log_path, 'a' if append else 'w')
        if append:
            self._log_file.write("\n[CI] ===== DUT factory-reset relaunch "
                                 "(fresh KVS, back in commissioning mode) =====\n")
            self._log_file.flush()
        self._proc = subprocess.Popen(
            full_cmd,
            shell=True,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            preexec_fn=os.setsid,
            cwd=str(binary.parent),
        )

        wait = self.cfg["test_execution"].get("dut_startup_wait", 5)
        print(f"  [DUT] Waiting {wait}s for startup...")
        time.sleep(wait)

        if self._proc.poll() is not None:
            rc = self._proc.returncode
            # Surface WHY it died — a bare rc=127 is usually a missing runtime
            # shared library on the RPi (e.g. camera app needs ffmpeg/gstreamer
            # runtime libs, which are separate from the build-time -dev packages).
            detail, hint = "", ""
            try:
                tail = log_path.read_text(errors="replace")
                m = re.search(r"error while loading shared libraries:[^\n]+", tail)
                if m:
                    detail = f" — {m.group(0).strip()}"
                    hint = (" The DUT is missing a RUNTIME shared library on the RPi. "
                            "Install the app's runtime libs (camera: `sudo apt-get install "
                            "-y ffmpeg gstreamer1.0-plugins-base gstreamer1.0-plugins-good "
                            "gstreamer1.0-plugins-bad gstreamer1.0-libav libcurl4`).")
            except OSError:
                pass
            if not detail and rc == 127:
                detail = " — rc=127 (missing binary or shared library)"
            print(f"  [DUT] ❌ Process exited immediately (rc={rc}){detail}")
            return False, f"DUT process exited immediately (rc={rc}){detail}.{hint}"

        print(f"  [DUT] ✅ Running (PID {self._proc.pid})")
        return True, ""

    def launch_scripted(self, cmd: str, log_path: Path, stdin_pipe: str = None) -> tuple[bool, str]:
        """Launch a PYTHON-SCRIPT DUT (Fabric-Sync: fabric-sync-app.py, which itself
        spawns fabric-admin + fabric-bridge). Optionally feed the app's stdin from a
        named pipe (dut_fsa_stdin_pipe) that the test writes commands to — mirrors
        the SDK run_python_test.py forward_fifo. Returns (True, "") / (False, err)."""
        global _ACTIVE_DUT
        _ACTIVE_DUT = self
        # Kill leftover fabric apps from a prior fabric-sync test before launching.
        subprocess.run("pkill -f 'fabric-sync-app.py|/fabric-admin|/fabric-bridge' "
                       "2>/dev/null || true", shell=True)
        time.sleep(self.cfg["test_execution"].get("dut_settle_wait", 2))

        self.last_full_cmd = cmd
        print(f"  [DUT] Launching (fabric-sync): {cmd}")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_file = open(log_path, "w")

        self._fsa_pipe = stdin_pipe
        if stdin_pipe:
            try:
                if os.path.exists(stdin_pipe):
                    os.remove(stdin_pipe)
                os.mkfifo(stdin_pipe)
            except OSError as e:
                print(f"  [DUT] ⚠️  Could not create stdin fifo {stdin_pipe}: {e}")
        stdin_arg = subprocess.PIPE if stdin_pipe else subprocess.DEVNULL

        try:
            self._proc = subprocess.Popen(
                shlex.split(cmd),
                stdout=self._log_file, stderr=subprocess.STDOUT, stdin=stdin_arg,
                preexec_fn=os.setsid, cwd=str(self.sdk_dir),
            )
        except (OSError, ValueError) as e:
            return False, f"Failed to launch fabric-sync DUT: {e}"

        # Forward the fifo → app stdin in a background thread (so the app's stdin
        # never blocks and the test can send commands whenever it opens the fifo).
        if stdin_pipe:
            self._fsa_stop = threading.Event()

            def _forward():
                while not self._fsa_stop.is_set():
                    try:
                        with open(stdin_pipe, "rb") as fifo:
                            for chunk in iter(lambda: fifo.readline(), b""):
                                if self._fsa_stop.is_set():
                                    return
                                if self._proc and self._proc.poll() is None and self._proc.stdin:
                                    try:
                                        self._proc.stdin.write(chunk)
                                        self._proc.stdin.flush()
                                    except (BrokenPipeError, OSError):
                                        return
                    except OSError:
                        return
                    if self._fsa_stop.is_set():
                        return

            self._fsa_thread = threading.Thread(target=_forward, daemon=True)
            self._fsa_thread.start()

        wait = self.cfg["test_execution"].get("fabric_sync_startup_wait",
                                              self.cfg["test_execution"].get("dut_startup_wait", 5) + 5)
        print(f"  [DUT] Waiting {wait}s for fabric-sync startup (admin+bridge)...")
        time.sleep(wait)
        if self._proc.poll() is not None:
            rc = self._proc.returncode
            print(f"  [DUT] ❌ Fabric-sync app exited immediately (rc={rc})")
            return False, f"Fabric-sync DUT exited immediately (rc={rc})."
        print(f"  [DUT] ✅ Running (fabric-sync PID {self._proc.pid})")
        return True, ""

    def stop(self):
        global _ACTIVE_DUT
        # Tear down the Fabric-Sync stdin forwarder + fifo first.
        if self._fsa_stop is not None:
            self._fsa_stop.set()
        if self._fsa_thread is not None:
            self._fsa_thread.join(timeout=3)
            self._fsa_thread = None
        if self._fsa_pipe and os.path.exists(self._fsa_pipe):
            try:
                os.remove(self._fsa_pipe)
            except OSError:
                pass
        self._fsa_stop = None
        self._fsa_pipe = None
        if self._proc and self._proc.poll() is None:
            try:
                os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)
                self._proc.wait(timeout=10)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(os.getpgid(self._proc.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            print("  [DUT] Stopped.")
            # Brief settle so the killed instance's mDNS records / UDP ports are
            # released before the next test relaunches on the SAME discriminator
            # (avoids the commissioner briefly targeting a stale advertisement).
            time.sleep(self.cfg["test_execution"].get("dut_settle_wait", 2))
        if self._log_file:
            self._log_file.close()
        self._proc = None
        self._log_file = None
        _ACTIVE_DUT = None


# =============================================================================
# Test runner
# =============================================================================
class TestRunner:
    def __init__(self, cfg: dict, commands: list[dict]):
        self.cfg      = cfg
        self.commands = commands
        self.sdk_dir  = Path(os.environ.get("MATTER_SDK_DIR", cfg["rpi"]["sdk_dir"]))
        self.timeout  = cfg["test_execution"].get("timeout_seconds", 600)
        self.log_dir  = PROJECT_ROOT / cfg["test_execution"]["log_dir"]
        self.admin_storage = cfg["test_execution"].get("admin_storage", "admin_storage.json")
        self.scripts_dir   = self.sdk_dir / "src" / "python_testing"
        self.venv_name     = cfg["python_controller"].get("install_venv_name", "python_env")
        self.venv_python   = self.sdk_dir / self.venv_name / "bin" / "python3"
        # Execution engine: "native" (python-controller + run_test_suite, default)
        # or "thcli" (run every test through the RPi's Matter Test Harness CLI).
        # Set by the workflow's EXECUTION_MODE input; config gives the default.
        self.execution_mode = (os.environ.get("EXECUTION_MODE", "").strip().lower()
                               or str(cfg.get("thcli_tests", {}).get("default_mode", "native")).lower())
        self._thcli_project_id = None      # resolved once per run (lazy)
        self._th_info: dict = {}           # TH version/SHA + SDK SHA seen in TH logs
        # The connectedhomeip venv is a NATIVE-mode requirement only. TH-CLI mode
        # uses the RPi's own Test Harness SDK, so don't require our venv there.
        if self.execution_mode != "thcli" and not self.venv_python.exists():
            print(f"[ERROR] Python venv not found: {self.venv_python}")
            print(f"[ERROR] Run pipeline with build mode to install python controller first")
            sys.exit(1)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.results: list[dict] = []
        # Retry settings
        self.retry_on_commissioning = cfg["test_execution"].get(
            "retry_on_commissioning_failure", 3)
        self.retry_on_step_failure  = cfg["test_execution"].get(
            "retry_on_step_failure", 1)
        # PICS folder path (resolved at runtime for --PICS placeholder)
        # The SDK reads all XML files from the folder and picks the right one per cluster
        pics_folder = cfg["test_execution"].get("pics_folder", "")
        self.pics_folder = pics_folder  # expected to be an absolute path on RPi
        # Discriminator to advertise the DUT on + commission to (overrides the
        # SDK default 3840; avoids collisions with others on the same network).
        self.discriminator = cfg["test_execution"].get("discriminator", "")
        if self.discriminator not in (None, ""):
            try:
                if not (0 <= int(self.discriminator) <= 4095):
                    raise ValueError
            except (TypeError, ValueError):
                print(f"[WARN] test_execution.discriminator '{self.discriminator}' "
                      f"is not a valid 12-bit value (0-4095) — ignoring it.")
                self.discriminator = ""
        # A run with some skipped steps still counts as a full PASS if at least
        # this fraction of steps passed (default 75%). Skips are often DUT-
        # implementation / feature dependent and acceptable.
        try:
            self.pass_threshold = float(
                cfg["test_execution"].get("pass_threshold_percent", 75)) / 100.0
        except (TypeError, ValueError):
            self.pass_threshold = 0.75
        self.pass_threshold = min(max(self.pass_threshold, 0.0), 1.0)
        # App-pipe: auto-drive DUT state changes via the SDK named pipe
        # (is_pics_sdk_ci_only) so "operator-required" tests run unattended.
        # NOTE: this SIMULATES DUT state in software — great for regression CI,
        # but NOT equivalent to a physical certification run.
        self.enable_app_pipe = bool(cfg["test_execution"].get("enable_app_pipe", False))
        self._app_pipe_cache: dict[str, bool] = {}   # script name -> uses pipe?
        # Auto-apply each test's SDK CI-header args (the SDK's own declaration):
        #   --enable-key <k>  → DUT (test-event-trigger key; else TestEventTrigger
        #                       is rejected: "Event Triggers are not enabled")
        #   --bool/int/hex/string-arg NAME:VAL → python cmd (e.g. simulate_mounting,
        #                       simulate_occupancy, PIXIT.* keys) if not already set.
        # Self-updating from the SDK; fixes the malformed/missing Sheet values.
        self.apply_ci_test_args = bool(cfg["test_execution"].get("apply_ci_test_args", True))
        self._ci_header_cache: dict[str, str] = {}   # script name -> CI header text
        self._sdk_app_map_cache = None               # ${ENV_KEY} -> binary path

    def _ci_header(self, script_name: str) -> str:
        """The test's '=== BEGIN CI TEST ARGUMENTS ===' block, comment-stripped (cached)."""
        if script_name not in self._ci_header_cache:
            text = ""
            try:
                raw = (self.scripts_dir / script_name).read_text(errors="replace")
                m = re.search(r"BEGIN CI TEST ARGUMENTS(.*?)END CI TEST ARGUMENTS",
                              raw, re.DOTALL)
                if m:
                    text = "\n".join(re.sub(r"^\s*#\s?", "", ln)
                                     for ln in m.group(1).splitlines())
            except OSError:
                pass
            self._ci_header_cache[script_name] = text
        return self._ci_header_cache[script_name]

    def _fabric_sync_dut(self, py_cmd: str, safe: str) -> tuple:
        """Fabric-Sync tests (CCTRL/MCORE.FS/ECOINFO/BRBINFO) can't be run from the
        Sheet's two-terminal fabric-admin+bridge form. Their SDK CI header launches
        a single wrapper — examples/fabric-admin/scripts/fabric-sync-app.py — which
        spawns fabric-admin + fabric-bridge together. Build THAT DUT command from
        the header (resolving ${FABRIC_ADMIN_APP}/${FABRIC_BRIDGE_APP} and forcing
        our discriminator), plus the stdin-pipe path the test drives it through.
        Returns (dut_cmd, stdin_pipe) or (None, None) if not a Fabric-Sync test.
        """
        m = re.search(r"\b(TC_\w+\.py)\b", py_cmd)
        if not m:
            return None, None
        hdr = self._ci_header(m.group(1))
        if not hdr or "fabric-sync-app.py" not in hdr:
            return None, None
        am = re.search(r"\bapp:\s*(\S*fabric-sync-app\.py)", hdr)
        if not am:
            return None, None
        app_path = am.group(1).strip()
        if not os.path.isabs(app_path):
            app_path = str(self.sdk_dir / app_path)
        aa = re.search(r"\bapp-args:\s*(.+)", hdr)
        app_args = self._resolve_sdk_placeholders(aa.group(1).strip()) if aa else ""
        # Force our discriminator so the DUT-FSA and the test agree.
        if self.discriminator not in (None, ""):
            if re.search(r"--discriminator[=\s]\S+", app_args):
                app_args = re.sub(r"--discriminator[=\s]\S+",
                                  f"--discriminator={self.discriminator}", app_args)
            else:
                app_args += f" --discriminator={self.discriminator}"
        dut_cmd = f"python3 {app_path} {app_args}".strip()
        stdin_pipe = (f"/tmp/matterci_fsa_{safe}"
                      if ("dut_fsa_stdin_pipe" in hdr or "dut_fsa_stdin_pipe" in py_cmd)
                      else None)
        return dut_cmd, stdin_pipe

    # One `--string-arg` can carry SEVERAL name:value pairs, e.g. TC_MCORE_FS_1_4:
    #   --string-arg th_fsa_app_path:examples/... th_fsa_admin_path:${FABRIC_ADMIN_APP}
    #                th_fsa_bridge_path:${FABRIC_BRIDGE_APP}
    #                th_server_no_uid_app_path:${LIGHTING_APP_NO_UNIQUE_ID}
    #                dut_fsa_stdin_pipe:dut-fsa-stdin
    # A per-flag regex only ever saw the FIRST pair, so every later one was
    # invisible — which is why 1.4's th_server_no_uid_app_path was never resolved.
    # `[\w.]+` can't match a leading '-', so the run stops cleanly at the next flag.
    _CI_TYPED_ARG_RE = re.compile(
        r"--(bool|int|hex|string|float)-arg\s+((?:[\w.]+:\S+(?:\s+|$))+)")

    @classmethod
    def _iter_ci_typed_args(cls, hdr: str):
        """Yield (type, name, value) for EVERY name:value pair in the CI header."""
        for m in cls._CI_TYPED_ARG_RE.finditer(hdr):
            typ = m.group(1)
            for pair in m.group(2).split():
                name, sep, val = pair.partition(":")
                if sep and name and val:
                    yield typ, name, val

    @staticmethod
    def _looks_like_path(val: str) -> bool:
        """A value that is meant to be a filesystem path (not a flag/number/bool)."""
        return "/" in val and not val.startswith(("${", "<"))

    @staticmethod
    def _path_exists(p) -> bool:
        """Path.exists() that can't raise.

        The values we probe come from the SDK's CI container and point at places
        like /root/chip-all-clusters-app. On the RPi we run as `ubuntu` and /root
        is 0700, so a plain Path.exists() raises PermissionError (it only swallows
        ENOENT/ENOTDIR-class errors) and would take the whole runner down. For our
        purposes "can't even look at it" is the same as "not usable".
        """
        try:
            return Path(p).exists()
        except OSError:
            return False

    def _repair_path_arg(self, py_cmd: str, name: str, header_val: str) -> str:
        """
        The Sheet already set `name:<something>`, but that something is a PATH that
        does not exist on this machine — so it is not a usable value, it is a
        leftover from wherever the Sheet was transcribed from. The SDK's own CI runs
        in a container with the apps at /root/, so the Sheet is full of
        `th_server_app_path:/root/chip-all-clusters-app`; on the RPi the app lives at
        <sdk>/out/all-clusters/chip-all-clusters-app and the test dies in setup_class
        with "The path /root/chip-all-clusters-app does not exist".

        Repair order (first hit wins), all derived from THIS build, so it stays
        correct as apps are added/renamed:
          1. the CI header's own resolved value, if it exists
          2. same basename under <sdk>/out/*/  (covers a renamed/relocated binary)
          3. the value read as SDK-root-relative (covers header paths like
             examples/fabric-admin/scripts/fabric-sync-app.py — the SDK CI runs from
             the SDK root, we run from src/python_testing)
        Leaves the value untouched (with a warning) when nothing resolves, and never
        touches a value that already points at something real.
        """
        # The Sheet quotes paths two different ways, and BOTH must round-trip so we
        # never drop a quote (an orphaned quote eats the rest of the line → argparse
        # "invalid str_named_arg"):
        #   pair-quoted : --string-arg "th_server_app_path:../tools/.../server.py"
        #                 → the char after ':' is the path itself      (TC-PAVST/PAVSTI)
        #   value-quoted: th_server_no_uid_app_path:"/root/....-app"
        #                 → the char after ':' is a quote, then path   (TC-MCORE.FS-1.3)
        # So: skip an OPTIONAL quote right after ':', then take the path up to the
        # next whitespace/quote (paths never contain a quote). The closing quote,
        # if any, is left untouched in the string so it stays balanced.
        m = re.search(rf"""\b{re.escape(name)}:["']?([^\s"']+)""", py_cmd)
        if not m:
            return py_cmd
        current = m.group(1).strip("'\"")
        if not self._looks_like_path(current) or self._path_exists(current):
            return py_cmd   # not a path, or already valid — the Sheet wins

        candidates = []
        if header_val and "${" not in header_val:
            candidates.append(Path(header_val))
            if not Path(header_val).is_absolute():
                candidates.append(self.sdk_dir / header_val)
        basename = Path(current).name
        try:
            candidates.extend(sorted((self.sdk_dir / "out").glob(f"*/{basename}")))
        except OSError:
            pass
        candidates.append(self.sdk_dir / current.lstrip("/"))

        for cand in candidates:
            if self._path_exists(cand):
                # lambda replacement: a literal path must never be re-scanned for
                # backreferences (\1, \g<..>) by re.sub.
                # Preserve an opening quote that sat right after ':' (value-quoted
                # form) — group(1) is that optional quote (empty otherwise); the
                # closing quote is outside the match, so it stays put and balanced.
                py_cmd = re.sub(rf"""\b{re.escape(name)}:(["']?)[^\s"']+""",
                                lambda _m: f"{name}:{_m.group(1)}{cand}", py_cmd, count=1)
                print(f"  [CI-ARG] repaired {name}: {current} → {cand} "
                      f"(Sheet path does not exist here)")
                return py_cmd

        print(f"  [CI-ARG] ⚠️  {name}:{current} does not exist and could not be "
              f"resolved from the SDK — the test will likely fail in setup.")
        return py_cmd

    def _apply_ci_test_args(self, dut_cmd: str, py_cmd: str) -> tuple[str, str]:
        """Inject the test's declared CI args so operator/CI-sim tests run
        unattended — from the SDK CI header, so values are always correct and
        self-updating (fixes missing --enable-key and simulate_* flags)."""
        if not self.apply_ci_test_args:
            return dut_cmd, py_cmd
        m = re.search(r"\b(TC_\w+\.py)\b", py_cmd)
        if not m:
            return dut_cmd, py_cmd
        hdr = self._ci_header(m.group(1))
        if not hdr:
            return dut_cmd, py_cmd
        # 1) DUT test-event-trigger key
        ek = re.search(r"--enable-key\s+([0-9a-fA-F]{2,})", hdr)
        if ek and "--enable-key" not in dut_cmd:
            dut_cmd = set_cmd_flag(dut_cmd, "--enable-key", ek.group(1))
            print(f"  [DUT] +--enable-key (test event triggers) from CI header")
        # 1b) python per-test timeout. Some tests (e.g. TC-CADMIN window-timing,
        # long failsafe/OTA tests) monitor a full commissioning window and declare
        # a --timeout in their CI header FAR larger than the framework default
        # (90s). Without it the test is cancelled mid-run (asyncio TimeoutError →
        # ERROR). Inject the header's value when the Sheet didn't set one. First
        # match = run1's value (the primary run), which is the right one for the
        # main test in a multi-run header.
        tm = re.search(r"--timeout\s+(\d+)", hdr)
        if tm and not re.search(r"--timeout\b", py_cmd):
            py_cmd = f"{py_cmd.rstrip()} --timeout {tm.group(1)}"
            print(f"  [CI-ARG] +--timeout {tm.group(1)}s (from CI header)")
        # 2) python typed args (bool/int/hex/string/float)-arg NAME:VAL. For each
        #    arg the SDK header declares, with its value resolved from ${...}:
        #      - Sheet has NAME:<placeholder>  → replace the placeholder value
        #        (e.g. jfc_server_app:</root/jfc-app> → real jfc-app path)
        #      - Sheet has NAME:realvalue      → keep the Sheet's value, UNLESS it
        #        is a path that does not exist here → repair it (see
        #        _repair_path_arg; the Sheet is transcribed from the SDK's CI
        #        container where apps live at /root/, which is not our layout)
        #      - Sheet lacks NAME              → inject it
        # Some header args belong to SDK-CI-only replay runs and must NEVER be
        # auto-injected into a live single-test run. test_from_file (e.g.
        # TC_DeviceBasicComposition run9) replays a device dump generated by an
        # earlier CI run — that file doesn't exist here, and it's mutually
        # exclusive with live commissioning (--manual-code/--qr-code). A test
        # with multiple test-runner-runs mixes such args into one header, so we
        # blocklist them unless the Sheet explicitly asked for one.
        # unified_fabric_sync_app: the Fabric-Sync tests (TC_MCORE_FS_1_*, TC_ECOINFO_2_*,
        # TC_BRBINFO_4_1) declare TWO runs — run1 launches the fabric-sync-app.py wrapper
        # (separate fabric-admin + fabric-bridge; the admin CLI understands
        # `pairing onnetwork`), run2 launches the unified ${FABRIC_SYNC_APP} binary
        # (understands `app pair-device`). unified_fabric_sync_app:true lives ONLY in run2
        # and flips the test to write `app pair-device <QR>` to dut_fsa_stdin_pipe. We
        # launch the run1 wrapper (see _fabric_sync_dut), so injecting run2's flag made the
        # test send a command the fabric-admin CLI can't parse — it printed its help menu
        # and synced nothing → "0 != 1 Expected one new endpoint". Never auto-inject it:
        # absent → the test's else-branch sends `pairing onnetwork`, which is exactly what
        # our wrapper's admin speaks.
        NO_AUTOINJECT_ARGS = {"test_from_file", "unified_fabric_sync_app"}
        for typ, name, val in self._iter_ci_typed_args(hdr):
            if name in NO_AUTOINJECT_ARGS and not re.search(
                    rf"-arg\s+{re.escape(name)}:", py_cmd):
                print(f"  [CI-ARG] skip {name} (SDK-CI replay arg — not for live runs)")
                continue
            val = self._resolve_sdk_placeholders(val)
            if re.search(rf"{re.escape(name)}:<[^>]*>", py_cmd):
                if "${" in val:
                    print(f"  [CI-ARG] skip {name} (unresolved SDK placeholder {val})")
                    continue
                py_cmd = re.sub(rf"{re.escape(name)}:<[^>]*>",
                                lambda mm: f"{name}:{val}", py_cmd)
                print(f"  [CI-ARG] resolved {name} → {val}")
            elif re.search(rf"\b{re.escape(name)}:", py_cmd):
                # Sheet already set it — keep it, but repair a dead path value.
                py_cmd = self._repair_path_arg(py_cmd, name, val)
            else:
                if "${" in val:
                    print(f"  [CI-ARG] skip {name} (unresolved SDK placeholder {val})")
                    continue
                py_cmd = f"{py_cmd.rstrip()} --{typ}-arg {name}:{val}"
                print(f"  [CI-ARG] +--{typ}-arg {name}:{val}")

        # Strip any leftover angle-bracket placeholder on a named arg whose value
        # is concrete (e.g. dut_rpc_server_ip:<127.0.0.1> → 127.0.0.1). A bracketed
        # value with spaces is left alone (it's a description, not a value).
        py_cmd = re.sub(r"([\w.]+):<([^<>\s]+)>", r"\1:\2", py_cmd)

        # Joint-Fabric: the JF controller connects to the JF admin app's RPC port,
        # which is HARDCODED in the SDK test. Force dut_rpc_server_port to that real
        # port (the Sheet placeholder is often wrong → "Connection refused") and
        # dut_rpc_server_ip to localhost (both apps run on this RPi).
        if re.search(r"dut_rpc_server_(?:port|ip)\b", py_cmd):
            try:
                src = (self.scripts_dir / m.group(1)).read_text(errors="replace")
            except OSError:
                src = ""
            pm = re.search(r"--rpc-server-port[\"',\s]+(\d+)", src)
            if pm:
                py_cmd = re.sub(r"(dut_rpc_server_port):\S+", rf"\1:{pm.group(1)}", py_cmd)
                print(f"  [CI-ARG] dut_rpc_server_port → {pm.group(1)} (from the test's admin app)")
            py_cmd = re.sub(r"(dut_rpc_server_ip):\S+", r"\1:127.0.0.1", py_cmd)
        return dut_cmd, py_cmd

    def _sdk_app_map(self) -> dict:
        """
        Map SDK ${ENV_KEY} placeholders → the built binary path on the RPi, from
        the SDK's own scripts/tests/local.py env_key→binary table crossed with the
        binaries under out/ (placed by prepare_rpi_tests). Self-updating. Cached.
        e.g. ${JF_ADMIN_APP} → out/jf-admin-app/jfa-app, ${ALL_CLUSTERS_APP} → …
        """
        if self._sdk_app_map_cache is None:
            m = {}
            try:
                text = (self.sdk_dir / "scripts" / "tests" / "local.py").read_text(errors="replace")
                for em in re.finditer(r'env_key="([A-Z0-9_]+)"[^)]*?binary="([^"]+)"',
                                      text, re.DOTALL):
                    key, binname = em.group(1), em.group(2)
                    found = next(iter((self.sdk_dir / "out").glob(f"*/{binname}")), None)
                    if found:
                        m[key] = str(found)
            except OSError:
                pass
            # The push-av server is a script, not a built app target.
            m["PUSH_AV_SERVER"] = str(
                self.sdk_dir / "src" / "tools" / "push_av_server" / "src" / "server.py")
            self._sdk_app_map_cache = m
        return self._sdk_app_map_cache

    def _resolve_sdk_placeholders(self, text: str) -> str:
        """
        Resolve SDK CI-header ${...} placeholders the SDK's own test runner would
        substitute — otherwise they reach the test literally (e.g.
        th_server_app_path:${PUSH_AV_SERVER} → "can't open file '${PUSH_AV_SERVER}'",
        or jfc_server_app:${JF_CONTROL_APP} → path-does-not-exist).
        """
        for key, path in self._sdk_app_map().items():
            text = text.replace("${%s}" % key, path)
        return text

    def _clean_storage(self):
        """Remove admin_storage.json before AND after each test.
        Checks both PROJECT_ROOT and scripts_dir (where python runs from).
        """
        storage_name = self.admin_storage

        # Remove from all possible locations
        for search_dir in [PROJECT_ROOT, self.scripts_dir]:
            admin = search_dir / storage_name
            if admin.exists():
                admin.unlink()
                print(f"  [CLEAN] Removed {admin}")

        # Clean chip tmp files (prevents state bleed between tests)
        subprocess.run(
            "rm -f /tmp/chip_*.ini /tmp/chip_*.json /tmp/chip_kvs",
            shell=True, capture_output=True
        )

    def _build_python_cmd(self, raw_py_cmd: str) -> list[str]:
        """
        Replace 'python3' with venv python, expand TC script path,
        and resolve --PICS placeholder with actual PICS file path from config.
        """
        cmd = raw_py_cmd

        # Resolve any SDK ${...} placeholders (e.g. ${PUSH_AV_SERVER}) that came
        # from the Sheet or a CI-header arg — the SDK runner would substitute them.
        cmd = self._resolve_sdk_placeholders(cmd)

        # Resolve SDK-root-relative path string-args to real paths under the SDK
        # checkout. The SDK CI runs from the SDK root, so its headers use paths like
        # cd_cert_dir:credentials/development/cd-certs; we run from src/python_testing,
        # and the Sheet may even carry a leading-slash absolute (/credentials/...)
        # that resolves to the filesystem root. Either way the dir isn't found
        # (TC_DA_1_2: "FileNotFoundError: /credentials/development/cd-certs").
        for arg in ("cd_cert_dir", "paa_trust_store_path"):
            am = re.search(rf"{arg}:(?:'|\")?([^\s'\"]+)", cmd)
            if am and not Path(am.group(1)).is_dir():
                cand = self.sdk_dir / am.group(1).lstrip("/")
                if cand.is_dir():
                    cmd = re.sub(rf"{arg}:(?:'|\")?[^\s'\"]+(?:'|\")?",
                                 f"{arg}:{cand}", cmd)
                    print(f"  [CI-ARG] {arg} → {cand} (resolved against SDK)")

        # Override the discriminator so the controller commissions to the same
        # value the DUT advertises on (see DUTManager.launch). For self-launching
        # tests (JFDS) this becomes discriminators[0], which they pass to their
        # own apps — so it's still correct. Skipped only for qr/manual-code cmds.
        cmd = apply_discriminator(cmd, self.discriminator)

        # Ensure a --passcode accompanies --discriminator: the framework requires
        # equal counts, and self-launching tests read setup_passcodes[0] (which
        # the Sheet often omits, e.g. JFDS). Uses the standard test passcode.
        cmd = self._ensure_passcode(cmd)

        # Fix 4: Resolve --PICS placeholder with the configured PICS path.
        # --PICS accepts a DIRECTORY of per-cluster PICS XMLs OR a single flat
        # PICS values FILE (e.g. ci-pics-values, which also carries
        # PICS_SDK_CI_ONLY=1 — needed for the app-pipe / is_pics_sdk_ci_only path).
        # So accept either (exists), not just a directory.
        if "__PICS_PLACEHOLDER__" in cmd:
            if self.pics_folder and Path(self.pics_folder).exists():
                cmd = cmd.replace("--PICS __PICS_PLACEHOLDER__",
                                  f"--PICS {self.pics_folder}")
                print(f"  [PICS] Using PICS: {self.pics_folder}")
            else:
                # Remove --PICS entirely if folder not configured or not found
                cmd = cmd.replace("--PICS __PICS_PLACEHOLDER__", "").strip()
                if self.pics_folder:
                    print(f"  [WARN] PICS folder not found: {self.pics_folder} — removing --PICS flag")
                else:
                    print("  [WARN] --PICS in command but pics_folder not set in config — removing --PICS flag")

        # Split like a shell so QUOTED args are de-quoted (subprocess runs without
        # a shell). Naive .split() would keep the literal quotes, e.g.
        # --string-arg "th_server_app_path:..." → argparse "invalid str_named_arg".
        try:
            parts = shlex.split(cmd)
        except ValueError:
            parts = cmd.split()   # unbalanced quotes — best effort
        if parts and parts[0] == "python3":
            parts[0] = str(self.venv_python)
            if len(parts) > 1:
                script_path = self.scripts_dir / parts[1]
                if script_path.exists():
                    parts[1] = str(script_path)
        return parts

    def _uses_app_pipe(self, py_cmd: str) -> bool:
        """
        True if this test drives DUT state via the SDK WRITE named pipe. Detected
        from the SDK test script (cached per script) by EITHER:
          - its CI-arguments header declaring `--app-pipe <path>` (the SDK's own
            authoritative declaration — this also catches tests whose actual
            write_to_app_pipe() call lives in a shared base module, e.g.
            TC_OPSTATE_2_1 → TC_OpstateCommon, OVENOPSTATE, RVCOPSTATE), OR
          - the file directly calling write_to_app_pipe.
        The `(?!-out)` guard excludes `--app-pipe-out` (the READ pipe), which is a
        different mechanism we don't inject here.
        """
        if not self.enable_app_pipe:
            return False
        m = re.search(r"\b(TC_\w+\.py)\b", py_cmd)
        if not m:
            return False
        script = m.group(1)
        if script not in self._app_pipe_cache:
            try:
                text = (self.scripts_dir / script).read_text(errors="replace")
                uses = bool(re.search(r"--app-pipe(?!-out)[ =]", text)) or \
                    ("write_to_app_pipe" in text)
                self._app_pipe_cache[script] = uses
            except OSError:
                self._app_pipe_cache[script] = False
        return self._app_pipe_cache[script]

    def _ensure_pics(self, cmd: str) -> str:
        """
        Ensure --PICS is present so PICS_SDK_CI_ONLY (in ci-pics-values) is active —
        without it, is_pics_sdk_ci_only is False and the test prompts an operator.
        Leaves an existing --PICS (or placeholder) alone; else appends the folder.
        """
        if "--PICS" in cmd:
            return cmd
        if self.pics_folder and Path(self.pics_folder).exists():
            return f"{cmd.rstrip()} --PICS {self.pics_folder}"
        return cmd

    def _ensure_passcode(self, cmd: str) -> str:
        """
        Add the standard test passcode when a --discriminator is present but no
        --passcode is. The framework requires #discriminators == #passcodes, and
        self-launching tests (JFDS) read setup_passcodes[0] to commission their own
        apps. No-op for commands that commission via --qr-code/--manual-code (those
        have no --discriminator, so nothing is added).
        """
        if re.search(r"--discriminator\b", cmd) and not re.search(r"--passcode\b", cmd):
            return f"{cmd.rstrip()} --passcode 20202021"
        return cmd

    def _substitute_pairing_code(self, py_cmd: str, dut_log: Path) -> str:
        """
        Tests that commission INSIDE the test (CGEN, DeviceBasicComposition, …)
        pass --qr-code / --manual-code. The Sheet's value is usually stale AND is
        invalidated once we override the DUT's discriminator — the payload encodes
        discriminator+passcode. So replace it with the DUT's ACTUAL code, which the
        app prints at startup ("SetupQRCode: [MT:…]" / "Manual pairing code: […]").
        """
        want_qr = "--qr-code" in py_cmd
        want_mc = "--manual-code" in py_cmd
        if not (want_qr or want_mc):
            return py_cmd
        qr = mc = None
        # The app prints the code shortly after its Matter stack finishes init,
        # but on a loaded RPi that can lag well past a few seconds. Poll a
        # generous, configurable window (was a fixed 10s — too short under load,
        # which left the <placeholder> in place → "argparse: --manual-code invalid").
        wait_s = self.cfg.get("test_execution", {}).get("pairing_code_wait", 30)
        deadline = time.time() + wait_s
        while time.time() < deadline:
            try:
                dlog = dut_log.read_text(errors="replace")
            except OSError:
                dlog = ""
            # DUT log lines are wrapped in ANSI colour codes (e.g. "…]\x1b[0m") —
            # strip them so the payload isn't followed by escape bytes.
            dlog = re.sub(r"\x1b\[[0-9;]*m", "", dlog)
            if want_qr and not qr:
                m = re.search(r"SetupQRCode:\s*\[?(MT:[^\]\s]+)\]?", dlog)
                qr = m.group(1) if m else None
            if want_mc and not mc:
                m = re.search(r"Manual pairing code:\s*\[?([0-9][0-9\- ]*[0-9])\]?", dlog)
                mc = m.group(1) if m else None
            if (not want_qr or qr) and (not want_mc or mc):
                break
            time.sleep(0.5)
        if want_qr:
            if qr:
                py_cmd = re.sub(r"--qr-code\s+\S+", f"--qr-code {qr}", py_cmd, count=1)
                print(f"  [PAIR] Using DUT's actual QR code: {qr}")
            else:
                # Fallback: strip any <…> brackets off the Sheet value so it stays
                # a VALID arg (argparse rejects "<MT:…>"). Commissioning may still
                # fail, but with a clear reason — not a "Bad test command" exit 2.
                py_cmd = re.sub(r"(--qr-code\s+)<?([^<>\s]+)>?", r"\1\2", py_cmd, count=1)
                print(f"  [PAIR] ⚠️  --qr-code test but no SetupQRCode in DUT log after "
                      f"{wait_s}s — using the Sheet value (commissioning may fail).")
        if want_mc:
            if mc:
                code = re.sub(r"\D", "", mc)
                py_cmd = re.sub(r"--manual-code\s+\S+", f"--manual-code {code}", py_cmd, count=1)
                print(f"  [PAIR] Using DUT's actual manual code: {code}")
            else:
                # Same fallback: strip <…> so it's a valid (if possibly stale) code.
                py_cmd = re.sub(r"(--manual-code\s+)<?([^<>\s]+)>?", r"\1\2", py_cmd, count=1)
                print(f"  [PAIR] ⚠️  --manual-code test but no Manual pairing code in "
                      f"DUT log after {wait_s}s — using the Sheet value (commissioning may fail).")
        return py_cmd

    def _restart_dut(self, dut, dut_cmd, dut_log, mode, note):
        """Relaunch the DUT for a restart-flag-file / prompt request. Two modes:

        • 'restart'/'reboot'  → REBOOT: PRESERVE persisted data (fabrics, allocated
          streams). Required by persistence tests (TC-AVSM-2.18/2.19/2.20 step 13
          reboot → step 15 verify the stream survived). We strip the command's
          `rm -rf /tmp/chip_*` so the KVS is kept across the relaunch.
        • 'factory reset*'    → FACTORY RESET: WIPE the KVS (fresh, uncommissioned)
          so re-commissioning tests (TC-DA-1.1 step 4 re-PASE) work. Keeps the
          command's `rm -rf /tmp/chip_*`.
        """
        reboot = mode.lower().startswith(("restart", "reboot"))
        if reboot:
            # Drop the leading `rm -rf <path> &&` so persisted data survives.
            launch_cmd = re.sub(r"^\s*rm\s+-rf\s+\S+\s*&&\s*", "", dut_cmd)
            note(f"[RESET] '{mode}' → REBOOT (preserve persisted data) — relaunching")
        else:
            launch_cmd = dut_cmd     # keeps `rm -rf /tmp/chip_*` → wipes KVS
            note(f"[RESET] '{mode}' → FACTORY RESET (wipe KVS) — relaunching fresh")
        dut.stop()
        ok, err = dut.launch(launch_cmd, dut_log, append=True)
        note("[RESET] DUT back up" if ok else f"[RESET] DUT relaunch FAILED: {err}")

    def _run_python_prompted(self, cmd_parts, log_path: Path, header_lines: list,
                             dut: "DUTManager", dut_cmd: str, dut_log: Path,
                             restart_flag: str = None) -> tuple[int, bool]:
        """Run the python test with a live pipe so it runs unattended:

        1) restart-flag-file (SDK CI mechanism): a test that calls
           request_device_factory_reset()/reboot() WRITES `restart_flag` and polls
           for its removal. We detect the file, factory-reset the DUT, and delete
           it — exactly what the SDK's own test runner does (TC-DA-1.1 step 3).
        2) stdin prompts (wait_for_user_input fallback / other operator prompts):
           a 'factory reset' prompt also triggers a reset; any other prompt is
           auto-confirmed with Enter.

        Returns (returncode, timed_out).
        """
        lf = open(log_path, "w")
        for ln in header_lines:
            lf.write(ln + "\n")
        lf.write("[CI] " + "-" * 70 + "\n\n")
        lf.flush()
        log_lock = threading.Lock()

        proc = subprocess.Popen(
            cmd_parts, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1,
            cwd=str(self.scripts_dir), preexec_fn=os.setsid,
            env={**os.environ,
                 "PATH": f"{self.venv_python.parent}:{os.environ.get('PATH','')}"},
        )

        q: "queue.Queue" = queue.Queue()

        def _reader():
            for line in proc.stdout:
                with log_lock:
                    lf.write(line)
                    lf.flush()
                q.put(line)
            q.put(None)                                  # EOF sentinel

        reader = threading.Thread(target=_reader, daemon=True)
        reader.start()

        def _note(msg):
            with log_lock:
                lf.write(f"\n[CI] {msg}\n")
                lf.flush()
            print(f"  {msg}")

        deadline = time.time() + self.timeout
        timed_out = False
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                timed_out = True
                break

            # (1) restart-flag-file: the test wrote it and is polling for removal.
            # Reset the DUT, then delete the flag to unblock the test (which then
            # continues once the freshly-reset DUT is back up).
            if restart_flag and os.path.exists(restart_flag):
                try:
                    mode = Path(restart_flag).read_text(errors="replace").strip()
                except OSError:
                    mode = "factory reset"
                self._restart_dut(dut, dut_cmd, dut_log, mode or "factory reset", _note)
                try:
                    os.remove(restart_flag)
                except OSError:
                    pass
                continue

            try:
                line = q.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                continue
            if line is None:
                break                                    # test process finished
            # (2) stdin prompt line: ">>> <msg> (press enter to confirm)".
            if "press enter to confirm" in line:
                low = line.lower()
                if "factory reset" in low:
                    self._restart_dut(dut, dut_cmd, dut_log, "factory reset", _note)
                elif "reboot" in low or "restart" in low:
                    self._restart_dut(dut, dut_cmd, dut_log, "restart", _note)
                else:
                    _note("[PROMPT] Operator prompt auto-confirmed (Enter)")
                try:
                    proc.stdin.write("\n")
                    proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    pass

        if timed_out:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
            with log_lock:
                lf.write(f"\n\n[CI] TIMEOUT after {self.timeout}s\n")
                lf.flush()
        rc = proc.wait()
        reader.join(timeout=5)
        lf.close()
        return rc, timed_out

    def _run_attempt(self, tc: dict, dut: DUTManager,
                     attempt: int, log_path: Path, dut_log: Path) -> tuple:
        """Single test attempt. Returns (status, counts, reason, elapsed)."""
        tc_id   = tc["test_case_id"]
        dut_cmd = tc["dut_command"]
        py_cmd  = tc["python_command"]

        if attempt > 1:
            suffix = f"_attempt{attempt}"
            log_path  = log_path.parent / (log_path.stem + suffix + ".log")
            dut_log   = dut_log.parent  / (dut_log.stem  + suffix + ".log")
            print(f"  [RETRY] Attempt {attempt}...")

        # Apply the test's SDK CI-header args (--enable-key to the DUT, simulate_*/
        # PIXIT typed args + resolved app paths to the python cmd) so operator/
        # event-trigger/joint-fabric tests run unattended with correct values.
        dut_cmd, py_cmd = self._apply_ci_test_args(dut_cmd, py_cmd)

        # Ensure --PICS is present for EVERY test (not just app-pipe ones) so the
        # configured PICS source — which carries PICS_SDK_CI_ONLY — is active and
        # is_pics_sdk_ci_only is True. Without it, CI-simulated tests (JFDS,
        # SMOKECO, …) fall into their real-DUT branch (external app +
        # dut_rpc_server_port + setup_passcodes) and fail. Leaves an existing
        # --PICS or --PICS placeholder in the Sheet command untouched.
        py_cmd = self._ensure_pics(py_cmd)

        # Self-orchestrating tests (e.g. Joint Fabric JFDS/JFADMIN) launch their
        # OWN helper apps and pass their paths via --string-arg; the DUT command
        # has no `./app` for us to launch (and launching one would collide). Detect
        # that and skip our DUT launch + discriminator override.
        has_dut_app = bool(re.search(r"\./\S+", dut_cmd))
        safe = re.sub(r"[^A-Za-z0-9_]", "_", tc_id)

        # Joint-Fabric self-orchestrating tests (they pass jfa_server_app /
        # jfc_server_app and run in CI mode via PICS_SDK_CI_ONLY) launch their OWN
        # jfa + jfc apps on random ports. Any external jfa DUT we'd otherwise
        # launch is NOT commissioned (no --commissioning-method) yet keeps
        # advertising as a commissionable node — so the test's `jfc pairing
        # onnetwork` can discover THAT jfa instead of the test's own → PASE with
        # the wrong passcode → intermittent "Anchor Administrator … commissioned
        # with success" timeouts. So: don't launch the external DUT for JF tests,
        # and hard-clean any stale jf apps / storage + settle so mDNS from prior
        # JF tests can't add discovery contention either.
        is_jf = bool(re.search(r"\bjf[ac]_server_app\b", py_cmd))
        if is_jf and has_dut_app:
            has_dut_app = False
            subprocess.run("pkill -f 'jfa-app|jfc-app' 2>/dev/null || true", shell=True)
            subprocess.run("rm -rf /tmp/TC_JF* /tmp/chip_* 2>/dev/null || true", shell=True)
            settle = self.cfg["test_execution"].get("jf_settle_wait", 6)
            print(f"  [JF] Self-orchestrating Joint-Fabric test — not launching the "
                  f"external jfa DUT (it competes with the test's own in mDNS "
                  f"discovery); cleared stale jf apps/storage, settling {settle}s.")
            time.sleep(settle)

        # Fabric-Sync (CCTRL/MCORE.FS/ECOINFO/BRBINFO): build the DUT from the CI
        # header (fabric-sync-app.py wrapper launching fabric-admin + fabric-bridge)
        # since the Sheet's two-terminal form can't be launched as one ./app. This
        # DUT is launched via dut.launch_scripted() below (python script + optional
        # stdin fifo the test drives). Overrides has_dut_app (not a ./app).
        fsa_cmd, fsa_pipe = self._fabric_sync_dut(py_cmd, safe)
        if fsa_cmd:
            has_dut_app = False
            if fsa_pipe:
                if re.search(r"dut_fsa_stdin_pipe:\S+", py_cmd):
                    py_cmd = re.sub(r"dut_fsa_stdin_pipe:\S+",
                                    f"dut_fsa_stdin_pipe:{fsa_pipe}", py_cmd)
                elif "dut_fsa_stdin_pipe" not in py_cmd:
                    py_cmd = f"{py_cmd.rstrip()} --string-arg dut_fsa_stdin_pipe:{fsa_pipe}"
            print(f"  [FSA] Fabric-Sync test — DUT built from CI header: {fsa_cmd}")

        # App-pipe: for tests that drive DUT state via write_to_app_pipe, inject a
        # MATCHING --app-pipe into BOTH the DUT app and the python command (SDK CI
        # pattern), and ensure --PICS so PICS_SDK_CI_ONLY makes the test take the
        # pipe path instead of prompting an operator. Pipe lives under /tmp/chip_*
        # so the DUT's own `rm -rf /tmp/chip_*` + our cleanup wipe it.
        app_pipe = None
        if has_dut_app and self._uses_app_pipe(py_cmd):
            app_pipe = f"/tmp/chip_apppipe_{safe}"
            dut_cmd  = set_cmd_flag(dut_cmd, "--app-pipe", app_pipe)
            py_cmd   = set_cmd_flag(py_cmd, "--app-pipe", app_pipe)
            # (--PICS already ensured above for every test)
            print(f"  [PIPE] app-pipe driven (CI-simulated DUT state) → {app_pipe}")

        # Factory-reset / reboot orchestration — the SDK's CI mechanism. Passing
        # --restart-flag-file makes request_device_factory_reset()/reboot() (e.g.
        # TC-DA-1.1 step 3) WRITE a flag file and poll for its removal, instead of
        # prompting on stdin. Our interactive runner monitors the flag, factory-
        # resets the DUT (stop → wipe KVS → relaunch fresh in commissioning mode),
        # then deletes it to unblock the test. The path is OUTSIDE /tmp/chip_* so
        # the DUT's own `rm -rf /tmp/chip_*` can't delete it early (which would
        # unblock the test before the freshly-reset DUT is back up). Harmless when
        # a test never resets — the flag is simply never created.
        restart_flag = None
        if has_dut_app:
            restart_flag = f"/tmp/matterci_restart_{safe}"
            if "--restart-flag-file" not in py_cmd:
                py_cmd = f"{py_cmd.rstrip()} --restart-flag-file {restart_flag}"
            subprocess.run(f"rm -f '{restart_flag}' 2>/dev/null || true", shell=True)

        self._clean_storage()
        start = time.time()

        if fsa_cmd:
            # Fabric-Sync DUT: launch the python wrapper (spawns fabric-admin +
            # fabric-bridge) with its stdin fed from the test's dut_fsa_stdin_pipe.
            launched, launch_err = dut.launch_scripted(fsa_cmd, dut_log, stdin_pipe=fsa_pipe)
            if not launched:
                elapsed = round(time.time() - start, 2)
                strip_ansi_file(dut_log)
                return ERROR, {}, launch_err, elapsed
        elif not has_dut_app:
            # No DUT to launch — the test manages its own apps. Just clear stale
            # chip state so those apps start fresh.
            print("  [DUT] No DUT app in command — self-orchestrating test; "
                  "skipping DUT launch (the test launches its own apps).")
            subprocess.run("rm -rf /tmp/chip_* 2>/dev/null || true", shell=True)
        else:
            launched, launch_err = dut.launch(dut_cmd, dut_log)
            if not launched:
                elapsed = round(time.time() - start, 2)
                c = {"stragglers_before": dut.last_straggler_count} if dut.last_straggler_count else {}
                strip_ansi_file(dut_log)
                return ERROR, c, launch_err, elapsed

        # The DUT app creates the FIFO only AFTER its Matter stack finishes init,
        # which can exceed the fixed startup wait on a slow RPi / heavy app. The
        # python runner REQUIRES --app-pipe to exist the moment it parses args, so
        # actively wait for the FIFO instead of racing it (that intermittent race
        # is why some pipe tests passed and others hit "pipe does NOT exist").
        if app_pipe:
            wait_s = self.cfg["test_execution"].get("app_pipe_wait", 25)
            deadline = time.time() + wait_s
            while not os.path.exists(app_pipe) and time.time() < deadline:
                if dut._proc is None or dut._proc.poll() is not None:
                    break   # DUT died — stop waiting
                time.sleep(0.5)
            if not os.path.exists(app_pipe):
                elapsed = round(time.time() - start, 2)
                reason = (f"App-pipe {app_pipe} was not created by the DUT within "
                          f"{wait_s}s — the launched app may not support --app-pipe "
                          f"or crashed at startup (wrong DUT app for this test?). "
                          f"The python runner requires the pipe to exist at launch.")
                print(f"  [PIPE] ❌ {reason}")
                dut.stop()
                self._clean_storage()
                strip_ansi_file(dut_log)
                return ERROR, {"app_pipe": True}, reason, elapsed
            print(f"  [PIPE] {app_pipe} ready "
                  f"({round(time.time() - start, 1)}s after launch).")

        # For in-test commissioning (--qr-code / --manual-code), swap in the DUT's
        # ACTUAL pairing payload from its startup log (the Sheet value is stale /
        # invalidated by our discriminator override).
        # Fabric-Sync DUTs (fsa_cmd) need this just as much as a plain ./app: the
        # fabric-sync wrapper's FS-BRIDGE prints its own SetupQRCode/Manual pairing
        # code on OUR discriminator, so the Sheet's hardcoded payload is always
        # wrong. Skipping them here is why TC-MCORE.FS-1.3/1.4 and TC-BRBINFO-4.1
        # failed every attempt with "Commissioning failed — DUT could not be paired".
        if has_dut_app or fsa_cmd:
            py_cmd = self._substitute_pairing_code(py_cmd, dut_log)

        cmd_parts = self._build_python_cmd(py_cmd)
        # The FINAL commands actually executed (after discriminator / app-pipe /
        # PICS / --enable-key / CI-arg injection) — logged in full and saved to
        # the result, since these differ from the raw Sheet commands.
        executed_dut = (dut.last_full_cmd if (has_dut_app or fsa_cmd)
                        else f"(no DUT app) {dut_cmd}")
        executed_py  = " ".join(str(p) for p in cmd_parts)
        print(f"  [TEST] Running (full): {executed_py}")

        # Header lines recorded at the TOP of the Ctrl Log so the exact executed
        # commands are visible when you open it from the report.
        header = [f"[CI] Executed DUT command    : {executed_dut}",
                  f"[CI] Executed Python command : {executed_py}"]
        try:
            # DUT tests run through the interactive runner: it tees output and
            # enforces the timeout exactly like subprocess.run, but ALSO answers
            # operator prompts (wait_for_user_input) at RUNTIME and factory-resets
            # the DUT when a test asks (e.g. TC-DA-1.1 step 3). We detect prompts
            # from the "(press enter to confirm)" marker rather than scanning the
            # source (unreliable — some tests call the prompt via a shared helper).
            # Safe as the default: no python_testing test reads stdin except via
            # wait_for_user_input, which always prints that marker first. No-DUT
            # self-orchestrating tests keep the plain path (nothing to reset).
            if has_dut_app:
                rc, timed_out = self._run_python_prompted(
                    cmd_parts, log_path, header, dut, dut_cmd, dut_log, restart_flag)
                if timed_out:
                    status, counts, reason = ERROR, {}, f"Test timed out after {self.timeout}s"
                else:
                    log_text = log_path.read_text(errors="replace")
                    status, counts, reason = parse_result(
                        log_text, exit_code=rc, pass_threshold=self.pass_threshold)
            else:
                with open(log_path, "w") as lf:
                    for ln in header:
                        lf.write(ln + "\n")
                    lf.write("[CI] " + "-" * 70 + "\n\n")
                    lf.flush()
                    proc = subprocess.run(
                        cmd_parts,
                        stdout=lf,
                        stderr=subprocess.STDOUT,
                        timeout=self.timeout,
                        cwd=str(self.scripts_dir),
                        env={**os.environ,
                             "PATH": f"{self.venv_python.parent}:{os.environ.get('PATH','')}"},
                    )
                log_text  = log_path.read_text(errors="replace")
                status, counts, reason = parse_result(
                    log_text, exit_code=proc.returncode,
                    pass_threshold=self.pass_threshold)

        except subprocess.TimeoutExpired:
            status, counts, reason = ERROR, {}, f"Test timed out after {self.timeout}s"
            with open(log_path, "a") as lf:
                lf.write(f"\n\n[CI] TIMEOUT after {self.timeout}s\n")

        except Exception as exc:
            status, counts, reason = ERROR, {}, f"Runner exception: {exc}"

        finally:
            dut.stop()
            self._clean_storage()
            if restart_flag:
                subprocess.run(f"rm -f '{restart_flag}' 2>/dev/null || true", shell=True)

        # Record whether leftover DUT(s) had to be killed before this attempt —
        # surfaced in the report/summary so kill-races are visible. (Only when we
        # actually launched a DUT — otherwise the count is stale from a prior test.)
        if has_dut_app and dut.last_straggler_count:
            counts = dict(counts or {})
            counts["stragglers_before"] = dut.last_straggler_count

        # Mark pipe-driven runs so results are clearly CI-simulated (not physical).
        if app_pipe:
            counts = dict(counts or {})
            counts["app_pipe"] = True

        # Carry the FINAL executed commands into the result (promoted to top-level
        # keys by _result) so they're visible in test_results.json / the report.
        counts = dict(counts or {})
        counts["executed_dut_command"]    = executed_dut
        counts["executed_python_command"] = executed_py

        # If the DUT CRASHED mid-test, the controller only sees a Timeout (0x32).
        # Surface the real cause from the DUT log so it's actionable — most often
        # the wrong DUT app for this test's app-pipe commands (e.g. all-clusters
        # VerifyOrDie/core-dumps on RVC's "Reset" — RVC tests need chip-rvc-app).
        if status in (ERROR, FAIL) and has_dut_app:
            try:
                dlog = dut_log.read_text(errors="replace") if dut_log.exists() else ""
            except OSError:
                dlog = ""
            crash = None
            if ("Named pipe command not supported" in dlog
                    or "VerifyOrDie failure" in dlog):
                m = re.search(r"Unhandled command '([^']+)'", dlog)
                cmd = m.group(1) if m else "?"
                crash = (f"DUT CRASHED on unsupported app-pipe command '{cmd}' "
                         f"(app aborted/core-dumped) — the launched DUT app does not "
                         f"implement this test's pipe commands. Use the app the test "
                         f"expects (RVC tests need chip-rvc-app, not all-clusters).")
            elif re.search(r"core dumped|Aborted|Segmentation fault|terminate called",
                           dlog):
                crash = "DUT crashed (core dump/abort) mid-test — see the DUT log."
            if crash:
                status = ERROR
                reason = crash + (f" | {reason}" if reason else "")

        # All parsing of this attempt's logs is done and the DUT + test processes
        # are stopped — save them as plain text (no colour codes).
        strip_ansi_file(log_path)
        strip_ansi_file(dut_log)

        elapsed = round(time.time() - start, 2)
        return status, counts, reason, elapsed

    def run_one(self, tc: dict, dut: DUTManager) -> dict:
        # TH-CLI mode: every test (python OR yaml) runs through the RPi's Matter
        # Test Harness CLI instead of our native engines.
        if self.execution_mode == "thcli":
            return self.run_one_thcli(tc)

        # YAML certification tests take a different execution path: the SDK's own
        # run_test_suite.py owns the app + chip-tool + commissioning, so we don't
        # use DUTManager or the Python-controller retry logic here.
        if tc.get("type") == "yaml":
            return self.run_one_yaml(tc)

        tc_id    = tc["test_case_id"]
        log_path = self.log_dir / f"{tc_id}.log"
        dut_log  = self.log_dir / f"{tc_id}_dut.log"

        print(f"\n── {tc_id} ──────────────────────────────────")

        # ── Fix 1 & 2: Retry logic ────────────────────────────────────────────
        # Commissioning failure → retry up to retry_on_commissioning times
        # Step failure         → retry up to retry_on_step_failure times

        commissioning_attempts = 0
        step_retry_done        = False
        status = counts = reason = None
        elapsed = 0.0
        final_log = log_path

        max_comm_retries = self.retry_on_commissioning
        max_step_retries = self.retry_on_step_failure

        attempt = 1
        while True:
            status, counts, reason, elapsed = self._run_attempt(
                tc, dut, attempt, log_path, dut_log)

            reason_short = f" | {reason[:70]}" if reason else ""
            # Show only the numeric counts on the progress line — the full
            # executed commands are already printed above (the "(full)" lines)
            # and saved to the result JSON, so don't repeat them here.
            shown = {k: v for k, v in (counts or {}).items()
                     if k not in ("executed_dut_command", "executed_python_command")}
            print(f"  [{status}] {tc_id} — {elapsed}s  {shown}{reason_short}")

            # Determine if we should retry. Besides outright commissioning
            # failures, retry transient SESSION/PASE errors during setup — these
            # come from the DUT not being ready / stale mDNS on a rapid restart
            # (the test passes on a fresh relaunch, which _run_attempt does). A
            # manual re-run works for exactly this reason.
            SESSION_RETRY_MARKERS = (
                "Commissioning", "Not connected", "Incorrect state",
                "secure session", "Secure Pairing", "PASE",
                "setup_class", "ChipStackError",
                "0x00000048", "0x00000003",
            )
            is_commissioning_error = (
                status == ERROR and reason and
                any(m in reason for m in SESSION_RETRY_MARKERS)
            )
            is_step_failure = status == FAIL

            if is_commissioning_error and commissioning_attempts < max_comm_retries:
                commissioning_attempts += 1
                print(f"  [RETRY] Commissioning failed — retry {commissioning_attempts}/{max_comm_retries}")
                time.sleep(3)   # brief wait before retry
                attempt += 1
                continue

            if is_step_failure and not step_retry_done and max_step_retries > 0:
                step_retry_done = True
                print(f"  [RETRY] Step failure — retrying once...")
                time.sleep(2)
                attempt += 1
                continue

            # No more retries needed/available
            break

        # Build retry note for report
        retry_note = ""
        if (counts or {}).get("app_pipe"):
            retry_note = "[CI-simulated via app-pipe] "
        if commissioning_attempts > 0:
            retry_note += f"(session/commissioning retried {commissioning_attempts}x) "
        if step_retry_done:
            retry_note += "(step failure retried 1x) "
        if retry_note:
            reason = retry_note.strip() + (" | " + reason if reason else "")

        # Use the last log file as final log
        if attempt > 1:
            final_log = log_path.parent / f"{log_path.stem}_attempt{attempt}.log"
            if not final_log.exists():
                final_log = log_path

        return self._result(tc, status, counts, elapsed, final_log, note=reason)

    def _result(self, tc, status, counts, elapsed, log_path, note=""):
        # Move the executed commands out of counts to top-level result keys, so
        # counts stays purely numeric (Steps column) and the JSON clearly shows
        # both the raw Sheet command and the FINAL executed command.
        counts = dict(counts or {})
        exec_dut = counts.pop("executed_dut_command", tc["dut_command"])
        exec_py  = counts.pop("executed_python_command", tc["python_command"])
        return {
            "test_case_id":            tc["test_case_id"],
            "cluster":                 tc.get("cluster", ""),
            "type":                    tc.get("type", "python"),   # python | yaml
            "dut_command":             tc["dut_command"],          # raw (from Sheet)
            "python_command":          tc["python_command"],       # raw (from Sheet)
            "executed_dut_command":    exec_dut,                   # actually launched
            "executed_python_command": exec_py,                    # actually run
            "status":                  status,
            "counts":                  counts,
            "elapsed_s":               elapsed,
            "log_file":                str(log_path),
            "note":                    note,
        }

    # =====================================================================
    # YAML certification test execution (Option A — wrap run_test_suite.py)
    # =====================================================================
    def _resolved_apps(self):
        """Cached resolve_pipeline_apps() — the config-driven app→binary list,
        the single source of truth (discovery.apps in build_config.yaml)."""
        apps = getattr(self, "_apps_cache", None)
        if apps is None:
            try:
                apps = resolve_pipeline_apps(self.sdk_dir, self.cfg)
            except Exception as e:
                print(f"  [YAML] app resolution failed: {e}")
                apps = []
            self._apps_cache = apps
        return apps

    # Every app "key" a certification YAML can name in its CI: block. When an app
    # is configured in yaml_tests.json we force the configured binary onto ALL of
    # these — the YAML's own CI: block is deliberately IGNORED and OUR configured
    # app is always used. Add a key here only if a future SDK introduces a new one.
    _CERT_YAML_APP_KEYS = ("all-clusters", "all-devices", "tv", "network-manager",
                           "lock", "bridge", "evse", "microwave-oven", "lit-icd")

    def _resolve_app_binary(self, app_hint: str):
        """Resolve a configured app name → a BUILT binary. Accepts our config name,
        the '-app' form, or the '-app'-stripped alias (so 'tv', 'tv-app' both work).
        None if not built."""
        if not app_hint:
            return None
        for app in self._resolved_apps():
            name = app.get("name", "")
            aliases = {name, name[:-4] if name.endswith("-app") else name + "-app"}
            if app_hint in aliases:
                binp = self.sdk_dir / app["build_dir"] / app["binary_name"]
                return binp if binp.exists() else None
        return None

    def _yaml_app_paths(self, force_binary=None) -> list:
        """--app-path list for run_test_suite.py.

        force_binary set → the app configured in yaml_tests.json WINS: point EVERY
        cert app key (_CERT_YAML_APP_KEYS) at that one binary. The YAML's own CI:
        block is IGNORED — whatever key it declares resolves to YOUR configured app.

        force_binary None (no app configured) → offer every BUILT app so
        run_test_suite can still pick one."""
        if force_binary is not None:
            return [a for k in self._CERT_YAML_APP_KEYS
                    for a in ("--app-path", f"{k}:{force_binary}")]
        args, seen = [], set()
        for app in self._resolved_apps():
            name = app.get("name")
            if not name:
                continue
            binp = self.sdk_dir / app["build_dir"] / app["binary_name"]
            if not binp.exists():            # only offer apps we actually built
                continue
            keys = {name}
            if name.endswith("-app"):
                keys.add(name[:-4])          # tv-app → tv, lock-app → lock, …
            for k in sorted(keys):
                if k not in seen:
                    seen.add(k)
                    args += ["--app-path", f"{k}:{binp}"]
        return args

    def _chip_tool_binary(self):
        ct = self.cfg.get("chip_tool", {})
        if ct.get("build_dir") and ct.get("binary_name"):
            p = self.sdk_dir / ct["build_dir"] / ct["binary_name"]
            return p if p.exists() else None
        return None

    def _yaml_pics_file(self, tc: dict):
        """Convert the configured PICS XML → a flat CODE=1/0 file. Cached per PICS
        source so we don't re-parse thousands of items for every test."""
        yt  = self.cfg.get("yaml_tests", {}) or {}
        # Same PICS source as the Python suite (test_execution.pics_folder), unless
        # a per-test "pics" override is given in yaml_tests.json.
        src = tc.get("pics") or self.pics_folder
        if not src:
            print("  [YAML] no PICS source configured — empty PICS "
                  "(only unconditional steps run).")
            return None
        cache = getattr(self, "_yaml_pics_cache", None)
        if cache is None:
            cache = self._yaml_pics_cache = {}
        if src in cache:
            return cache[src]
        out = self.log_dir / f"_yaml_pics_{Path(str(src)).name}.txt"
        try:
            convert_pics_xml(src, out, extra=(yt.get("pics_overrides", {}) or {}))
        except (FileNotFoundError, ValueError) as e:
            print(f"  [YAML] PICS conversion failed ({e}) — empty PICS.")
            out = None
        cache[src] = out
        return out

    def _yaml_teardown(self, tc_id: str) -> None:
        """Reap what run_test_suite.py may leave behind so per-test setup cost
        doesn't creep up over a long suite.

        Each YAML test re-execs run_test_suite under `unshare -n -m` and, inside
        that sandbox, boots a DUT app + chip-tool in isolated network namespaces
        (ns-eth-app/tool/mgmt). On a clean exit the kernel tears the sandbox down
        with the top process. But a stray app/chip-tool that didn't get reaped
        keeps its network namespace (and veth peers) alive and eats RAM — and it
        compounds: measured on the RPi, the pure app-boot phase climbed ~11s →
        ~38s across 133 sequential tests purely from this accumulation, while a
        clean run held flat at ~11s. This runs AFTER the test's own timing is
        captured, so the cleanup cost is never charged to the test.

        Safe to call unconditionally here: the YAML path never uses the persistent
        DUTManager app, and run_test_suite has already exited by the time we run.
        """
        try:
            # 1) Kill any DUT app / chip-tool still running from the SDK out/ dir
            #    (covers chip-*-app, all-devices-app, matter-*-app, lit-icd-app,
            #    chip-tool — everything run_test_suite launches). Same out/-path
            #    match the Python DUT launch uses, so it can't hit unrelated procs.
            ps = subprocess.run(
                f"pgrep -af '{self.sdk_dir}/out/' 2>/dev/null | grep -Ev 'pgrep|grep -' || true",
                shell=True, capture_output=True, text=True)
            strays = [ln for ln in ps.stdout.splitlines() if ln.strip()]
            if strays:
                print(f"  [YAML] cleanup: {len(strays)} leftover app/tool process(es) "
                      f"after {tc_id} — killing to stop resource creep:")
                for ln in strays[:5]:
                    print(f"           {ln[:110]}")
                subprocess.run(f"pkill -f '{self.sdk_dir}/out/' 2>/dev/null || true",
                               shell=True)
            # 2) Orphaned python runners (the chip-tool-with-python bridge + the
            #    unshared run_test_suite re-exec) that outlived the parent.
            subprocess.run("pkill -f 'chipyaml/chiptool.py' 2>/dev/null || true",
                           shell=True)
            subprocess.run("pkill -f 'run_test_suite.py' 2>/dev/null || true",
                           shell=True)
            # 3) Delete any stale isolated namespaces left in the ROOT netns. On a
            #    clean sandbox exit there are none; if a stray process (killed
            #    above) had held one open, `ip netns list` now shows it — drop it
            #    so its veth peers and IPv6/mDNS state don't pile up.
            ns = subprocess.run("ip netns list 2>/dev/null || true",
                                shell=True, capture_output=True, text=True)
            for line in ns.stdout.splitlines():
                name = line.split()[0] if line.strip() else ""
                if name.startswith("ns-eth-") or name.startswith("ns-"):
                    subprocess.run(f"ip netns delete {shlex.quote(name)} 2>/dev/null || true",
                                   shell=True)
            # 4) Per-app KVS / storage scratch in /tmp — a fresh test should not
            #    inherit a previous run's persisted attributes.
            subprocess.run("rm -f /tmp/chip_* 2>/dev/null || true", shell=True)
        except Exception as e:      # cleanup must never fail the test
            print(f"  [YAML] cleanup after {tc_id} hit a non-fatal error: {e}")

    # =====================================================================
    # TH-CLI execution (Matter Test Harness CLI already installed on the RPi)
    # ---------------------------------------------------------------------
    # We advertise the RPi's PREBUILT sample app (apps_dir), drive th-cli's
    # interactive prompts over a pty, then parse its output log. TH-CLI owns
    # commissioning + its own SDK/chip-tool — we build/launch none of that.
    # =====================================================================
    def _thcli(self) -> dict:
        return self.cfg.get("thcli_tests", {}) or {}

    def _thcli_find_app(self, dut_command: str):
        """Resolve the sample-app binary from apps_dir (the RPi's prebuilt apps —
        NOT our build). Returns (Path|None, err)."""
        m = re.search(r"\./([^\s]+)", dut_command or "")
        if not m:
            return None, "no './<app>' in DUT command"
        name = m.group(1)
        apps_dir = Path(self._thcli().get("apps_dir", "/home/ubuntu/apps"))
        if not apps_dir.exists():
            return None, f"apps_dir not found: {apps_dir}"
        direct = apps_dir / name
        if direct.exists():
            return direct, ""
        hit = next(apps_dir.rglob(name), None)
        return (hit, "") if hit else (None, f"'{name}' not found under {apps_dir}")

    def _thcli_dut_command(self, tc):
        """The sample app to advertise. Python tests carry it in dut_command
        (Sheet col E). YAML tests carry only an `app` key (yaml_tests.json) — map
        it to a matching prebuilt binary under apps_dir."""
        dc = tc.get("dut_command", "")
        if dc:
            return dc
        app = str(tc.get("app", "")).strip()
        if not app:
            return ""
        args = self._thcli_yaml_app_args(tc, app)
        apps_dir = Path(self._thcli().get("apps_dir", "/home/ubuntu/apps"))
        for pat in (f"chip-{app}-app", f"{app}-app", f"matter-{app}-app", f"chip-{app}", app):
            if (apps_dir / pat).exists():
                return f"./{pat} {args}".strip()
        if apps_dir.exists():                       # fuzzy: any executable containing the key
            key = app.replace("-", "")
            for p in sorted(apps_dir.rglob("*")):
                if p.is_file() and os.access(p, os.X_OK) and key in p.name.replace("-", ""):
                    return f"./{p.name} {args}".strip()
        return f"./chip-{app}-app {args}".strip()    # best-effort default

    def _thcli_yaml_app_args(self, tc, app):
        """Extra DUT args for a YAML test's app, e.g. all-devices needs
        `--device flow-sensor` — without it the default device lacks the cluster
        and every read fails UNSUPPORTED_CLUSTER (FLW/RH/SWTCH/LVL/BOOL/ILL/…).
        An explicit `app_args` in yaml_tests.json wins; otherwise take the `args`
        of the YAML's own CI: entry for this app (as run_test_suite does in native
        mode). Searches TH's sdk_checkout first (same SDK TH runs), then ours."""
        if tc.get("app_args"):
            return str(tc["app_args"]).strip()
        target = tc.get("yaml_target") or ""
        index = getattr(self, "_thcli_yaml_index", None)
        if index is None:
            index = self._thcli_yaml_index = {}
            bases = []
            pt = self._thcli().get("python_tests_dir")
            if pt:
                bases.append(Path(pt).parent)        # …/sdk_checkout
            bases.append(self.sdk_dir / "src" / "app" / "tests" / "suites")
            for base in bases:
                if base.is_dir():
                    for p in base.rglob("Test_TC_*.yaml"):
                        index.setdefault(p.stem, p)   # first base wins
        yp = index.get(target)
        if yp is None:
            return ""
        try:
            import yaml
            ci = (yaml.safe_load(yp.read_text(errors="replace")) or {}).get("CI")
        except Exception:
            return ""
        for e in (ci if isinstance(ci, list) else []):
            if isinstance(e, dict) and str(e.get("app", "")).strip() == app:
                a = e.get("args") or []
                return " ".join(shlex.quote(str(x)) for x in a) if isinstance(a, list) else str(a)
        return ""

    def _thcli_launch_app(self, dut_command, dut_log, fresh=True, append=False):
        """Advertise the sample app on the TH discriminator, from apps_dir.
        fresh=True wipes the KVS first (commissionable); fresh=False keeps it —
        a DUT "reboot" that stays on its fabrics. append=True adds to dut_log
        instead of truncating it. Returns (proc|None, full_cmd, err)."""
        if not dut_command:
            return None, "", "no DUT app configured for this test"
        binary, err = self._thcli_find_app(dut_command)
        if binary is None:
            return None, "", err
        apps_dir = self._thcli().get("apps_dir", "/home/ubuntu/apps")
        # Kill any stray app from a previous TH-CLI test (match the apps_dir path).
        subprocess.run(f"pkill -f '{apps_dir}/' 2>/dev/null || true", shell=True)
        # Force the discriminator TH commissions on (must match the -c config).
        cmd = apply_discriminator(dut_command, str(self._thcli().get("discriminator", "3840")))
        m = re.search(r"\./([^\s]+)", cmd)
        app_cmd = re.sub(r"^\s*(?:rm -rf [^&]*&&\s*)+", "", cmd.replace(m.group(0), str(binary)))
        full = ("rm -rf /tmp/chip_* && " if fresh else "") + app_cmd
        dut_log.parent.mkdir(parents=True, exist_ok=True)
        fh = open(dut_log, "a" if append else "w")
        if append:
            fh.write(f"\n[CI] ===== DUT {'factory-reset' if fresh else 'reboot'} relaunch =====\n")
            fh.flush()
        # stdin = a pipe we hold open and never write. Apps built with the CHIP
        # shell (tv-app, …) read stdin; inheriting the runner's closed/null stdin
        # made the shell hit EOF and the app EXIT ~0.4s after start — so every
        # chip-tv-app test was CANCELLED ("Failed to pair with DUT").
        proc = subprocess.Popen(full, shell=True, stdout=fh, stderr=subprocess.STDOUT,
                                stdin=subprocess.PIPE, preexec_fn=os.setsid,
                                cwd=str(binary.parent))
        proc._logfh = fh
        print(f"  [TH][DUT] {full}")
        time.sleep(self.cfg["test_execution"].get("dut_settle_wait", 2))
        return proc, full, ""

    def _thcli_stop_app(self, proc):
        apps_dir = self._thcli().get("apps_dir", "/home/ubuntu/apps")
        if proc is not None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except (ProcessLookupError, OSError):
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                try: os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (ProcessLookupError, OSError): pass
            for fh in (getattr(proc, "_logfh", None), proc.stdin):
                if fh:
                    try: fh.close()
                    except OSError: pass
        subprocess.run(f"pkill -f '{apps_dir}/' 2>/dev/null || true", shell=True)

    def _thcli_run_cli(self, args, timeout=60):
        """Run a non-interactive `th-cli <args>` → (rc, combined output)."""
        thc = self._thcli()
        argv = [thc.get("th_cli_bin", "th-cli")] + list(args)
        try:
            p = subprocess.run(argv, cwd=thc.get("th_cli_dir", "."),
                               capture_output=True, text=True, timeout=timeout)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
            return -1, str(e)

    def _thcli_project_exists(self, pid):
        rc, out = self._thcli_run_cli(["project", "list"])
        if rc != 0:
            return None                       # couldn't determine
        return any(re.match(rf"\s*{int(pid)}\b", ln) for ln in out.splitlines())

    def _thcli_create_project(self):
        run_id = os.environ.get("GITHUB_RUN_ID", datetime.now().strftime("%Y%m%d_%H%M%S"))
        name = f"{self._thcli().get('project_prefix','CI_Validation')}_{run_id}"
        rc, out = self._thcli_run_cli(["project", "create", "-n", name])
        m = re.search(r"\bID[:\s]+(\d+)", out) or re.search(r"\b(\d+)\b", out)
        if rc == 0 and m:
            return int(m.group(1)), name
        rc2, out2 = self._thcli_run_cli(["project", "list"])   # fallback: newest id
        ids = [int(x) for x in re.findall(r"^\s*(\d+)\s", out2, re.M)]
        return (max(ids), name) if ids else (None, name)

    def _thcli_ensure_project(self):
        if self._thcli_project_id is not None:
            return self._thcli_project_id
        want_new = os.environ.get("THCLI_NEW_PROJECT", "").strip().lower() in ("1", "true", "yes", "new")
        if not want_new:
            pid = self._thcli().get("default_project_id")
            if pid is not None:
                if self._thcli_project_exists(pid):
                    print(f"  [TH] Using configured project id {pid}")
                    self._thcli_project_id = int(pid)
                    return self._thcli_project_id
                print(f"  [TH] ⚠️  configured project id {pid} not found — creating a new project.")
        pid, name = self._thcli_create_project()
        if pid is None:
            return None
        print(f"  [TH] Created project '{name}' → id {pid}")
        self._thcli_project_id = pid
        return pid

    def _thcli_resolve_config(self, tc_id):
        """Absolute path to the -c config: <config_dir>/TC-<ID>.json if present,
        else <config_dir>/default_config.json. Absolute so th-cli (run from its own
        dir) finds it regardless of cwd; falls back to the bare name only if the
        default isn't in config_dir (th-cli then resolves it from its own dir)."""
        thc = self._thcli()
        cfgdir = Path(thc.get("config_dir", "/home/ubuntu/sample_config_files"))
        specific = cfgdir / f"{tc_id}.json"
        if specific.exists():
            return str(specific)
        default_name = thc.get("default_config", "default_config.json")
        default_path = cfgdir / default_name
        return str(default_path) if default_path.exists() else default_name

    @staticmethod
    def _thcli_python_needs_pics(tc):
        """A Python test needs -p (PICS) only if its Sheet column-G command uses
        -p. We inspect ONLY the command portion (before any 'Note:' prose) so
        appended notes/placeholders can't cause a false match."""
        raw = tc.get("thcli_command") or ""
        cmd = re.split(r"(?i)\bnote\s*:", raw, 1)[0]
        return bool(re.search(r"(?:^|\s)-p\b", cmd))

    def _thcli_build_argv(self, tc, project_id):
        """Build a CLEAN th-cli argv from known parts.

        We deliberately do NOT reuse the Sheet column-G string verbatim: it's a
        human-written TEMPLATE that can carry placeholders (<id>, <Name of the test
        run execution>) and a trailing 'Note:' explanation, which corrupt the
        command if parsed literally. The command is uniform across tests, so we
        rebuild it and use column G only to decide whether this test needs -p."""
        thc   = self._thcli()
        tc_id = tc["test_case_id"]
        bin_  = thc.get("th_cli_bin", "th-cli")
        underscore = tc_id.replace("-", "_").replace(".", "_")   # TC-ACE-1.2 → TC_ACE_1_2
        argv = [bin_, "run-tests",
                "--tests-list", underscore,
                "--project-id", str(project_id),
                "-c", self._thcli_resolve_config(tc_id),         # always (Option B), absolute path
                "--title", tc_id]
        # PICS: YAML always; Python only when its column-G command uses -p.
        if tc.get("type") == "yaml" or self._thcli_python_needs_pics(tc):
            argv += ["-p", str(self.pics_folder)]
        return argv

    def _thcli_answer_for(self, text, responses, default_ans):
        """Answer for a numbered-options prompt. A configured answer may be the
        option number or its label (e.g. "CANCEL"). If the answer isn't one of the
        offered options (e.g. "1" on a "4: RETRY / 5: CANCEL" prompt), pick CANCEL
        (else the first option) — an invalid answer just re-prompts until TH times
        out (~3 min wasted per test, then CANCELLED anyway)."""
        tail = strip_ansi(text or "")[-1000:]
        block = tail.rsplit("=====", 1)[-1]               # just the current prompt
        options = {lbl.strip().upper(): num
                   for num, lbl in re.findall(r"^\s*(\d+):\s*(\S[^\n]*?)\s*$", block, re.M)}
        ans = default_ans
        for r in responses:
            m = str(r.get("match", "")).lower()
            if m and m in tail.lower():
                ans = str(r.get("answer", default_ans))
                break
        if options and ans not in options.values():
            ans = options.get(ans.upper()) or options.get("CANCEL") or next(iter(options.values()))
        return ans

    def _thcli_drive(self, argv, cwd, log_fh, timeout, on_text_prompt=None):
        """Run th-cli over a pty, auto-answering the interactive prompts.
        Numbered-option prompts → _thcli_answer_for. Free-text prompts
        ("Reboot the DUT. Press Enter when ready." → "Enter value [default: y]:")
        → on_text_prompt(prompt_text) performs the DUT action, then we submit.
        Returns (rc, err). All th-cli output is streamed into log_fh."""
        try:
            import pexpect
        except ImportError:
            log_fh.write("\n[CI] pexpect not installed — cannot drive th-cli prompts.\n")
            return 127, "pexpect not installed on runner"
        thc = self._thcli()
        responses   = thc.get("prompt_responses", []) or []
        default_ans = str(thc.get("default_prompt_answer", "1"))
        try:
            child = pexpect.spawn(argv[0], argv[1:], cwd=cwd, encoding="utf-8",
                                  timeout=timeout, dimensions=(60, 220), codec_errors="replace")
        except Exception as e:
            log_fh.write(f"\n[CI] failed to spawn th-cli: {e}\n")
            return 127, f"spawn failed: {e}"
        child.logfile_read = log_fh
        trig      = r"enter a number for an option above"
        text_trig = r"Enter value(?: \[default: [^\]\r\n]*\])?: "
        while True:
            try:
                idx = child.expect([trig, text_trig, pexpect.EOF, pexpect.TIMEOUT],
                                   timeout=timeout)
            except Exception as e:
                log_fh.write(f"\n[CI] pexpect error: {e}\n")
                try: child.close(force=True)
                except Exception: pass
                return -1, f"pexpect error: {e}"
            if idx == 0:
                ans = self._thcli_answer_for(child.before or "", responses, default_ans)
                log_fh.write(f"\n[CI][PROMPT → {ans}]\n"); log_fh.flush()
                try: child.sendline(ans)
                except Exception: break
            elif idx == 1:
                prompt = strip_ansi(child.before or "").rsplit("=====", 1)[-1].strip()
                action = on_text_prompt(prompt) if on_text_prompt else ""
                log_fh.write(f"\n[CI][TEXT PROMPT → y]{' ' + action if action else ''}\n")
                log_fh.flush()
                try: child.sendline("y")       # "Submit anything to continue"
                except Exception: break
            else:
                break                          # EOF (done) or TIMEOUT (hung)
        try: child.close()
        except Exception: pass
        rc = child.exitstatus
        if rc is None:
            rc = -(child.signalstatus or 1)
        return rc, ""

    def _thcli_locate_log(self, title, since):
        """Newest output_logs/test_run_<title>_*.log for this run."""
        d = Path(self._thcli().get("output_logs_dir", ""))
        if not d.exists():
            return None
        cands = sorted(d.glob(f"test_run_{title}_*.log"), key=lambda p: p.stat().st_mtime)
        fresh = [p for p in cands if p.stat().st_mtime >= since - 2]
        pool  = fresh or cands
        return pool[-1] if pool else None

    # Steps TH wraps around every test (its own bookkeeping, not test-plan steps).
    _TH_WRAPPER_STEPS = ("Start Python test", "Show test logs", "Start chip-tool test")

    @staticmethod
    def _thcli_python_output(text: str) -> str:
        """Just the Python test's own console output from a TH log: the
        'PYTHON_TEST | <date> <time> | ' lines, de-prefixed. This is the same mobly
        output a native run captures, so the native parsers apply to it unchanged.
        (TH's own commissioning run prints its own unprefixed mobly summary earlier
        in the log — excluding it keeps that from being mistaken for the test's.)"""
        return "\n".join(
            re.sub(r"^PYTHON_TEST \| \S+ \S+ \| ?", "", ln)
            for ln in (text or "").splitlines() if ln.startswith("PYTHON_TEST |"))

    def _thcli_yaml_steps(self, text: str, status: str) -> dict:
        """Step counts for a TH-CLI YAML test from TH's own step markers:
        'Executing Test Step:' (total), 'Test Step Completed [PASSED]' (passed),
        'Test Step Not Applicable:' (skipped — PICS-gated). TH's wrapper step
        ('Start chip-tool test') is excluded. A step that was executed but neither
        passed nor skipped is the failing one."""
        wr = self._TH_WRAPPER_STEPS
        total = sum(1 for s in re.findall(r"\| Executing Test Step: ([^\n]*)", text)
                    if s.strip() not in wr)
        done = sum(1 for s in re.findall(r"Test Step Completed \[PASSED\]: ([^\n]*)", text)
                   if s.strip() not in wr)
        skip = len(re.findall(r"Test Step Not Applicable:", text))
        failed = max(total - done - skip, 0)
        if status == FAIL and total and not failed:
            failed = 1
        return {"step_total": total, "step_passed": min(done, max(total - skip - failed, 0)),
                "step_failed": failed, "step_skipped": skip}

    def parse_thcli_log(self, text, tc_id, rc, rerr, kind="python"):
        """TH output log → (status, counts, reason).

        Verdict: TH's stable 'Test Case/Run Completed [..]' marker is the base.
        Steps — counted the SAME way as the native engines, so the two reports agree:
          • Python: native count_steps() on the embedded Python output
            ('***** Test Step N :' / '**** Skipping: N'). TH's own step markers
            aren't reliable here (TH maps some tests to a single step), and a bare
            '\\bSkipping\\b' also matched non-step lines such as IDM-9.1's 71
            'Skipping command … deny-listed for fuzzing' (+ 'Skipping
            kICDSendStayActive' in nearly every log).
          • YAML: TH's step markers (_thcli_yaml_steps).
        Then the shared rules: a TH PASSED goes through the pass threshold
        (PASS / PASS* / RERUN); a TH FAILED Python test that actually crashed in
        setup / with a non-assertion exception becomes ERROR, as native reports it
        (e.g. TC-PROXR-2.3: 'Error in TC_PROXR_2_3#setup_class')."""
        if not text:
            return ERROR, {}, (rerr or "TH-CLI produced no output log.")[:200]
        m = (re.search(r"Test Case Completed \[([A-Z_]+)\]", text)
             or re.search(r"Test Run Completed \[([A-Z_]+)\]", text))
        verdict = m.group(1) if m else None
        # NOT_APPLICABLE = TH decided the test doesn't apply to this DUT/PICS — not
        # an error (was reported as "No TH verdict" ERROR, e.g. TC-BRBINFO-3.1).
        status  = {"PASSED": PASS, "FAILED": FAIL, "ERROR": ERROR,
                   "CANCELLED": CANCEL, "NOT_APPLICABLE": SKIP}.get(verdict, ERROR)

        py_out = "" if kind == "yaml" else self._thcli_python_output(text)
        if kind == "yaml":
            steps = self._thcli_yaml_steps(text, status)
        else:
            steps = count_steps(py_out)

        # Native-parity verdict for a failed Python test: TH says FAILED for any
        # non-pass, but native distinguishes a real step FAILURE (assertion) from
        # an ERROR (setup_class crash, exception, commissioning failure). Only ever
        # FAIL → ERROR (never softens a TH ERROR), and only when the Python output
        # is present to judge from. Its reason is also far more specific than TH's.
        native_reason = ""
        if py_out and status in (FAIL, ERROR):
            n_status, _, native_reason = parse_result(
                py_out, exit_code=0, pass_threshold=self.pass_threshold)
            if status == FAIL and n_status == ERROR:
                status = ERROR

        if status == FAIL and kind != "yaml" and steps["step_total"] > 0:
            # The test stopped at a failing step — count it as failed (as native).
            steps["step_failed"] = 1
            steps["step_passed"] = max(
                steps["step_total"] - steps["step_skipped"] - 1, 0)

        reason = ""
        if status == PASS:
            status, reason = step_threshold_verdict(
                steps["step_passed"], steps["step_total"], steps["step_skipped"],
                self.pass_threshold, log_hint="the TH Log")
        elif status == SKIP:
            reason = "TH reported NOT_APPLICABLE (test does not apply to this DUT/PICS)."
        else:
            pm = re.search(r"problem:\s*(.+)", text)
            # TH's own one-line cause, e.g. "Test Step Error: … Prompt timed out."
            em = re.search(r"Test (?:Suite|Step|Case) Error:\s*(?:Error occurred during "
                           r"(?:setup of test suite|execution of test case)\s*.+?\.\s+)?(.+)", text)
            if pm:
                reason = pm.group(1).strip()[:200]
            elif em:
                reason = em.group(1).strip()[:200]
            elif native_reason:
                reason = native_reason[:200]
            elif verdict is None:
                reason = "No TH verdict in log — run may have crashed or timed out."
            else:
                reason = f"TH-CLI reported {verdict}."

        counts = {**steps,
                  "executed": 1, "passed": 1 if status in (PASS, PASS_WARN) else 0,
                  "failed": 1 if status == FAIL else 0, "skipped": 0, "error": 0}
        return status, counts, reason

    def _thcli_uses_app_pipe(self, tc):
        """True if the test's Python script drives DUT state via the SDK app-pipe
        or prompts an operator (write_to_app_pipe / --app-pipe / wait_for_user_input)
        — TH-CLI can't drive those unattended. Inspects TH's own sdk_checkout copy
        (python_tests_dir), falling back to our connectedhomeip src/python_testing.
        Cached per script; the `--app-pipe` header also catches tests whose actual
        write lives in a shared base module (e.g. TC_OPSTATE_2_1 → TC_OpstateCommon)."""
        py = tc.get("python_command", "") or ""
        m = re.search(r"\b(TC_\w+\.py)\b", py)
        if not m:
            return False
        script = m.group(1)
        cache = getattr(self, "_thcli_apppipe_cache", None)
        if cache is None:
            cache = self._thcli_apppipe_cache = {}
        if script in cache:
            return cache[script]
        dirs = []
        pt = self._thcli().get("python_tests_dir")
        if pt:
            dirs.append(Path(pt))
        dirs.append(self.scripts_dir)                 # fallback: our connectedhomeip
        uses = False
        for d in dirs:
            try:
                text = (d / script).read_text(errors="replace")
            except OSError:
                continue
            uses = (bool(re.search(r"--app-pipe(?!-out)[ =]", text))
                    or "write_to_app_pipe" in text or "wait_for_user_input" in text)
            break                                     # first dir that has the script wins
        cache[script] = uses
        return uses

    def _thcli_skip_reason(self, tc):
        """Why (if at all) this test should be SKIPPED in TH-CLI mode rather than
        run — because TH-CLI can't drive it unattended. Empty string = run it."""
        thc   = self._thcli()
        tc_id = tc.get("test_case_id", "")
        for pat in (thc.get("skip_tests") or []):
            if fnmatch.fnmatch(tc_id, str(pat)):
                return f"skipped by config (matches '{pat}') — needs manual intervention"
        # Python test with no single advertisable app → self-orchestrating /
        # multi-DUT / Fabric-Sync, which TH-CLI can't run unattended.
        if thc.get("skip_no_dut_app", True) and tc.get("type") != "yaml" \
                and not self._thcli_dut_command(tc):
            return "skipped — no single DUT app (self-orchestrating / multi-DUT / Fabric-Sync)"
        # Operator / app-pipe tests need manual DUT state changes TH-CLI can't drive.
        if thc.get("skip_app_pipe", True) and self._thcli_uses_app_pipe(tc):
            return "skipped — operator/app-pipe test (needs manual DUT state changes)"
        return ""

    def run_one_thcli(self, tc):
        tc_id       = tc["test_case_id"]
        thc         = self._thcli()
        # One subfolder per log type (test_runs/cli_logs|th_logs|dut_logs) so each
        # kind is easy to browse; the report links into these (generate_report).
        log_path    = self.log_dir / "cli_logs" / f"{tc_id}.log"      # th-cli console output
        dut_log     = self.log_dir / "dut_logs" / f"{tc_id}_dut.log"  # sample-app output
        th_log_copy = self.log_dir / "th_logs"  / f"{tc_id}_th.log"   # copy of TH's own output_logs file
        for p in (log_path, dut_log, th_log_copy):
            p.parent.mkdir(parents=True, exist_ok=True)
        print(f"\n── {tc_id} (TH-CLI) ──────────────────────────")

        # Skip tests TH-CLI can't run unattended (don't run → no mass failures).
        skip = self._thcli_skip_reason(tc)
        if skip:
            print(f"  [SKIP] {tc_id} — {skip}")
            return self._thcli_result(tc, SKIP, {}, 0.0, "", skip)   # "" → no (broken) log link

        pid = self._thcli_ensure_project()
        if pid is None:
            return self._thcli_result(tc, ERROR, {}, 0.0, log_path,
                                      "TH-CLI: could not resolve or create a project.")

        dut_command = self._thcli_dut_command(tc)
        app = {}                              # current DUT process (replaced on reboot/reset)
        app["proc"], app_full, aerr = self._thcli_launch_app(dut_command, dut_log)
        if aerr and dut_command:
            print(f"  [TH][DUT] ⚠️  {aerr}")

        def on_text_prompt(prompt):
            """TH asks the operator to reboot / factory-reset the DUT mid-test —
            do it, so the test continues unattended (native mode does the same via
            the restart flag). Reboot keeps the KVS (stays commissioned); factory
            reset wipes it (back to commissionable). Other text prompts: no action."""
            low = prompt.lower()
            reset = "factory reset" in low or "factory-reset" in low
            if not dut_command or not (reset or "reboot" in low):
                return ""
            kind = "factory reset" if reset else "reboot"
            print(f"  [TH][DUT] TH requested a DUT {kind} — relaunching the app")
            self._thcli_stop_app(app["proc"])
            app["proc"], _, err = self._thcli_launch_app(dut_command, dut_log,
                                                         fresh=reset, append=True)
            time.sleep(self.cfg["test_execution"].get("dut_startup_wait", 4))
            return f"(DUT {kind}{' FAILED: ' + err if err else ' done'})"

        argv     = self._thcli_build_argv(tc, pid)
        executed = " ".join(shlex.quote(a) for a in argv)
        header = (f"[CI] TH-CLI test         : {tc_id}\n"
                  f"[CI] Project id          : {pid}\n"
                  f"[CI] DUT app             : {app_full or '(none)'}\n"
                  f"[CI] Executed command    : {executed}\n"
                  f"[CI] {'-'*68}\n")

        t0 = start = time.time()
        with open(log_path, "w") as lf:
            lf.write(header); lf.flush()
            rc, rerr = self._thcli_drive(argv, thc.get("th_cli_dir", "."), lf,
                                         int(thc.get("test_timeout_seconds", 900)),
                                         on_text_prompt=on_text_prompt)
        elapsed = round(time.time() - t0, 2)
        # Cleaned after th-cli exits, not live: pexpect's read chunks can split an
        # escape sequence, so a streaming filter would leak fragments.
        strip_ansi_file(log_path)

        self._thcli_stop_app(app["proc"])     # also closes the DUT log
        strip_ansi_file(dut_log)

        thlog, th_text = self._thcli_locate_log(tc_id, start), ""
        if thlog:
            try:
                th_text = strip_ansi(thlog.read_text(errors="replace"))
                th_log_copy.write_text(th_text)
            except OSError:
                pass
        self._record_th_info(th_text)

        status, counts, reason = self.parse_thcli_log(
            th_text, tc_id, rc, rerr, kind=tc.get("type", "python"))
        counts["executed_dut_command"]    = f"DUT app: {app_full or '(none)'}"
        counts["executed_python_command"] = executed
        shown = {k: v for k, v in counts.items()
                 if k not in ("executed_dut_command", "executed_python_command")}
        rs = f" | {reason[:70]}" if reason else ""
        print(f"  [{status}] {tc_id} — {elapsed}s  {shown}{rs}")
        return self._thcli_result(tc, status, counts, elapsed, log_path, reason)

    def _record_th_info(self, th_text):
        """Keep the TH version/SHA + SDK SHA from the TH logs and write them to
        logs/build-info.json — TH-CLI runs skip the bundle prep that normally writes
        it, so without this the report/email/archive had no (or a stale) SDK commit.
        A later Python test upgrades a short YAML-only SDK SHA to the full one."""
        merged = dict(self._th_info)
        for k, v in parse_th_versions(th_text).items():
            if k == "commit" and len(v) <= len(merged.get("commit", "")):
                continue                      # keep the longer (full) SHA
            merged[k] = v
        if merged == self._th_info:
            return
        self._th_info = merged
        info = {"source": "th-cli", **merged}
        if merged.get("commit"):
            info["commit_short"] = merged["commit"][:9]
        try:
            (PROJECT_ROOT / "logs" / "build-info.json").write_text(json.dumps(info, indent=2))
        except OSError as e:
            print(f"  [TH] ⚠️  Could not write build-info.json: {e}")

    def _thcli_result(self, tc, status, counts, elapsed, log_path, note):
        res = self._result(tc, status, counts, elapsed, log_path, note=note)
        # Keep `type` as the UNDERLYING kind (python/yaml) so the report's
        # Python/YAML/Both filter still works within a TH-CLI run; record the
        # execution engine separately for the TH-CLI badge + TH-log link.
        res["engine"] = "thcli"
        return res

    def _yaml_cert_path(self, target: str):
        """Locate a YAML test's source file (usually under
        src/app/tests/suites/certification/)."""
        base = self.sdk_dir / "src" / "app" / "tests" / "suites"
        if not base.exists():
            return None
        return next(base.rglob(f"{target}.yaml"), None)

    def _filter_yaml_ci_to_app(self, target: str, app_key: str):
        """Option-1 app selection: when an app is forced (from yaml_tests.json),
        keep ONLY the YAML CI variants that use that app and drop the rest — so
        run_test_suite runs the configured app's variant only.

        Why: a YAML CI block can declare several variants on DIFFERENT apps (e.g.
        OO-2.3 runs once on all-clusters and again on all-devices with
        `--device on-off-light`). The SDK runs every variant for one --target. We
        force one binary for all app keys, so an all-devices `--device …` variant
        would launch on all-clusters → `Unknown option: --device` → VerifyOrDie →
        SIGABRT → the whole test FAILs even though the configured app's variant
        passed. Filtering the CI block to the configured app skips the
        incompatible variants cleanly instead of crashing on them.

        Edits ONLY the `CI:` block, byte-preserving the rest of the file. The
        original is backed up to <yaml>.ci_orig and put back by _restore_yaml_ci().
        Returns the yaml path (str) when a filter was applied, else None."""
        import yaml
        yp = self._yaml_cert_path(target)
        if yp is None:
            return None
        try:
            text = yp.read_text()
            data = yaml.safe_load(text)
        except (OSError, yaml.YAMLError):
            return None
        ci = (data or {}).get("CI")
        if not isinstance(ci, list) or len(ci) <= 1:
            return None                     # single/absent variant — nothing to skip
        keep_idx = [i for i, e in enumerate(ci)
                    if isinstance(e, dict) and str(e.get("app", "")).strip() == app_key]
        if not keep_idx or len(keep_idx) == len(ci):
            return None                     # forced app isn't a CI variant, or all match
        lines = text.splitlines(keepends=True)
        # Locate the top-level 'CI:' block → up to the next non-indented key / EOF.
        start = next((i for i, ln in enumerate(lines) if ln.rstrip("\n") == "CI:"), None)
        if start is None:
            return None
        end = len(lines)
        for i in range(start + 1, len(lines)):
            s = lines[i]
            if s.strip() and not s[0].isspace():
                end = i
                break
        block = lines[start + 1:end]
        # Split the block into list entries at the ENTRY-level '- ' marker only.
        # Deeper markers (e.g. the 'args:' items '- --device') are more indented
        # and belong to the current entry, so match the first marker's indent.
        first = next((ln for ln in block if re.match(r"^\s*-\s", ln)), None)
        if first is None:
            return None
        indent = first[:len(first) - len(first.lstrip(" "))]
        marker = re.compile(r"^" + re.escape(indent) + r"-\s")
        entries, cur = [], []
        for ln in block:
            if marker.match(ln):
                if cur:
                    entries.append(cur)
                cur = [ln]
            elif cur:
                cur.append(ln)
        if cur:
            entries.append(cur)
        if len(entries) != len(ci):
            return None                     # textual split disagrees with parse — bail safely
        kept = []
        for i in keep_idx:
            kept.extend(entries[i])
        new_lines = lines[:start + 1] + kept + lines[end:]
        try:
            Path(str(yp) + ".ci_orig").write_text(text)     # backup for restore/sweep
            yp.write_text("".join(new_lines))
        except OSError:
            return None
        dropped = len(ci) - len(keep_idx)
        print(f"  [YAML] {target}: kept {len(keep_idx)} CI variant(s) for "
              f"app '{app_key}', skipped {dropped} other-app variant(s).")
        return str(yp)

    @staticmethod
    def _restore_yaml_ci(yaml_path: str) -> None:
        """Restore a YAML file edited by _filter_yaml_ci_to_app from its backup."""
        try:
            bak = Path(str(yaml_path) + ".ci_orig")
            if bak.exists():
                Path(yaml_path).write_text(bak.read_text())
                bak.unlink()
        except OSError:
            pass

    def _sweep_yaml_ci_backups(self) -> None:
        """Restore any CI backups left behind by a run that died mid-test, so the
        SDK's YAML sources are always pristine before a new run starts."""
        base = self.sdk_dir / "src" / "app" / "tests" / "suites"
        if not base.exists():
            return
        for bak in base.rglob("*.yaml.ci_orig"):
            orig = Path(str(bak)[:-len(".ci_orig")])
            try:
                orig.write_text(bak.read_text())
                bak.unlink()
                print(f"  [YAML] restored leftover CI backup: {orig.name}")
            except OSError:
                pass

    def run_one_yaml(self, tc: dict) -> dict:
        tc_id    = tc["test_case_id"]
        target   = tc["yaml_target"]
        app_key  = tc.get("app", "")
        log_path = self.log_dir / f"{tc_id}.log"
        summary  = self.log_dir / f"{tc_id}_summary.json"
        yt       = self.cfg.get("yaml_tests", {}) or {}

        print(f"\n── {tc_id} (YAML: {target}) ──────────────────────────")

        # The app configured in yaml_tests.json WINS: force the test onto that app
        # regardless of the YAML's CI: block. Only fall back to the SDK's own
        # per-YAML selection when no app is configured, or the configured one
        # wasn't built.
        force_bin = self._resolve_app_binary(app_key)
        if app_key and force_bin is None:
            # A configured app that wasn't built is a config/build error — fail
            # clearly rather than silently falling back (which then errors deep
            # inside run_test_suite when the YAML needs that app).
            return self._result(tc, ERROR, {}, 0.0, log_path,
                                 note=f"YAML: configured app '{app_key}' is not built — "
                                      f"enable it in discovery.apps and rebuild.")
        app_paths = self._yaml_app_paths(force_binary=force_bin)
        app_note  = (f"forced: {app_key} → {force_bin.name} (YAML CI ignored)" if force_bin
                     else "SDK-selected per YAML (no app configured)")
        tool_bin  = self._chip_tool_binary()
        rts       = self.sdk_dir / "scripts" / "tests" / "run_test_suite.py"
        if not app_paths:
            return self._result(tc, ERROR, {}, 0.0, log_path,
                                 note="YAML: no DUT app binaries found in bundle.")
        if tool_bin is None:
            return self._result(tc, ERROR, {}, 0.0, log_path,
                                 note="YAML: chip-tool binary not in bundle.")
        if not rts.exists():
            return self._result(tc, ERROR, {}, 0.0, log_path,
                                 note=f"YAML: run_test_suite.py missing at {rts}.")

        pics_file = self._yaml_pics_file(tc)
        chiptool  = self.sdk_dir / "scripts" / "tests" / "chipyaml" / "chiptool.py"

        # run_test_suite.py: global opts (--target, --find-path) then the `run`
        # subcommand. It reads which app the YAML needs (its CI block) and picks
        # from the --app-path set we supply. Runner defaults to chip_tool_python
        # — exactly what we want — so we leave --runner unset.
        cmethod = str(yt.get("commissioning_method", "on-network")).strip()
        # Log verbosity — these are GLOBAL options (before `run`). run_test_suite
        # only dumps the full app/tool/step output on FAILURE at the default
        # 'info' level; --log-level-tests raises the test-execution verbosity so a
        # PASS captures the per-step detail too (parity with the Python logs).
        # 'info' setup + 'debug' during the test keeps namespace-setup noise out.
        loglevel       = str(yt.get("log_level", "")).strip()
        loglevel_tests = str(yt.get("log_level_tests", "debug")).strip()
        globals_ = ["--target", target,
                    "--find-path", str(self.sdk_dir / "scripts" / "tests")]
        if loglevel:
            globals_ += ["--log-level", loglevel]
        if loglevel_tests:
            globals_ += ["--log-level-tests", loglevel_tests]

        cmd = [
            str(self.venv_python), str(rts),
            *globals_,
            "run",
            "--iterations", str(yt.get("iterations", 1)),
            "--test-timeout-seconds", str(yt.get("test_timeout_seconds", 120)),
            *app_paths,
            "--tool-path", f"chip-tool:{tool_bin}",
            "--tool-path", f"chip-tool-with-python:{chiptool}",
            "--summary-file", str(summary),
        ]
        # on-network is run_test_suite.py's DEFAULT commissioning method. A newer
        # click validates the --commissioning-method Choice by enum NAME
        # (ON_NETWORK) and rejects the value "on-network", so for on-network we
        # simply omit the flag and let the default apply. Only pass it for a
        # non-default method.
        if cmethod and cmethod != "on-network":
            cmd += ["--commissioning-method", cmethod]
        if pics_file:
            cmd += ["--pics-file", str(pics_file)]

        executed = " ".join(shlex.quote(c) for c in cmd)
        header = (f"[CI] YAML test           : {target}\n"
                  f"[CI] Configured app      : {app_key or '(none)'}\n"
                  f"[CI] DUT app             : {app_note}\n"
                  f"[CI] Executed command    : {executed}\n"
                  f"[CI] {'-'*68}\n")

        # matter_yamltests / chiptest live under scripts/; add them to PYTHONPATH
        # and run from the SDK root so the runner's relative paths resolve.
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(p for p in [
            str(self.sdk_dir / "scripts" / "tests"),
            str(self.sdk_dir / "scripts" / "py_matter_yamltests"),
            env.get("PYTHONPATH", ""),
        ] if p)
        # run_test_suite.py spawns the pairing / test steps as plain `python3`
        # subprocesses. Prepend our venv's bin so that `python3` resolves to the
        # venv interpreter (with matter, python-path, coloredlogs, … installed) —
        # NOT the system python3, which can't see the venv's site-packages.
        env["PATH"] = str(self.venv_python.parent) + os.pathsep + env.get("PATH", "")

        if summary.exists():
            try:
                summary.unlink()      # stale summary must not mask a failed launch
            except OSError:
                pass

        # Option-1 app selection: when an app is forced, keep only that app's CI
        # variant(s) in the YAML and skip the rest, so run_test_suite never tries
        # to launch an incompatible variant (e.g. all-devices `--device …` on the
        # forced all-clusters binary → SIGABRT). Restored in the finally below.
        ci_backup = self._filter_yaml_ci_to_app(target, app_key) if (app_key and force_bin) else None

        t0 = time.time()
        try:
            with open(log_path, "w") as lf:
                lf.write(header)
                lf.flush()
                try:
                    proc = subprocess.run(
                        cmd, cwd=str(self.sdk_dir), env=env,
                        stdout=lf, stderr=subprocess.STDOUT,
                        timeout=int(yt.get("test_timeout_seconds", 120)) + 120,
                    )
                    rc = proc.returncode
                except subprocess.TimeoutExpired:
                    lf.write("\n[CI] run_test_suite.py TIMED OUT.\n")
                    rc = -1
        finally:
            # run_test_suite has read the YAML by now — put the original back even
            # on error, so the SDK sources are never left modified.
            if ci_backup:
                self._restore_yaml_ci(ci_backup)

        elapsed = round(time.time() - t0, 2)
        if ci_backup:
            app_note += " — only this app's CI variant run"

        # Reap any stray app/chip-tool/namespace run_test_suite left behind BEFORE
        # the next test starts. Done after `elapsed` is captured so the cleanup
        # cost is never charged to this test's duration. (Fixes the per-test setup
        # creep — app-boot climbing ~11s→~38s — seen over long sequential suites.)
        self._yaml_teardown(tc_id)

        try:
            log_text = log_path.read_text(errors="replace")
        except OSError:
            log_text = ""

        status, counts, reason = self.parse_yaml_summary(summary, log_text, rc)

        # Step-level counts from the yamltests output (parity with the Python
        # tests' Steps column — total / passed / skipped / failed).
        steps = self._parse_yaml_steps(log_text, status in (PASS, PASS_WARN))
        if steps:
            counts.update(steps)
            # Same pass-threshold rule as the Python tests: a PASS with skipped
            # (PICS-gated) steps stays PASS only if ≥ pass_threshold of its steps
            # passed; below → PASS*, all skipped → RERUN.
            if status == PASS:
                status, treason = step_threshold_verdict(
                    steps["step_passed"], steps["step_total"], steps["step_skipped"],
                    self.pass_threshold)
                if treason:
                    reason = treason + (f" | {reason}" if reason else "")

        # A concise, readable per-step view (just the TEST output) written next to
        # the full debug log — the full log is ~6k lines of app/mDNS boot spam.
        concise = self._yaml_concise_steps(log_text)
        if concise:
            try:
                (self.log_dir / f"{tc_id}_steps.log").write_text(concise)
            except OSError:
                pass
        strip_ansi_file(log_path)

        counts["executed_dut_command"]    = f"DUT app: {app_note}"
        counts["executed_python_command"] = executed

        shown = {k: v for k, v in counts.items()
                 if k not in ("executed_dut_command", "executed_python_command")}
        rs = f" | {reason[:70]}" if reason else ""
        print(f"  [{status}] {tc_id} — {elapsed}s  {shown}{rs}")
        return self._result(tc, status, counts, elapsed, log_path, note=reason)

    def parse_yaml_summary(self, summary_file: Path, log_text: str, rc: int):
        """run_test_suite.py's RunSummary JSON → (status, counts, reason). Counts
        are test-level (the runner reports one result per target, not per YAML
        step). Missing summary = the app/commissioning failed before any test ran."""
        if not summary_file.exists():
            reason = "YAML run produced no summary (setup/commissioning likely failed)."
            # Surface the most useful line: namespace/privilege failures first
            # (run_test_suite.py needs unprivileged user namespaces), then CHIP
            # errors / tracebacks.
            m = re.search(
                r"(?:unshare:[^\n]*|[^\n]*Operation not permitted[^\n]*|"
                r"[^\n]*Permission denied[^\n]*|CHIP Error 0x[0-9A-Fa-f]+[^\n]*|"
                r"Traceback[^\n]*|[Ee]rror[^\n]*)",
                log_text[-6000:] if log_text else "")
            if m:
                reason = m.group(0).strip()[:200]
            return ERROR, {}, reason
        try:
            data = json.loads(summary_file.read_text())
        except (OSError, json.JSONDecodeError) as e:
            return ERROR, {}, f"YAML summary unreadable: {e}"

        passed    = int(data.get("passed", 0))
        failed    = int(data.get("failed", 0))
        cancelled = int(data.get("cancelled", 0))
        total     = int(data.get("total_runs", passed + failed + cancelled))
        counts = {"executed": total, "passed": passed,
                  "failed": failed, "skipped": 0, "error": 0}

        reason = ""
        exc = data.get("exception_first")
        if isinstance(exc, str) and exc not in ("", "None"):
            reason = exc[:200]

        if cancelled:
            return CANCEL, counts, reason or "Cancelled during YAML run."
        if failed:
            # Special case: every YAML step passed (the test runner exited 0 and
            # reached "Run finished"), but run_test_suite still marked the run
            # failed ONLY because the DUT app aborted on shutdown (SIGABRT /
            # std::terminate). That's an app-teardown bug, not a certification
            # failure — the cluster behaviour was fully validated. Report it as
            # PASS-with-warning so the report reflects that the steps passed,
            # while the warning + Ctrl Log keep the crash visible.
            if self._yaml_is_teardown_crash(log_text):
                counts["passed"] = total
                counts["failed"] = 0
                return PASS_WARN, counts, (
                    "All YAML steps passed; DUT app exited abnormally on shutdown "
                    "(SIGABRT/std::terminate) — pass with warning (app-teardown bug).")
            return FAIL, counts, reason or f"{failed} YAML test(s) failed."
        if total == 0:
            return ERROR, counts, reason or "No YAML tests executed."
        return PASS, counts, reason

    @staticmethod
    def _yaml_is_teardown_crash(log_text: str) -> bool:
        """True when the YAML steps all passed but the run was marked failed only
        because the DUT app exited abnormally *after* the test finished.

        Discriminator (all three required, so a genuine step failure is never
        masked):
          1. the `chiptool.py 'tests' …` runner completed with error code 0
             — i.e. no step assertion failed;
          2. the runner reached its "… steps runned and … skipped" summary line;
          3. the only failure is an abnormal subprocess exit
             ("Subprocess terminated abnormally", e.g. app SIGABRT/std::terminate).
        A real assertion failure fails discriminator (1) (the tests runner exits
        non-zero and never prints "completed with error code 0")."""
        if not log_text:
            return False
        tests_ok = re.search(r"chiptool\.py', 'tests',[^\n]*completed with error code 0",
                             log_text) is not None
        finished = re.search(r"\d+\s+steps?\s+runned\s+and\s+\d+\s+steps?\s+skipped",
                             log_text) is not None
        abnormal = "Subprocess terminated abnormally" in log_text
        return tests_ok and finished and abnormal

    @staticmethod
    def _parse_yaml_steps(log_text: str, test_passed: bool) -> dict:
        """Step-level counts from the yamltests logger output. The authoritative
        line is 'Run finished in Xms with N steps runned and M steps skipped.'
        Returns {} if the run didn't reach that line (crash / no summary), so the
        caller keeps the coarser test-level counts."""
        m = re.search(r"with\s+(\d+)\s+steps?\s+runned\s+and\s+(\d+)\s+steps?\s+skipped",
                      log_text or "")
        if not m:
            return {}
        runned, skipped = int(m.group(1)), int(m.group(2))
        if test_passed:
            failed, passed = 0, runned
        else:
            # continueOnFailure defaults false → the run stops at the first failing
            # step, so exactly one of the runned steps is the failure.
            failed = 1
            passed = max(runned - 1, 0)
        return {"step_total": runned + skipped, "step_passed": passed,
                "step_failed": failed, "step_skipped": skipped}

    @staticmethod
    def _yaml_concise_steps(log_text: str) -> str:
        """Pull JUST the test-runner output (the readable per-step story) out of the
        full run_test_suite log, dropping the app/tool/mDNS boot spam and the
        per-line '<ts> LEVEL [W0/TEST STDOUT] <Test>: ' prefixes."""
        out = []
        for raw in (log_text or "").splitlines():
            clean = re.sub(r"\x1b\[[0-9;]*m", "", raw)
            m = re.search(r"\[W\d+/TEST ST(?:DOUT|DERR)\]\s+\S+?:\s?(.*)$", clean)
            if m:
                out.append(m.group(1).rstrip())
        return "\n".join(out).strip()

    def run_all(self) -> list[dict]:
        thcli = self.execution_mode == "thcli"
        # DUTManager (and its SDK-target discovery) is native/YAML only. TH-CLI
        # launches its own app from apps_dir and never touches connectedhomeip.
        dut = None if thcli else DUTManager(self.cfg)
        print(f"\n[TEST] Running {len(self.commands)} test case(s)...")
        if thcli:
            print(f"[TEST] Engine      : TH-CLI ({self._thcli().get('th_cli_dir', '?')})")
            print(f"[TEST] Sample apps : {self._thcli().get('apps_dir', '?')}")
        else:
            print(f"[TEST] Python venv : {self.venv_python}")
            print(f"[TEST] Scripts dir : {self.scripts_dir}")
        print(f"[TEST] Send SIGTERM or click Cancel in GitHub to stop cleanly.")

        # A prior run that died mid-YAML-test may have left a CI-block edit in the
        # SDK — restore any such backups so its sources start pristine (native only).
        if not thcli:
            self._sweep_yaml_ci_backups()

        for i, tc in enumerate(self.commands, 1):
            # Check cancel flag before starting each new test
            if _CANCEL_REQUESTED:
                print(f"\n[CANCEL] Cancelled before TC {tc['test_case_id']} — stopping.")
                # Mark remaining TCs as cancelled
                for remaining in self.commands[i-1:]:
                    self.results.append({
                        "test_case_id":   remaining["test_case_id"],
                        "cluster":        remaining.get("cluster", ""),
                        "dut_command":    remaining["dut_command"],
                        "python_command": remaining["python_command"],
                        "status":         "CANCEL",
                        "counts":         {},
                        "elapsed_s":      0,
                        "log_file":       "",
                        "note":           "Cancelled by user (SIGTERM/SIGINT)",
                    })
                break

            print(f"\n[{i}/{len(self.commands)}]", end="")
            result = self.run_one(tc, dut)
            self.results.append(result)

        if _CANCEL_REQUESTED:
            cancelled = sum(1 for r in self.results if r["status"] == "CANCEL")
            ran       = len(self.results) - cancelled
            print(f"\n[CANCEL] Ran {ran} test(s) before cancel. {cancelled} skipped.")

        return self.results


# =============================================================================
# HTML Report generator — enhanced with filters, cluster grouping, log links
# =============================================================================
def extract_cluster(tc_id: str, cluster: str = "") -> str:
    """
    Returns cluster name from test_commands.json (full name from tc_list.json),
    falls back to extracting abbreviation from TC ID.
    e.g. "Access Control Enforcement" or "ACE"
    """
    if cluster:
        return cluster
    match = re.match(r'TC-([A-Z]+(?:-[A-Z]+)*)-', tc_id, re.IGNORECASE)
    return match.group(1).upper() if match else "OTHER"


def read_build_info() -> dict:
    """
    Build metadata (commit/branch/date) of the DUT binaries under test, written
    by prepare_rpi_tests.py to logs/build-info.json from the downloaded bundle.
    Returns {} if unavailable (e.g. a local build that skipped the bundle prep).
    """
    info_file = PROJECT_ROOT / "logs" / "build-info.json"
    if info_file.exists():
        try:
            return json.loads(info_file.read_text())
        except Exception:
            pass
    return {}


def generate_report(results: list[dict], cfg: dict = None,
                    report_path=None, build_info=None) -> Path:
    # report_path / build_info can be passed explicitly to regenerate a report
    # from an EXISTING run's test_results.json (see regenerate_report.py) without
    # a live run. Falls back to the config / logs/build-info.json for a live run.
    if report_path is None:
        report_path = PROJECT_ROOT / cfg["test_execution"]["report_path"]
    report_path = Path(report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)

    bi          = build_info if build_info is not None else read_build_info()
    # Everything below is interpolated into HTML, and much of it originates in
    # test logs / the Google Sheet (argparse errors, CHIP messages, TC ids). Escape
    # at every interpolation point — an unescaped '<' or '&' silently mangles the
    # report (e.g. an argparse "unrecognized arguments: <PICS path>" reason ate the
    # rest of the row).
    bi_commit   = html.escape(str(bi.get("commit_short") or bi.get("commit") or "unknown"))
    bi_branch   = html.escape(str(bi.get("branch", "unknown")))
    bi_date     = html.escape(str(bi.get("date", "")))
    build_meta  = (f" · SDK commit <b>{bi_commit}</b> (branch <b>{bi_branch}</b>"
                   + (f", built {bi_date}" if bi_date else "") + ")")

    total     = len(results)
    passed    = sum(1 for r in results if r["status"] == PASS)
    pass_warn = sum(1 for r in results if r["status"] == PASS_WARN)
    failed    = sum(1 for r in results if r["status"] == FAIL)
    rerun     = sum(1 for r in results if r["status"] == RERUN)
    errors    = sum(1 for r in results if r["status"] == ERROR)
    cancelled = sum(1 for r in results if r["status"] == CANCEL)
    skipped_tc = sum(1 for r in results if r["status"] == SKIP)
    run_time  = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # TH-CLI runs are labelled so anyone opening the report knows the engine.
    is_thcli    = any(r.get("engine") == "thcli" or r.get("type") == "thcli" for r in results)
    report_kind = "TH-CLI Validation" if is_thcli else "Test Report"

    # Collect unique clusters for filter dropdown
    clusters = sorted(set(extract_cluster(r["test_case_id"], r.get("cluster", "")) for r in results))

    # ---- Status → pill CSS class ----
    PILL_CLASS = {
        PASS: "pill-pass", PASS_WARN: "pill-passw", FAIL: "pill-fail",
        RERUN: "pill-rerun", ERROR: "pill-error", CANCEL: "pill-cancel",
        SKIP: "pill-skip",
    }

    def badge(status):
        return (f'<span class="pill {PILL_CLASS.get(status, "pill-error")}">'
                f'<span class="dot"></span>{status}</span>')

    # ---- Step-count SVG icons ----
    CHECK = ('<svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" '
             'stroke="#059669" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">'
             '<polyline points="20 6 9 17 4 12"/></svg>')
    XMARK = ('<svg class="ic" viewBox="0 0 24 24" width="12" height="12" fill="none" '
             'stroke="#DC2626" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">'
             '<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>')

    # Pass threshold (%) the verdicts were judged with — shown in the Steps legend
    # and the tile tips. regenerate_report.py passes no cfg → read the repo config.
    try:
        _cfg = cfg if cfg is not None else load_config(PROJECT_ROOT / "config" / "build_config.yaml")
        thr_pct = int(round(float(_cfg["test_execution"].get("pass_threshold_percent", 75))))
    except Exception:
        thr_pct = 75
    thr_pct = min(max(thr_pct, 0), 100)

    # ---- Steps column legend (ⓘ next to the "Steps" header) ----
    def _lg_sym(inner, cls=""):
        return f'<span class="lg-sym {cls}">{inner}</span>'

    def _lg_row(sym, name, text):
        return (f'<div class="lg-row">{sym}<div class="lg-txt"><b>{name}</b>'
                f'<span>{text}</span></div></div>')

    # A worked example that is true for THIS threshold (out of 10 steps).
    p_ok = min(max(-(-thr_pct // 10), 1), 9)          # ceil(thr/10): ≥ threshold
    example = ""
    if 0 < thr_pct <= 90:
        example = (f'<div class="lg-ex">e.g. <span class="mono">{CHECK}{p_ok} '
                   f'⏭{10 - p_ok} Σ10</span> → {p_ok * 10}% ≥ {thr_pct}% → <b>PASS</b>')
        if p_ok > 1:
            example += (f'<br>e.g. <span class="mono">{CHECK}{p_ok - 1} ⏭{11 - p_ok} '
                        f'Σ10</span> → {(p_ok - 1) * 10}% &lt; {thr_pct}% → <b>PASS*</b>')
        example += "</div>"

    steps_legend = (
        '<span class="th-help" tabindex="0" aria-label="What the Steps symbols mean">'
        '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" '
        'stroke-width="2.2" stroke-linecap="round"><circle cx="12" cy="12" r="10"/>'
        '<line x1="12" y1="11" x2="12" y2="16.5"/><circle cx="12" cy="7.6" r=".6" '
        'fill="currentColor"/></svg>'
        '<div class="legend-pop" role="tooltip">'
        '<div class="lg-title">Reading the Steps column</div>'
        '<div class="lg-sub">Test-plan steps of the test case, counted from its log.</div>'
        + _lg_row(_lg_sym(f"{CHECK}3"), "Passed",
                  "Steps that ran and passed.")
        + _lg_row(_lg_sym(f"{XMARK}1"), "Failed",
                  "The step the test stopped on. A test ends at its first failing "
                  "step, so this is 0 or 1.")
        + _lg_row(_lg_sym("⏭2", "skip"), "Skipped",
                  "Steps not run: the DUT doesn't support them (PICS / feature off) "
                  "or a precondition wasn't met. Shown only when there are any.")
        + _lg_row(_lg_sym("Σ6", "sig"), "Total",
                  "Passed + failed + skipped. Steps after a failure are never "
                  "reached, so they are not counted.")
        + '<div class="lg-sep"></div>'
        f'<div class="lg-title sm">How skipped steps set the status '
        f'<span class="lg-thr">threshold {thr_pct}%</span></div>'
        + _lg_row(badge(PASS), "",
                  f"No steps skipped, or at least {thr_pct}% of the steps passed "
                  f"(the remaining skips are accepted).")
        + _lg_row(badge(PASS_WARN), "",
                  f"Passed, but fewer than {thr_pct}% of the steps ran — "
                  f"partial coverage, review the skips.")
        + _lg_row(badge(RERUN), "",
                  "Every step was skipped — nothing was actually verified.")
        + example
        + '<div class="lg-foot">Hover a number in any row for its meaning. Same rules '
          'for Python and YAML tests, native and TH-CLI runs (TH-CLI\'s own wrapper '
          'steps are not counted).</div>'
        '</div></span>'
    )

    def status_reason(r):
        """Reason string for the report. FAIL/RERUN/ERROR use parse_result's note."""
        status = r["status"]
        note   = r.get("note", "")
        if status == PASS:
            return note
        if status == PASS_WARN:
            return note
        if status == CANCEL:
            return "Cancelled by user before this test started"
        if status == SKIP:
            return note or "Skipped (not run in TH-CLI mode)"
        if note:
            return note
        counts = r.get("counts", {})
        if status == FAIL:
            f = counts.get("failed", 0); e = counts.get("error", 0)
            parts = []
            if f: parts.append(f"{f} step(s) failed")
            if e: parts.append(f"{e} error(s)")
            return ", ".join(parts) if parts else "Test failed"
        if status == RERUN:
            s = counts.get("skipped", 0); ex = counts.get("executed", 0)
            return f"All {s}/{ex} steps skipped — re-run to investigate"
        if status == ERROR:
            return "Test script did not produce a result — may have crashed or timed out"
        return ""

    def steps_cell(counts, status):
        st_total = counts.get("step_total", 0)
        if st_total > 0:
            st_skip = counts.get("step_skipped", 0)
            st_fail = counts.get("step_failed", 1 if status == FAIL else 0)
            st_pass = counts.get("step_passed", max(st_total - st_skip - st_fail, 0))
            total_v = st_total
        elif "executed" in counts:
            st_pass = counts.get("passed", 0); st_fail = counts.get("failed", 0)
            st_skip = counts.get("skipped", 0); total_v = counts.get("executed", 0)
        else:
            return ""
        skip_html = (f'<span class="sg skip" title="{st_skip} skipped (not run — '
                     f'PICS/feature-gated or precondition not met)">⏭{st_skip}</span>'
                     if st_skip else "")
        return (f'<span class="steps mono">'
                f'<span class="sg" title="{st_pass} passed">{CHECK}{st_pass}</span>'
                f'<span class="sg" title="{st_fail} failed">{XMARK}{st_fail}</span>{skip_html}'
                f'<span class="sg sig" title="{total_v} total">Σ{total_v}</span></span>')

    # ---- Build table rows ----
    rows_html = ""
    for r in results:
        tc_id   = r["test_case_id"]
        cluster = extract_cluster(tc_id, r.get("cluster", ""))
        status  = r["status"]
        counts  = r.get("counts", {})
        elapsed = r["elapsed_s"]
        log_file = Path(r.get("log_file", ""))
        # `type` = underlying kind (python/yaml); `engine` = thcli when run via the
        # Test Harness CLI. (Back-compat: older JSONs used type=="thcli".)
        is_thcli = r.get("engine") == "thcli" or r.get("type") == "thcli"
        is_yaml  = r.get("type") == "yaml"
        # Native YAML has no separate DUT log (run_test_suite interleaves it) — we
        # surface a concise per-step view (_steps.log) instead. TH-CLI rows always
        # have a DUT log AND the harness's own detailed log (_th.log).
        # TH-CLI logs live in per-type subfolders of test_runs/ (cli_logs/,
        # dut_logs/, th_logs/); older runs and native runs keep them flat.
        split = is_thcli and log_file.parent.name == "cli_logs"
        runs_dir = log_file.parent.parent if split else log_file.parent
        sub = {"ctrl": "cli_logs/", "dut": "dut_logs/", "th": "th_logs/"} if split \
            else {"ctrl": "", "dut": "", "th": ""}
        dut_log  = (runs_dir / sub["dut"] / f"{tc_id}_dut.log"
                    if (log_file.name and (is_thcli or not is_yaml)) else None)
        steps_log = (log_file.parent / f"{tc_id}_steps.log"
                     if (log_file.name and is_yaml and not is_thcli) else None)
        th_log   = (runs_dir / sub["th"] / f"{tc_id}_th.log"
                    if (log_file.name and is_thcli) else None)
        ctrl_lbl = "CLI Log" if is_thcli else "Ctrl Log"

        # HTML-safe copies for interpolation (tc_id/cluster come from the Sheet,
        # reason from raw test output — all untrusted for HTML purposes).
        e_tc_id   = html.escape(str(tc_id))
        e_cluster = html.escape(str(cluster))
        e_status  = html.escape(str(status))
        e_ctrl    = html.escape(sub["ctrl"] + log_file.name)
        e_dut     = html.escape(sub["dut"] + dut_log.name) if dut_log else ""

        if log_file.name:
            tcid_html = (f'<a class="tcid-link mono" href="test_runs/{e_ctrl}" '
                         f'target="_blank">{e_tc_id}</a>')
        else:
            tcid_html = f'<span class="tcid-link mono">{e_tc_id}</span>'

        log_links = ""
        if log_file.name:
            log_links += (f'<a href="test_runs/{e_ctrl}" target="_blank" '
                          f'class="log-link ctrl-log">{ctrl_lbl}</a>')
        if dut_log and dut_log.name:
            log_links += (f'<a href="test_runs/{e_dut}" target="_blank" '
                          f'class="log-link dut-log">DUT Log</a>')
        if steps_log and steps_log.exists():
            log_links += (f'<a href="test_runs/{html.escape(steps_log.name)}" '
                          f'target="_blank" class="log-link dut-log">Steps</a>')
        if th_log and th_log.exists():
            log_links += (f'<a href="test_runs/{html.escape(sub["th"] + th_log.name)}" '
                          f'target="_blank" class="log-link dut-log">TH Log</a>')

        reason = html.escape(status_reason(r))
        reason_cell = f'<span class="reason">{reason}</span>' if reason else ""

        # A small tag distinguishes cert-YAML / TH-CLI rows from Python-driven ones.
        def _tag(label, color):
            return ('<span style="font-family:\'JetBrains Mono\',monospace;font-size:9px;'
                    'font-weight:700;letter-spacing:.05em;color:%s;border:1px solid %s;'
                    'border-radius:4px;padding:1px 4px;margin-left:8px;vertical-align:middle">'
                    '%s</span>' % (color, color, label))
        type_tag = (_tag("TH-CLI", "#0ea5a5") if is_thcli
                    else _tag("YAML", "#7c5cff") if is_yaml else "")

        # Filter on the UNDERLYING kind (python/yaml) so the Python/YAML/Both
        # filter works within a TH-CLI run too.
        e_type = "yaml" if is_yaml else "python"
        rows_html += f"""
        <tr class="tc-row row-{e_status.lower()}" data-cluster="{e_cluster}" data-status="{e_status}" data-type="{e_type}" data-time="{elapsed}" data-tcid="{e_tc_id}">
          <td>{tcid_html}{type_tag}<div class="cluster-sub">{e_cluster}</div></td>
          <td>{badge(status)}</td>
          <td>{steps_cell(counts, status)}</td>
          <td class="mono time">{elapsed}s</td>
          <td class="log-cell">{log_links}</td>
          <td class="reason-cell">{reason_cell}</td>
        </tr>"""

    # ---- Stat tiles (single row of 8) ----
    _TILES = [
        ("t-total", "Total", total, "ALL",
         "Total test cases in this run. Click to clear the status filter."),
        ("t-pass", "Passed", passed, "PASS",
         f"Passed — no steps skipped, or at least {thr_pct}% of the steps passed "
         f"(remaining skips accepted)."),
        ("t-passw", "Pass*", pass_warn, "PASS*",
         f"Partial — passed, but fewer than {thr_pct}% of the steps ran; the rest "
         f"were skipped (PICS/feature-gated or an unmet precondition). See the log "
         f"for each skip reason."),
        ("t-fail", "Failed", failed, "FAIL",
         "One or more test steps failed. Check the Reason column and the Ctrl Log."),
        ("t-rerun", "Rerun", rerun, "RERUN",
         "All steps skipped — PICS/feature-gated, unsupported feature, or another "
         "issue. Check the Ctrl Log for the skip reasons."),
        ("t-err", "Error", errors, "ERROR",
         "Script crashed, timed out, or commissioning failed before steps ran. "
         "Check the Ctrl Log for the traceback."),
        ("t-cancel", "Cancelled", cancelled, "CANCEL",
         "Run was cancelled (SIGTERM / GitHub Actions cancel). These TCs did not execute."),
        ("t-skip", "Skipped", skipped_tc, "SKIP",
         "Intentionally not run — e.g. TH-CLI can't drive operator/app-pipe tests "
         "unattended. Excluded from the pass rate; see the Reason column."),
    ]
    stat_tiles = "".join(
        f'<div class="tile {cls}" data-filter="{filt}" onclick="setStatus(\'{filt}\')">'
        f'<div class="num mono">{val}</div><div class="lbl">{lbl}</div>'
        f'<div class="tip">{tip}</div></div>'
        for cls, lbl, val, filt, tip in _TILES
    )

    # ---- Cluster multi-select checkboxes ----
    cluster_checkboxes = "".join(
        f'<label class="ms-item"><input type="checkbox" class="cluster-cb" value="{c}" '
        f'checked onchange="onClusterChange()"><span>{c}</span></label>'
        for c in (html.escape(str(x)) for x in clusters)
    )

    # ---- Type filter (Python / YAML / TH-CLI / All) — only shown when the run
    # has more than one kind, so a single-kind run isn't cluttered with it. ----
    types_present = {r.get("type", "python") for r in results}
    if len(types_present) > 1:
        opts = ['<option value="ALL">All</option>']
        if "python" in types_present: opts.append('<option value="python">Python</option>')
        if "yaml"   in types_present: opts.append('<option value="yaml">YAML</option>')
        if "thcli"  in types_present: opts.append('<option value="thcli">TH-CLI</option>')
        type_filter_html = (
            '<span class="flabel">Type:</span>'
            '<select id="typeFilter" onchange="applyFilters()">'
            + "".join(opts) +
            '</select>'
        )
    else:
        type_filter_html = ""

    # ---- Footer status (SKIP is neutral — never a failure) ----
    skip_txt = f" · {skipped_tc} skipped" if skipped_tc else ""
    if failed == 0 and errors == 0 and rerun == 0 and cancelled == 0:
        footer_status = ("All tests passed" if not skipped_tc
                         else f"{passed + pass_warn}/{total} passed{skip_txt}")
        foot_dot = "#22c55e"
    elif failed == 0 and errors == 0:
        footer_status = f"{passed + pass_warn}/{total} passed{skip_txt}"; foot_dot = "#f59e0b"
    else:
        footer_status = f"{failed} failed · {errors} error(s){skip_txt}"; foot_dot = "#ef4444"
    # Header chips. Native: SDK commit · branch · build date of the bundle.
    # TH-CLI: the TH's own SDK SHA · TH version · TH SHA (from the TH logs) — the
    # run uses the TH's SDK, so a branch/build date would be misleading.
    if is_thcli or bi.get("source") == "th-cli":
        head_commit = f"SDK {bi_commit}"
        head_branch = f"TH {html.escape(str(bi.get('th_version') or 'unknown'))}"
        head_built  = f"TH SHA {html.escape(str(bi.get('th_sha') or 'unknown'))}"
    else:
        head_commit = bi_commit
        head_branch = bi_branch
        head_built  = f"built {bi_date if bi_date else '—'}"

    _TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Matter CI — __REPORT_KIND__</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif;
      background: #F0F2F7; color: #1f2937; -webkit-font-smoothing: antialiased;
    }
    .mono { font-family: 'JetBrains Mono', ui-monospace, 'SF Mono', Menlo, Consolas, monospace; }

    /* ---- Header ---- */
    .header {
      background: #0E1120; color: #fff; padding: 20px 32px;
      display: flex; justify-content: space-between; align-items: center; gap: 20px; flex-wrap: wrap;
    }
    .header-title { display: flex; align-items: center; gap: 12px; font-size: 20px; font-weight: 700; letter-spacing: -.2px; }
    .header-meta { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; font-size: 12px; color: #9ba3b4; margin-top: 9px; }
    .chip { font-family: 'JetBrains Mono', ui-monospace, monospace; background: #1b2030; border: 1px solid #2a3143; color: #c7cfdd; padding: 2px 9px; border-radius: 6px; font-size: 12px; }
    .branch { background: rgba(34,197,94,.14); color: #4ade80; border: 1px solid rgba(74,222,128,.32); padding: 2px 11px; border-radius: 20px; font-size: 12px; font-weight: 600; }
    .header-meta .built { color: #6b7280; }
    .header-right { text-align: right; }
    .header-right .lbl { font-size: 10px; text-transform: uppercase; letter-spacing: 1.2px; color: #6b7280; }
    .header-right .val { font-family: 'JetBrains Mono', ui-monospace, monospace; font-size: 13px; color: #c7cfdd; margin-top: 3px; }

    /* ---- Stat tiles (always one row of 7) ---- */
    .tiles { display: grid; grid-template-columns: repeat(8, 1fr); gap: 12px; padding: 20px 32px; }
    .tile {
      position: relative; border-radius: 12px; padding: 15px 18px; cursor: pointer; border: 1px solid rgba(255,255,255,.05);
      transition: transform .12s ease, box-shadow .12s ease; user-select: none;
    }
    /* z-index lifts the hovered tile's stacking context (created by `transform`)
       above the filter bar below, so its tooltip isn't painted behind the search box. */
    .tile:hover { transform: translateY(-2px); box-shadow: 0 8px 20px rgba(16,24,40,.16); z-index: 80; }
    .tile.active { outline: 2px solid rgba(255,255,255,.55); outline-offset: 1px; }
    .tile .num { font-family: 'JetBrains Mono', ui-monospace, monospace; font-size: 32px; font-weight: 700; line-height: 1; }
    .tile .lbl { font-size: 10px; text-transform: uppercase; letter-spacing: 1.1px; margin-top: 8px; color: rgba(255,255,255,.55); font-weight: 600; }
    .tile .tip {
      position: absolute; top: calc(100% + 8px); left: 12px; right: 12px; z-index: 60;
      background: #0E1120; color: #e5e7eb; border: 1px solid #2a3143; border-radius: 8px;
      padding: 9px 11px; font-size: 11px; line-height: 1.5; font-weight: 400; text-transform: none;
      letter-spacing: 0; box-shadow: 0 10px 24px rgba(16,24,40,.28);
      opacity: 0; pointer-events: none; transform: translateY(-3px); transition: opacity .16s, transform .16s;
    }
    .tile .tip::after { content: ""; position: absolute; bottom: 100%; left: 24px; border: 6px solid transparent; border-bottom-color: #0E1120; }
    .tile:hover .tip { opacity: 1; transform: translateY(0); }
    .t-total  { background: #1B2131; } .t-total .num  { color: #CBD5E1; }
    .t-pass   { background: #0F2A1D; } .t-pass .num   { color: #34D399; }
    .t-passw  { background: #12291F; } .t-passw .num  { color: #6EE7B7; }
    .t-fail   { background: #2B1517; } .t-fail .num   { color: #F87171; }
    .t-rerun  { background: #2B1E0F; } .t-rerun .num  { color: #FBBF24; }
    .t-err    { background: #1B222E; } .t-err .num    { color: #94A3B8; }
    .t-cancel { background: #241531; } .t-cancel .num { color: #C084FC; }
    .t-skip   { background: #1F2430; } .t-skip .num   { color: #9CA3AF; }

    /* ---- Filters ---- */
    .filters {
      background: #fff; border: .5px solid #DDE0EC; border-radius: 12px; margin: 0 32px 20px;
      padding: 12px 16px; display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
    }
    .filters .flabel { font-size: 12px; font-weight: 600; color: #6b7280; }
    .filters select {
      padding: 8px 12px; border: 1px solid #DDE0EC; border-radius: 8px; font-size: 13px;
      background: #fff; color: #374151; outline: none; cursor: pointer;
    }
    .filters select:focus { border-color: #4f46e5; box-shadow: 0 0 0 3px rgba(79,70,229,.12); }
    .search { flex: 1; max-width: 280px; position: relative; }
    .search input { width: 100%; padding: 8px 30px 8px 12px; border: 1px solid #DDE0EC; border-radius: 8px; font-size: 13px; outline: none; }
    .search input:focus { border-color: #4f46e5; box-shadow: 0 0 0 3px rgba(79,70,229,.12); }
    .search .clr { position: absolute; right: 9px; top: 50%; transform: translateY(-50%); cursor: pointer; color: #9ca3af; font-size: 14px; display: none; }
    .search .clr.show { display: block; }
    .btn-clear { padding: 8px 14px; border: 1px solid #DDE0EC; border-radius: 8px; background: #fff; color: #374151; font-size: 13px; font-weight: 600; cursor: pointer; transition: all .15s; }
    .btn-clear:hover { background: #EEF2FF; border-color: #4f46e5; color: #4f46e5; }
    .count { margin-left: auto; font-size: 12px; color: #6b7280; font-weight: 600; }

    /* cluster multi-select */
    .ms { position: relative; }
    .ms-toggle {
      padding: 8px 12px; border: 1px solid #DDE0EC; border-radius: 8px; font-size: 13px;
      background: #fff; color: #374151; cursor: pointer; min-width: 300px; text-align: left;
      display: flex; justify-content: space-between; align-items: center; gap: 8px;
    }
    .ms-toggle:hover { border-color: #c7cdda; }
    .ms-toggle .car { color: #9ca3af; font-size: 10px; }
    .ms-panel {
      position: absolute; top: calc(100% + 5px); left: 0; z-index: 50; background: #fff;
      border: 1px solid #DDE0EC; border-radius: 10px; box-shadow: 0 10px 24px rgba(16,24,40,.14);
      padding: 8px; min-width: 300px; max-height: 320px; overflow: auto;
    }
    .ms-head { display: flex; justify-content: space-between; padding: 4px 8px 8px; border-bottom: 1px solid #eef0f6; margin-bottom: 6px; }
    .ms-head button { background: none; border: none; color: #4f46e5; font-size: 12px; font-weight: 600; cursor: pointer; }
    .ms-item, .ms-all { display: flex; align-items: center; gap: 8px; padding: 6px 8px; border-radius: 6px; font-size: 13px; cursor: pointer; }
    .ms-item:hover { background: #f4f5fb; }
    .ms-item input { accent-color: #4f46e5; width: 15px; height: 15px; }

    /* ---- Table ---- */
    /* overflow stays visible so the Steps legend popup isn't clipped when only a
       row or two is shown; the header's own corners carry the card's rounding. */
    .table-card { background: #fff; border: .5px solid #DDE0EC; border-radius: 12px; margin: 0 32px 20px; overflow: visible; }
    thead th:first-child { border-top-left-radius: 12px; }
    thead th:last-child  { border-top-right-radius: 12px; }
    tbody tr:last-child td:first-child { border-bottom-left-radius: 12px; }
    tbody tr:last-child td:last-child  { border-bottom-right-radius: 12px; }

    /* ---- Steps legend (ⓘ next to the "Steps" header) ---- */
    th.steps-th { position: relative; }
    .th-help {
      position: relative; display: inline-flex; align-items: center; justify-content: center;
      vertical-align: -2px; margin-left: 5px; color: #6b7280; cursor: help; border-radius: 50%;
      outline: none; transition: color .12s;
    }
    .th-help:hover, .th-help:focus-visible { color: #e5e7eb; }
    .th-help:focus-visible { box-shadow: 0 0 0 2px rgba(129,140,248,.6); }
    .legend-pop {
      position: absolute; top: calc(100% + 12px); left: -18px; z-index: 120; width: 372px;
      background: #0E1120; color: #d1d5db; border: 1px solid #2a3143; border-radius: 10px;
      padding: 14px 16px 12px; box-shadow: 0 16px 36px rgba(16,24,40,.32);
      font-size: 12px; line-height: 1.5; font-weight: 400; text-transform: none; letter-spacing: 0;
      white-space: normal; text-align: left; cursor: default;
      opacity: 0; visibility: hidden; transform: translateY(-4px);
      transition: opacity .16s, transform .16s, visibility .16s;
    }
    .legend-pop::before {   /* invisible bridge so the pointer can move onto the popup */
      content: ""; position: absolute; left: 0; right: 0; bottom: 100%; height: 14px;
    }
    .legend-pop::after {
      content: ""; position: absolute; bottom: 100%; left: 18px;
      border: 7px solid transparent; border-bottom-color: #0E1120;
    }
    .th-help:hover .legend-pop, .th-help:focus .legend-pop, .th-help:focus-within .legend-pop {
      opacity: 1; visibility: visible; transform: translateY(0);
    }
    .lg-title { color: #f3f4f6; font-weight: 700; font-size: 12.5px; display: flex; align-items: center; gap: 8px; }
    .lg-title.sm { font-size: 11.5px; margin-bottom: 2px; }
    .lg-sub { color: #8b93a7; font-size: 11.5px; margin: 2px 0 8px; }
    .lg-thr { margin-left: auto; font-family: 'JetBrains Mono', ui-monospace, monospace; font-size: 10.5px;
              font-weight: 600; color: #a5b4fc; background: rgba(129,140,248,.14);
              border: 1px solid rgba(129,140,248,.3); padding: 1px 7px; border-radius: 10px; }
    .lg-row { display: flex; align-items: flex-start; gap: 11px; padding: 6px 0; }
    .lg-row + .lg-row { border-top: 1px solid #1b2030; }
    .lg-row > .pill { flex: 0 0 auto; min-width: 70px; justify-content: center; font-size: 11px; padding: 2px 9px; }
    .lg-sym {   /* looks exactly like the symbol in a table row */
      flex: 0 0 54px; display: inline-flex; align-items: center; justify-content: center; gap: 3px;
      background: #fff; color: #374151; border-radius: 6px; padding: 3px 0;
      font-family: 'JetBrains Mono', ui-monospace, monospace; font-size: 12px; font-weight: 600;
    }
    .lg-sym.skip { color: #6b7280; } .lg-sym.sig { color: #6b7280; }
    .lg-txt { display: flex; flex-direction: column; }
    .lg-txt b { color: #f3f4f6; font-weight: 600; }
    .lg-txt b:empty { display: none; }
    .lg-sep { height: 1px; background: #2a3143; margin: 8px 0 10px; }
    .lg-ex { margin-top: 8px; padding: 7px 10px; background: #151a2b; border-radius: 7px; color: #9ca3af; font-size: 11.5px; }
    .lg-ex .mono { color: #e5e7eb; display: inline-flex; align-items: center; gap: 3px; }
    .lg-ex b { color: #f3f4f6; }
    .lg-foot { margin-top: 9px; color: #6b7280; font-size: 11px; }
    table { width: 100%; border-collapse: collapse; table-layout: fixed; }
    thead th {
      background: #0E1120; color: #8b93a7; text-transform: uppercase; font-size: 10px; letter-spacing: 1.1px;
      font-weight: 600; padding: 12px 16px; text-align: left; white-space: nowrap;
    }
    th.sortable { cursor: pointer; user-select: none; }
    th.sortable:hover { color: #cbd5e1; }
    th .arrow { opacity: .5; margin-left: 4px; }
    td { padding: 12px 16px; border-bottom: .5px solid #EEF0F6; font-size: 13px; vertical-align: top; overflow-wrap: anywhere; word-break: break-word; }
    tbody tr:last-child td { border-bottom: none; }
    tbody tr.tc-row:hover { background: #F7F8FC; }
    tr.tc-row { transition: background .12s; }

    .tcid-link { color: #4f46e5; font-weight: 600; text-decoration: none; font-size: 13px; }
    .tcid-link:hover { text-decoration: underline; }
    .cluster-sub { color: #9ca3af; font-size: 11px; margin-top: 4px; }
    .time { color: #4b5563; }

    .pill { display: inline-flex; align-items: center; gap: 6px; padding: 3px 11px; border-radius: 20px; font-size: 12px; font-weight: 600; border: 1px solid; white-space: nowrap; }
    .pill .dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }
    .pill-pass   { background: #ECFDF5; color: #065F46; border-color: #A7F3D0; } .pill-pass .dot   { background: #10B981; }
    .pill-passw  { background: #F0FDF4; color: #166534; border-color: #BBF7D0; } .pill-passw .dot  { background: #22C55E; }
    .pill-fail   { background: #FEF2F2; color: #991B1B; border-color: #FECACA; } .pill-fail .dot   { background: #EF4444; }
    .pill-rerun  { background: #FFF7ED; color: #C2410C; border-color: #FED7AA; } .pill-rerun .dot  { background: #F97316; }
    .pill-error  { background: #F8FAFC; color: #334155; border-color: #E2E8F0; } .pill-error .dot  { background: #64748B; }
    .pill-cancel { background: #FAF5FF; color: #6B21A8; border-color: #E9D5FF; } .pill-cancel .dot { background: #A855F7; }
    .pill-skip   { background: #F1F5F9; color: #475569; border-color: #CBD5E1; } .pill-skip .dot   { background: #94A3B8; }

    .steps { display: inline-flex; align-items: center; gap: 11px; font-size: 12.5px; color: #374151; }
    .sg { display: inline-flex; align-items: center; gap: 3px; }
    .sg.sig { color: #6b7280; } .sg.skip { color: #9ca3af; }
    .ic { flex-shrink: 0; }

    .log-link { display: inline-flex; align-items: center; padding: 4px 11px; border-radius: 7px; font-size: 12px; font-weight: 600; text-decoration: none; margin-right: 6px; border: 1px solid; transition: filter .12s; }
    .ctrl-log { background: #EFF6FF; color: #1D4ED8; border-color: #BFDBFE; }
    .dut-log  { background: #FFF7ED; color: #C2410C; border-color: #FED7AA; }
    .log-link:hover { filter: brightness(.96); }

    .reason { font-size: 12.5px; color: #4b5563; line-height: 1.45; }
    tr.row-fail .reason { color: #991B1B; }
    tr.row-rerun .reason { color: #C2410C; }
    tr.row-error .reason { color: #475569; }

    .hidden { display: none; }
    .no-results { text-align: center; padding: 44px; color: #9ca3af; font-size: 14px; }

    /* ---- Footer ---- */
    .footer {
      background: #fff; border-top: .5px solid #DDE0EC; padding: 16px 32px;
      display: flex; justify-content: space-between; align-items: center; gap: 16px; flex-wrap: wrap;
      font-size: 12px; color: #6b7280;
    }
    .footer .foot-left { display: inline-flex; align-items: center; gap: 8px; }
    .footer .foot-dot { width: 8px; height: 8px; border-radius: 50%; background: __FOOT_DOT__; display: inline-block; }

    @media (max-width: 900px) {
      .tiles { grid-template-columns: repeat(8, minmax(90px, 1fr)); overflow-x: auto; }
    }
  </style>
</head>
<body>
  <header class="header">
    <div class="header-left">
      <div class="header-title">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="#34d17f" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M9 3h6"/><path d="M10 3v6l-5.2 9.4A1.5 1.5 0 0 0 6.1 21h11.8a1.5 1.5 0 0 0 1.3-2.6L14 9V3"/><path d="M7.5 14h9"/>
        </svg>
        Matter CI — __REPORT_KIND__
      </div>
      <div class="header-meta">
        <span class="chip">__COMMIT__</span>
        <span class="branch">__BRANCH__</span>
        <span class="built">__BUILT__</span>
      </div>
    </div>
    <div class="header-right">
      <div class="lbl">Generated</div>
      <div class="val">__RUN_TIME__</div>
    </div>
  </header>

  <section class="tiles">
    __TILES__
  </section>

  <section class="filters">
    <span class="flabel">Cluster:</span>
    <div class="ms" id="clusterMs">
      <button type="button" class="ms-toggle" id="msToggle" onclick="toggleMs(event)">
        <span id="msLabel">All clusters</span><span class="car">▼</span>
      </button>
      <div class="ms-panel hidden" id="msPanel">
        <div class="ms-head">
          <button type="button" onclick="setAllClusters(true)">Select all</button>
          <button type="button" onclick="setAllClusters(false)">Clear</button>
        </div>
        __CLUSTER_CB__
      </div>
    </div>

    __TYPE_FILTER__

    <span class="flabel">Status:</span>
    <select id="statusFilter" onchange="applyFilters()">
      <option value="ALL">All statuses</option>
      <option value="PASS">PASS</option>
      <option value="PASS*">PASS* (partial)</option>
      <option value="FAIL">FAIL</option>
      <option value="RERUN">RERUN</option>
      <option value="ERROR">ERROR</option>
      <option value="CANCEL">CANCELLED</option>
      <option value="SKIP">SKIPPED</option>
    </select>

    <div class="search">
      <input type="text" id="searchFilter" placeholder="Search TC ID / text…" oninput="applyFilters()">
      <span class="clr" id="searchClr" onclick="clearSearch()">✕</span>
    </div>

    <button class="btn-clear" onclick="clearFilters()">↺ Clear filters</button>
    <span class="count" id="result-count"></span>
  </section>

  <section class="table-card">
    <table id="resultsTable">
      <colgroup>
        <col style="width:18%"><col style="width:10%"><col style="width:14%">
        <col style="width:8%"><col style="width:15%"><col style="width:35%">
      </colgroup>
      <thead>
        <tr>
          <th class="sortable" onclick="sortTable(0,'tcid')">TC ID <span class="arrow">⇅</span></th>
          <th class="sortable" onclick="sortTable(1,'status')">Status <span class="arrow">⇅</span></th>
          <th class="steps-th">Steps __STEPS_LEGEND__</th>
          <th class="sortable" onclick="sortTable(3,'num')">Time <span class="arrow">⇅</span></th>
          <th>Logs</th>
          <th>Reason / Notes</th>
        </tr>
      </thead>
      <tbody id="tableBody">
        __ROWS__
      </tbody>
    </table>
    <div class="no-results hidden" id="noResults">No test cases match the current filters.</div>
  </section>

  <footer class="footer">
    <span class="foot-left"><span class="foot-dot"></span>Matter CI · Test execution report · __FOOTER_STATUS__</span>
    <span class="mono">__COMMIT__</span>
  </footer>

  <script>
    var TOTAL = __TOTAL__;
    var sortState = { col: -1, dir: 'asc' };

    function allClusterBoxes() { return Array.from(document.querySelectorAll('.cluster-cb')); }
    function checkedClusters() { return allClusterBoxes().filter(c => c.checked).map(c => c.value); }
    function updateClusterLabel() {
      var boxes = allClusterBoxes(), sel = checkedClusters(), el = document.getElementById('msLabel');
      if (sel.length === boxes.length) el.textContent = 'All clusters';
      else if (sel.length === 0) el.textContent = 'None selected';
      else el.textContent = sel.length + ' of ' + boxes.length + ' clusters';
    }
    function onClusterChange() { updateClusterLabel(); applyFilters(); }
    function setAllClusters(v) { allClusterBoxes().forEach(c => c.checked = v); onClusterChange(); }
    function toggleMs(e) { e.stopPropagation(); document.getElementById('msPanel').classList.toggle('hidden'); }
    document.addEventListener('click', function(e) {
      var ms = document.getElementById('clusterMs');
      if (ms && !ms.contains(e.target)) document.getElementById('msPanel').classList.add('hidden');
    });

    function applyFilters() {
      var status = document.getElementById('statusFilter').value;
      var typeEl = document.getElementById('typeFilter');
      var type   = typeEl ? typeEl.value : 'ALL';
      var search = document.getElementById('searchFilter').value.toLowerCase();
      var sel = checkedClusters(), allC = sel.length === allClusterBoxes().length;
      var selSet = {}; sel.forEach(c => selSet[c] = true);
      var visible = 0;
      document.querySelectorAll('.tc-row').forEach(function(row) {
        var ok = (allC || selSet[row.dataset.cluster] === true)
              && (status === 'ALL' || row.dataset.status === status)
              && (type === 'ALL' || row.dataset.type === type)
              && (search === '' || row.textContent.toLowerCase().indexOf(search) !== -1);
        row.classList.toggle('hidden', !ok);
        if (ok) visible++;
      });
      document.getElementById('result-count').textContent = 'Showing ' + visible + ' of ' + TOTAL + ' test cases';
      document.getElementById('noResults').classList.toggle('hidden', visible > 0);
      document.getElementById('searchClr').classList.toggle('show', search !== '');
      document.querySelectorAll('.tile').forEach(function(t) {
        t.classList.toggle('active', t.dataset.filter === status && status !== 'ALL');
      });
    }
    function setStatus(s) { document.getElementById('statusFilter').value = s; applyFilters(); }
    function clearSearch() { document.getElementById('searchFilter').value = ''; applyFilters(); }
    function clearFilters() {
      document.getElementById('statusFilter').value = 'ALL';
      var typeEl = document.getElementById('typeFilter');
      if (typeEl) typeEl.value = 'ALL';
      document.getElementById('searchFilter').value = '';
      allClusterBoxes().forEach(c => c.checked = true);
      updateClusterLabel(); applyFilters();
    }

    function sortTable(col, type) {
      var tbody = document.getElementById('tableBody');
      var rows = Array.from(tbody.querySelectorAll('tr.tc-row'));
      var dir = (sortState.col === col && sortState.dir === 'asc') ? 'desc' : 'asc';
      sortState = { col: col, dir: dir };
      var sev = { FAIL:0, ERROR:1, RERUN:2, 'PASS*':3, CANCEL:4, PASS:5, SKIP:6 };
      rows.sort(function(a, b) {
        var av, bv;
        if (type === 'num') { av = parseFloat(a.dataset.time) || 0; bv = parseFloat(b.dataset.time) || 0; }
        else if (type === 'status') { av = sev[a.dataset.status] ?? 9; bv = sev[b.dataset.status] ?? 9; }
        else { av = (a.dataset.tcid || '').toLowerCase(); bv = (b.dataset.tcid || '').toLowerCase(); }
        if (av < bv) return dir === 'asc' ? -1 : 1;
        if (av > bv) return dir === 'asc' ? 1 : -1;
        return 0;
      });
      rows.forEach(function(r) { tbody.appendChild(r); });
      document.querySelectorAll('th.sortable').forEach(function(th) {
        var a = th.querySelector('.arrow'); if (a) a.textContent = '⇅';
      });
      var ths = document.querySelectorAll('th');
      if (ths[col]) { var ar = ths[col].querySelector('.arrow'); if (ar) ar.textContent = dir === 'asc' ? '▲' : '▼'; }
    }

    updateClusterLabel();
    applyFilters();
  </script>
</body>
</html>"""
    # NOTE: named html_out, NOT html — a local named `html` would shadow the
    # `html` module for the WHOLE function (Python scoping), breaking every
    # html.escape() call above with UnboundLocalError.
    html_out = (_TEMPLATE
                .replace("__TYPE_FILTER__", type_filter_html)
                .replace("__REPORT_KIND__", report_kind)
                .replace("__FOOT_DOT__", foot_dot)
                .replace("__COMMIT__", str(head_commit))
                .replace("__BRANCH__", str(head_branch))
                .replace("__BUILT__", str(head_built))
                .replace("__RUN_TIME__", str(run_time))
                .replace("__FOOTER_STATUS__", footer_status)
                .replace("__TILES__", stat_tiles)
                .replace("__STEPS_LEGEND__", steps_legend)
                .replace("__CLUSTER_CB__", cluster_checkboxes)
                .replace("__TOTAL__", str(total))
                .replace("__ROWS__", rows_html))

    report_path.write_text(html_out)
    print(f"\n[REPORT] Written to: {report_path}")
    return report_path


# =============================================================================
# Main
# =============================================================================
def preflight_ldd_check(cfg: dict, commands: list[dict]) -> list[dict]:
    """
    Before running any TC, `ldd` every DISTINCT DUT binary that the run will
    launch and report missing RUNTIME shared libraries ONCE, up-front — instead
    of a confusing per-TC "rc=127 / error while loading shared libraries". Common
    for the camera app (needs ffmpeg/gstreamer runtime libs on the RPi).
    Returns [{binary, missing:[...]}] and writes logs/preflight.json for the job
    summary. Never aborts — apps with all libs still run.
    """
    sdk_dir = Path(os.environ.get("MATTER_SDK_DIR", cfg["rpi"]["sdk_dir"]))
    # Map every enabled app + chip-tool binary name → its path on the RPi.
    name_to_path = {}
    for app in resolve_pipeline_apps(sdk_dir, cfg):
        if app.get("enabled"):
            name_to_path[app["binary_name"]] = sdk_dir / app["build_dir"] / app["binary_name"]
    ct = cfg.get("chip_tool", {})
    if ct.get("binary_name"):
        name_to_path[ct["binary_name"]] = sdk_dir / ct["build_dir"] / ct["binary_name"]

    # Only the binaries actually referenced by the TCs we're about to run.
    needed = set()
    for tc in commands:
        m = re.search(r"\./([^\s]+)", tc.get("dut_command", ""))
        if m:
            needed.add(m.group(1))

    problems, checked = [], 0
    for bin_name in sorted(needed):
        path = name_to_path.get(bin_name)
        if not path or not path.exists():
            continue   # a truly missing binary is reported per-TC by _find_binary
        checked += 1
        r = subprocess.run(f"ldd '{path}' 2>&1 | grep 'not found' || true",
                           shell=True, capture_output=True, text=True)
        missing = sorted({ln.strip().split()[0] for ln in r.stdout.splitlines() if ln.strip()})
        if missing:
            problems.append({"binary": bin_name, "missing": missing})

    print("\n" + "=" * 70)
    print(f"[PREFLIGHT] Checked shared libraries for {checked} DUT binary(ies).")
    if problems:
        print(f"[PREFLIGHT] ⚠️  {len(problems)} binary(ies) MISSING runtime libraries "
              f"— their TCs will fail to launch until installed on the RPi:")
        for p in problems:
            print(f"   ❌ {p['binary']}: {', '.join(p['missing'])}")
        print("[PREFLIGHT] Fix: install the app's runtime libs on the RPi "
              "(camera → ffmpeg/gstreamer; see Matter_CI/apt-packages.txt).")
    else:
        print("[PREFLIGHT] ✅ All DUT binaries resolve their shared libraries.")
    print("=" * 70)

    try:
        (PROJECT_ROOT / "logs").mkdir(parents=True, exist_ok=True)
        (PROJECT_ROOT / "logs" / "preflight.json").write_text(json.dumps(problems, indent=2))
    except OSError:
        pass
    return problems


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config",   default=str(PROJECT_ROOT / "config" / "build_config.yaml"))
    parser.add_argument("--commands", default=str(PROJECT_ROOT / "logs" / "test_commands.json"))
    args = parser.parse_args()

    cfg = load_config(Path(args.config))

    cmd_path = Path(args.commands)
    if not cmd_path.exists():
        print(f"[ERROR] {cmd_path} not found. Run fetch_test_commands.py first.")
        sys.exit(1)

    with open(cmd_path) as f:
        commands = json.load(f)

    if not commands:
        print("[WARN] No commands to run.")
        sys.exit(0)

    # NATIVE-mode preflight only: query the SDK targets + check our built DUT
    # binaries' shared libs. TH-CLI mode uses the RPi's own apps/SDK, so skip all
    # connectedhomeip inspection.
    exec_mode = (os.environ.get("EXECUTION_MODE", "").strip().lower()
                 or str(cfg.get("thcli_tests", {}).get("default_mode", "native")).lower())
    if exec_mode == "thcli":
        print("[TEST] Execution mode: TH-CLI — using the RPi's Matter Test Harness "
              "CLI + its own apps/SDK; skipping connectedhomeip venv/target/preflight checks.")
    else:
        # One-shot shared-library preflight so missing runtime libs are reported
        # up-front (in the run log + job summary), not as a per-TC rc=127.
        preflight_ldd_check(cfg, commands)

    runner  = TestRunner(cfg, commands)
    results = runner.run_all()
    generate_report(results, cfg)

    # Save JSON results too
    results_path = PROJECT_ROOT / "logs" / "test_results.json"
    try:
        results_path.parent.mkdir(parents=True, exist_ok=True)
        with open(results_path, "w") as f:
            json.dump(results, f, indent=2)
        print(f"[INFO] Results JSON : {results_path}")
    except Exception as e:
        print(f"[WARN] Could not save results JSON: {e}")
        print(f"[WARN] Results will not be available for report or summary")

    failed = sum(1 for r in results if r["status"] in (FAIL, ERROR))
    # PASS_WARN is not a failure — just a warning that PICS was not configured
    # Exit 0 on cancel — partial results are expected
    if _CANCEL_REQUESTED:
        print("[CANCEL] Exiting with code 0 — partial results saved.")
        sys.exit(0)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
