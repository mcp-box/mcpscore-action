#!/usr/bin/env python3
"""Run mcpscore in CI: audit an MCP server, gate on thresholds, comment on the PR.

The action.yml wraps this: it installs uv (so `uvx` is available) and invokes
this script with the action inputs passed through as ``INPUT_*`` environment
variables (GitHub's convention). Everything the action does lives here so the
logic is testable in one place — the pure functions (parsing, gating, comment
rendering) are unit-tested; only ``main`` touches the network and subprocess.

Exit codes:
  0  audit ran and all configured gates passed
  1  a gate failed, or mcpscore could not audit the server
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

SARIF_MIN_VERSION = "1.14.0"
"""First mcpscore release with ``--sarif``; an older engine rejects the flag as a usage error (exit 1)."""

JUNIT_MIN_VERSION = "1.35.0"
"""First mcpscore release with ``--junit``."""

FAIL_ON_MIN_VERSION = "1.35.0"
"""First mcpscore release with ``--fail-on``."""

SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
"""mcpscore's rule severities, most severe first."""

# Letters and hyphens ("dual-era"), or a token that starts with a digit ("2026-07-28", "1.35.0"): GitHub
# autolinks neither ("www.x" and "x.com" both are), and neither holds Markdown.
_BACKTICKS_RE = re.compile(r"`+")
_WORD_RE = re.compile(r"[A-Za-z-]+|[0-9][A-Za-z0-9.-]*")
# Seven or more hex characters in a row, which GitHub can autolink as a commit hash.
_HASH_RE = re.compile(r"[0-9A-Fa-f]{7,}")

CODE_LIMIT = 200
"""Most characters of one report value shown in the comment or job summary."""

COMMENT_MARKER = "<!-- mcpscore-action -->"
"""Hidden marker that lets the action find and update its own PR comment."""


def env(name: str, default: str = "") -> str:
    """Read an action input from its GitHub ``INPUT_*`` environment variable."""
    return os.environ.get(f"INPUT_{name.upper().replace('-', '_')}", default).strip()


# Inputs this action adds to its own step environment that the audited server
# must never see. A local target is code from the pull request under review,
# and mcpscore launches it as a child process that inherits the environment;
# the comment token would otherwise be readable by that code.
SECRET_INPUTS = frozenset({"INPUT_GITHUB_TOKEN"})


def audit_env() -> dict[str, str]:
    """The environment for the mcpscore subprocess: the step's, minus this action's own secrets."""
    return {name: value for name, value in os.environ.items() if name not in SECRET_INPUTS}


def input_flags(sarif_path: str = "", junit_path: str = "", fail_on: str = "") -> list[str]:
    """The CLI options this action's own inputs add, each bound to its value as one token.

    One token, because a path that begins with `-` would otherwise be read as
    another option instead of as the value.
    """
    flags = [f"--sarif={sarif_path}"] if sarif_path else []
    if junit_path:
        flags.append(f"--junit={junit_path}")
    if fail_on:
        flags.append(f"--fail-on={fail_on}")
    return flags


def run_audit(
    target: str, version: str, extra_args: list[str], sarif_path: str = "", junit_path: str = "", fail_on: str = ""
) -> tuple[int, str, str]:
    """Run ``uvx mcpscore[@version] <target> --json`` plus the input flags, and capture its output.

    Returns:
        (exit_code, stdout, stderr). mcpscore writes the JSON report to stdout
        and logs to stderr; a non-zero exit means it could not audit (e.g.
        connection failure, exit code 2). With ``sarif_path`` or ``junit_path``,
        the CLI writes the file itself, before its gates run.

    """
    spec = f"mcpscore@{version}" if version else "mcpscore"
    cmd = ["uvx", spec, target, "--json", *input_flags(sarif_path, junit_path, fail_on), *extra_args]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False, env=audit_env())
    return result.returncode, result.stdout, result.stderr


def _names_option(arg: str, option: str, shortest: str) -> bool:
    """Whether a CLI argument is *option*, ``option=…``, or an abbreviation argparse resolves to it.

    argparse matches option prefixes, so ``--sa=x`` already sets ``--sarif``.
    *shortest* is the shortest prefix no other mcpscore option shares.
    """
    name = arg.split("=", 1)[0]
    return len(name) >= len(shortest) and option.startswith(name)


def _names_sarif_option(arg: str) -> bool:
    """Whether a CLI argument sets ``--sarif`` (``--stdio`` and ``--smoke`` make ``--s`` ambiguous)."""
    return _names_option(arg, "--sarif", "--sa")


def _names_junit_option(arg: str) -> bool:
    """Whether a CLI argument sets ``--junit`` (``--json`` makes ``--j`` ambiguous)."""
    return _names_option(arg, "--junit", "--ju")


def _names_fail_on_option(arg: str) -> bool:
    """Whether a CLI argument sets ``--fail-on`` (``--fail-under`` makes ``--fail-`` ambiguous)."""
    return _names_option(arg, "--fail-on", "--fail-o")


def failed_at_or_above(report: dict, threshold: str) -> list[str]:
    """The ids of failed rules counted in the score with a severity at or above *threshold*.

    Mirrors the CLI's ``--fail-on``: readiness results count only when the
    report says they are counted in the main score.
    """
    readiness = report.get("readiness") or {}
    counted = list(report.get("results") or [])
    if readiness.get("counted_in_main"):
        counted.extend(readiness.get("results") or [])
    allowed = SEVERITIES[: SEVERITIES.index(threshold.upper()) + 1]
    return [r.get("rule_id", "?") for r in counted if not r.get("passed") and r.get("severity") in allowed]


def unrecognized_flags(stderr: str, flags: list[str]) -> list[str]:
    """The *flags* an older engine rejected as unrecognized arguments, judged from its usage error."""
    for line in stderr.splitlines():
        _, marker, rest = line.partition("unrecognized arguments:")
        if marker:
            listed = f" {rest.strip()} "
            return [flag for flag in flags if f" {flag} " in listed]
    return []


def percentage(score: int, max_score: int) -> int:
    """Score as an integer percentage; 0 when there is nothing to score."""
    if max_score <= 0:
        return 0
    return round(score / max_score * 100)


def evaluate_gate(report: dict, min_score: str, min_readiness: str) -> list[str]:
    """Return the reasons the audit fails the configured thresholds (empty = pass).

    Thresholds are integer percentages passed as strings; an empty string
    disables that gate. A partial audit always fails ``min-score``, as it fails
    the CLI's ``--fail-under``: its score covers only the observable surface.
    The readiness axis is only gated when the server was actually assessed for
    readiness (``readiness.max_score > 0``).
    """
    failures: list[str] = []

    main_pct = percentage(report["score"], report["max_score"])
    if min_score:
        threshold = int(min_score)
        if report.get("partial"):
            reason = report.get("partial_reason")
            failures.append(
                f"min-score {threshold}: this was a partial audit; its score covers only the observable "
                f"surface and cannot demonstrate the threshold.{f' {reason}' if reason else ''} "
                "In this action, the credential goes in MCPSCORE_TOKEN or a header in `args`."
            )
        elif main_pct < threshold:
            failures.append(
                f"score {report['score']}/{report['max_score']} ({main_pct}%) is below the required {threshold}%"
            )

    if min_readiness:
        readiness = report.get("readiness", {})
        readiness_max = readiness.get("max_score", 0)
        if readiness_max > 0:
            readiness_pct = percentage(readiness.get("score", 0), readiness_max)
            threshold = int(min_readiness)
            if readiness_pct < threshold:
                failures.append(
                    f"readiness {readiness.get('score', 0)}/{readiness_max} ({readiness_pct}%) "
                    f"is below the required {threshold}%"
                )

    return failures


def _severity_table(report: dict) -> str:
    by_severity = report["summary"]["by_severity"]
    order = ["CRITICAL", "HIGH", "MEDIUM", "LOW"]
    header = "| | " + " | ".join(order) + " |"
    divider = "|---|" + "|".join(["---"] * len(order)) + "|"
    passed = "| ✅ passed | " + " | ".join(str(by_severity.get(s, {}).get("passed", 0)) for s in order) + " |"
    failed = "| ❌ failed | " + " | ".join(str(by_severity.get(s, {}).get("failed", 0)) for s in order) + " |"
    return "\n".join([header, divider, passed, failed])


def _plain_markdown(value: str) -> str:
    """Render report text literally without active Markdown, HTML or mentions."""
    text = " ".join(value.split())
    delimiter = _fence(text)
    return delimiter + " " + text + " " + delimiter


def _fence(text: str) -> str:
    """A backtick run one longer than the longest in *text*, found in one pass."""
    return "`" * (max((len(run) for run in _BACKTICKS_RE.findall(text)), default=0) + 1)


def _code(value: object) -> str:
    """Render a report value as one short inline code span that cannot open Markdown, HTML, links or mentions.

    Backticks become apostrophes and the value is cut at ``CODE_LIMIT`` characters, so a single-backtick span always
    holds it and no renderer limit on long spans or fences applies.
    """
    text = " ".join(str(value).split()).replace("`", "'") or "?"
    if len(text) > CODE_LIMIT:
        text = text[: CODE_LIMIT - 1] + "…"
    return f"`{text}`"


def _word(value: object) -> str:
    """A version or era as plain text when it cannot render as a link or Markdown, else as inline code."""
    text = str(value)
    return text if _WORD_RE.fullmatch(text) and not _HASH_RE.search(text) else _code(text)


def _severity(value: object) -> str:
    """A rule severity as the report gives it, or ``?`` when it is not one of mcpscore's."""
    return value if isinstance(value, str) and value in SEVERITIES else "?"


def _escape_command(value: str) -> str:
    """Escape a workflow-command message so a line break in it cannot start another command."""
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def error(message: str) -> None:
    """Print *message* as one ``::error::`` workflow command."""
    print(f"::error::{_escape_command(message)}")


def _failed_rules_section(report: dict) -> str:
    failed = [(r, False) for r in report["results"] if not r["passed"]]
    readiness = report.get("readiness") or {}
    failed.extend((r, True) for r in readiness.get("results", []) if not r["passed"])
    if not failed:
        return "All checks passed. 🎉"
    items = []
    for result, is_readiness in failed:
        label = ""
        if is_readiness:
            label = " — readiness, " + ("counted in score" if readiness.get("counted_in_main") else "informative")
        item = f"- {_code(result.get('rule_id', '?'))} ({_severity(result.get('severity'))}){label}"
        message = result.get("message")
        if isinstance(message, str) and message.strip():
            item += "\n  " + _plain_markdown(message)
        hint = result.get("suggested_fix")
        if isinstance(hint, str) and hint.strip():
            item += "\n  **Fix:** " + _plain_markdown(hint)
        items.append(item)
    readiness_failed = sum(is_readiness for _, is_readiness in failed)
    main_failed = len(failed) - readiness_failed
    summary = f"{main_failed} failed check(s)"
    if readiness_failed:
        summary = (f"{main_failed} main check(s) failed; " if main_failed else "") + (
            f"{readiness_failed} readiness check(s) failed"
        )
    return f"<details><summary>{summary}</summary>\n\n" + "\n".join(items) + "\n\n</details>"


def _blocking_lines(report: dict) -> list[str]:
    """Markdown lines listing the report's ``blocking_failures`` (counted HIGH and CRITICAL failures), or none.

    Placed above the score breakdown so a reader sees them before the number.
    Reports from engines before 1.35.0 have no such field.
    """
    blocking = report.get("blocking_failures")
    if not isinstance(blocking, list) or not blocking:
        return []
    items = ", ".join(
        f"{_code(item.get('rule_id', '?'))} ({_severity(item.get('severity'))})"
        for item in blocking
        if isinstance(item, dict)
    )
    plural = "s" if len(blocking) != 1 else ""
    return [f"**Blocking failures:** {len(blocking)} failed rule{plural} at HIGH or above: {items}", ""]


def _config_lines(report: dict) -> list[str]:
    """Markdown lines describing an applied ``mcpscore.toml`` (the report's ``config`` block), or none.

    A configured score is the score under the repository's own policy; the
    comment says so, and which rules the gate tripped on, so nobody reads the
    number as the canonical one the badge shows.
    """
    block = report.get("config")
    if not block:
        return []
    off, reranked = len(block.get("disabled", [])), len(block.get("reranked", {}))
    parts = [f"{off} rule{'s' if off != 1 else ''} off"] if off else []
    if reranked:
        parts.append(f"{reranked} re-ranked")
    # The report is another program's output; read the gate defensively so a
    # partial block degrades to a vaguer line rather than a crashed comment.
    gate = block.get("gate") or {}
    fail_on = gate.get("fail_on", "?")
    if gate:
        parts.append(f"gate at {_severity(fail_on)}")
    source = _code(block.get("source", "mcpscore.toml"))
    lines = [f"**Config:** {source} — {', '.join(parts) if parts else 'no overrides'}"]
    failed_ids = gate.get("failed") or []
    if failed_ids:
        failed = ", ".join(_code(rule_id) for rule_id in failed_ids)
        lines.append(f"**Gate failed:** {len(failed_ids)} rule(s) at or above {_severity(fail_on)}: {failed}")
    lines.append("")
    return lines


def build_report_markdown(report: dict) -> str:
    """Render the human-readable report body (shared by the PR comment and job summary)."""
    score = report["score"]
    max_score = report["max_score"]
    pct = percentage(score, max_score)
    spec = report.get("spec", {})
    readiness = report.get("readiness", {})

    lines = [
        f"## 🔦 mcpscore — {score}/{max_score} ({pct}%)",
        "",
        f"**Target:** {_code(report.get('target', '?'))}  ·  "
        f"**Spec:** {_word(spec.get('negotiated_version', 'unknown'))} ({_word(spec.get('era', 'unknown'))})",
        "",
        *_blocking_lines(report),
        *_config_lines(report),
        _severity_table(report),
        "",
    ]

    readiness_max = readiness.get("max_score", 0)
    if readiness_max > 0:
        readiness_pct = percentage(readiness.get("score", 0), readiness_max)
        # Since mcpscore 1.1.0 a server on the modern lifecycle has these points
        # counted in score/max_score; the report says which (older engines
        # never counted them, so a missing key reads as not counted).
        counted = (
            "counted in the main score"
            if readiness.get("counted_in_main")
            else "informative, not counted in the main score"
        )
        lines.append(
            f"**Readiness for MCP {_word(spec.get('readiness_target', '?'))}:** "
            f"{readiness.get('score', 0)}/{readiness_max} ({readiness_pct}%) — {counted}."
        )
        lines.append("")

    lines.append(_failed_rules_section(report))
    lines.append("")
    lines.append(
        f"<sub>mcpscore {_word(report.get('mcpscore_version', '?'))} · "
        f"[docs](https://docs.mcpscore.dev) · [methodology](https://docs.mcpscore.dev/methodology)</sub>"
    )
    return "\n".join(lines)


# Exit codes that mean the audit completed and a gate the CLI itself enforces
# failed: 3 for --fail-under / --fail-under-readiness / --fail-on / a configured
# [gate], 4 for a --smoke check. The report is still on stdout and must still be
# published; the job fails afterwards with the reason.
CLI_GATE_EXIT_CODES = (3, 4)


GATE_FAILED_PREFIX = "Gate failed — "
"""How the CLI starts each failed-gate line it logs to stderr."""


def engine_gate_lines(stderr: str, label: str) -> list[str]:
    """The CLI's own failed-gate lines that begin with *label*, as logged to stderr.

    The CLI judges its severity gates on the audit's results, and logs these
    lines unredacted; the JSON report has supplied credentials redacted, and a
    credential can equal a severity name, which hides those rules from it.
    """
    lines = []
    for line in stderr.splitlines():
        _, marker, failure = line.partition(GATE_FAILED_PREFIX)
        if marker and failure.startswith(label):
            lines.append(failure.strip())
    return lines


def cli_gate_failures(report: dict, code: int, fail_on: str = "", stderr: str = "") -> list[str]:
    """Explain a CLI gate exit (3 or 4) so the job's error names the rules.

    ``fail-on`` takes the CLI's own gate line from *stderr*, and rebuilds it
    from the report only when that line is missing.
    """
    if code == 3:
        reasons = []
        if fail_on:
            label = f"--fail-on {fail_on.lower()}"
            engine = engine_gate_lines(stderr, f"{label}:")
            failed = failed_at_or_above(report, fail_on)
            if engine:
                reasons.extend(f"mcpscore {line}" for line in engine)
            elif failed:
                partial = " (partial audit: only the checks that ran were judged)" if report.get("partial") else ""
                plural = "s" if len(failed) != 1 else ""
                reasons.append(
                    f"mcpscore {label}: {len(failed)} failed rule{plural} at or above {fail_on.upper()}: "
                    f"{', '.join(failed)}{partial}"
                )
        gate = (report.get("config") or {}).get("gate") or {}
        failed_ids = gate.get("failed") or []
        if failed_ids:
            reasons.append(
                f"mcpscore [gate] fail_on = {gate.get('fail_on', '?')}: failed rule(s) {', '.join(failed_ids)}"
            )
        return reasons or ["mcpscore exited 3: a --fail-under or --fail-on gate passed through `args` was not met"]
    if code == 4:
        checks = (report.get("smoke") or {}).get("checks") or []
        failed = [c.get("check_id", "?") for c in checks if c.get("verdict") == "fail"]
        return [f"mcpscore --smoke: failed check(s) {', '.join(failed) if failed else '(see the report)'}"]
    return []


def build_comment(report: dict) -> str:
    """The PR-comment body: the report markdown plus the find-and-update marker."""
    return f"{build_report_markdown(report)}\n{COMMENT_MARKER}"


def set_outputs(report: dict) -> None:
    """Write action outputs to the ``GITHUB_OUTPUT`` file for downstream steps."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    readiness = report.get("readiness", {})
    outputs = {
        "score": report["score"],
        "max-score": report["max_score"],
        "percentage": percentage(report["score"], report["max_score"]),
        "readiness-score": readiness.get("score", 0),
        "readiness-max": readiness.get("max_score", 0),
        "readiness-percentage": percentage(readiness.get("score", 0), readiness.get("max_score", 0)),
        "era": report.get("spec", {}).get("era", ""),
        "negotiated-version": report.get("spec", {}).get("negotiated_version", ""),
    }
    with Path(output_path).open("a", encoding="utf-8") as f:
        for key, value in outputs.items():
            f.write(_output_entry(key, str(value)))


def _output_entry(key: str, value: str) -> str:
    """One ``GITHUB_OUTPUT`` entry in the delimiter form, so a line break in *value* cannot add another key.

    The delimiter is random per entry, as in ``@actions/core``, and never part of the value.
    """
    delimiter = f"ghadelimiter_{uuid.uuid4()}"
    while delimiter in value:
        delimiter = f"ghadelimiter_{uuid.uuid4()}"
    return f"{key}<<{delimiter}\n{value}\n{delimiter}\n"


def write_job_summary(report: dict) -> None:
    """Append the report to the GitHub Actions job summary (always, no token needed)."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with Path(summary_path).open("a", encoding="utf-8") as f:
        f.write(build_report_markdown(report) + "\n")


def _pr_number() -> int | None:
    """The pull-request number for the current event, or None if not a PR event."""
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if not event_path or not Path(event_path).is_file():
        return None
    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    pull_request = event.get("pull_request")
    if isinstance(pull_request, dict) and isinstance(pull_request.get("number"), int):
        return pull_request["number"]
    return None


def _api_request(url: str, token: str, method: str = "GET", body: dict | None = None) -> object:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)  # noqa: S310 — fixed api.github.com host
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return json.loads(response.read().decode())


def post_or_update_comment(report: dict, token: str) -> None:
    """Create the mcpscore PR comment, or update the existing one in place.

    Best-effort: a missing token, insufficient permissions, or a non-PR event
    is logged and skipped — commenting must never fail the gate.
    """
    number = _pr_number()
    if number is None:
        print("Not a pull_request event; skipping comment.")
        return
    if not token:
        print("No github-token provided; skipping comment.")
        return

    repo = os.environ["GITHUB_REPOSITORY"]
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    body = build_comment(report)

    try:
        existing = _api_request(f"{api}/repos/{repo}/issues/{number}/comments?per_page=100", token)
        mine = (
            next((c for c in existing if COMMENT_MARKER in c.get("body", "")), None)
            if isinstance(existing, list)
            else None
        )
        if mine is not None:
            _api_request(f"{api}/repos/{repo}/issues/comments/{mine['id']}", token, method="PATCH", body={"body": body})
            print(f"Updated PR comment #{mine['id']}.")
        else:
            _api_request(f"{api}/repos/{repo}/issues/{number}/comments", token, method="POST", body={"body": body})
            print("Created PR comment.")
    except (urllib.error.URLError, KeyError, ValueError) as e:
        print(f"Could not post PR comment (non-fatal): {e}")


def comment_enabled() -> bool:
    """Whether the ``comment`` input asks for a PR comment: ``true`` in any case, surrounding whitespace ignored."""
    return env("comment", "true").lower() == "true"


def write_comment_output() -> int:
    """Write ``comment=true|false`` to ``GITHUB_OUTPUT``, so action.yml gates the token on the same parsing."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        print("::error::GITHUB_OUTPUT is not set")
        return 1
    with Path(output_path).open("a", encoding="utf-8") as f:
        f.write(_output_entry("comment", "true" if comment_enabled() else "false"))
    return 0


def main() -> int:
    """Run the audit, publish results, and apply the gates. Returns the exit code."""
    target = env("target")
    if not target:
        error("'target' input is required")
        return 1

    version = env("version")
    extra_args = env("args").split()
    sarif_path = env("sarif-path")
    junit_path = env("junit-path")
    fail_on = env("fail-on").lower()
    if fail_on and fail_on.upper() not in SEVERITIES:
        error(f"'fail-on' must be one of critical, high, medium or low, not '{fail_on}'")
        return 1
    if fail_on and any(_names_fail_on_option(arg) for arg in extra_args):
        # argparse keeps the last occurrence, so the job would gate on a severity the input does not say.
        error("'fail-on' and a `--fail-on` in `args` set two thresholds; keep one (prefer the input)")
        return 1
    if junit_path == "-":
        error("'junit-path' must be a file path, not '-' (stdout carries the JSON report)")
        return 1
    if junit_path and any(_names_junit_option(arg) for arg in extra_args):
        error("'junit-path' and a `--junit` in `args` name two files; keep one (prefer the input)")
        return 1
    if sarif_path == "-":
        # stdout carries the JSON report this action parses; the CLI refuses
        # the combination too, but the message here names the input.
        error("'sarif-path' must be a file path, not '-' (stdout carries the JSON report)")
        return 1
    if sarif_path and any(_names_sarif_option(arg) for arg in extra_args):
        # argparse keeps the last occurrence, so a `--sarif` in `args` would
        # silently redirect the file away from the path the upload step reads.
        error("'sarif-path' and a `--sarif` in `args` name two files; keep one (prefer the input)")
        return 1
    report_path = Path(env("report-path", "mcpscore-report.json"))
    if sarif_path and Path(sarif_path).resolve() == report_path.resolve():
        # The CLI writes the SARIF first and this action writes the JSON report
        # after; one path for both would leave plain JSON where the upload looks.
        error("'sarif-path' and 'report-path' name the same file; give the SARIF its own path")
        return 1
    if junit_path and Path(junit_path).resolve() == report_path.resolve():
        error("'junit-path' and 'report-path' name the same file; give the JUnit XML its own path")
        return 1
    if junit_path and sarif_path and Path(junit_path).resolve() == Path(sarif_path).resolve():
        error("'junit-path' and 'sarif-path' name the same file; give each its own path")
        return 1
    # The CLI writes these files only after an audit completes. Without this,
    # a connection failure would leave an earlier step's file in place and an
    # upload guarded by hashFiles() would ship stale findings as new.
    for name, path in (("sarif-path", sarif_path), ("junit-path", junit_path)):
        if not path:
            continue
        try:
            Path(path).unlink(missing_ok=True)
        except OSError as e:
            error(f"'{name}' {path} cannot be replaced: {e}")
            return 1
    code, stdout, stderr = run_audit(target, version, extra_args, sarif_path, junit_path, fail_on)

    if not stdout.strip() or (code != 0 and code not in CLI_GATE_EXIT_CODES):
        error(f"mcpscore could not audit {target} (exit {code})")
        # Only the tokens this action injected: a stray `--sariffoo` in `args`
        # is the CLI's own usage error, not a version problem.
        requirements = {
            f"--sarif={sarif_path}": ("sarif-path", SARIF_MIN_VERSION),
            f"--junit={junit_path}": ("junit-path", JUNIT_MIN_VERSION),
            f"--fail-on={fail_on}": ("fail-on", FAIL_ON_MIN_VERSION),
        }
        for flag in unrecognized_flags(stderr, input_flags(sarif_path, junit_path, fail_on)):
            name, minimum = requirements[flag]
            error(f"'{name}' needs mcpscore {minimum} or later; set `version` to it or leave it empty")
        sys.stderr.write(stderr)
        return 1

    try:
        report = json.loads(stdout)
    except json.JSONDecodeError:
        error("mcpscore did not emit a valid JSON report")
        sys.stderr.write(stdout)
        return 1

    report_path.write_text(stdout, encoding="utf-8")
    set_outputs(report)
    write_job_summary(report)

    if comment_enabled():
        post_or_update_comment(report, env("github-token"))

    pct = percentage(report["score"], report["max_score"])
    # Only a plain word reaches the log: the runner also reads "##[command]" anywhere in a line.
    era = report.get("spec", {}).get("era")
    era = era if isinstance(era, str) and _WORD_RE.fullmatch(era) else "unknown"
    print(f"mcpscore: {report['score']}/{report['max_score']} ({pct}%), era {era}")

    failures = evaluate_gate(report, env("min-score"), env("min-readiness")) + cli_gate_failures(
        report, code, fail_on, stderr
    )
    for reason in failures:
        error(reason)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(write_comment_output() if sys.argv[1:] == ["--comment-output"] else main())
