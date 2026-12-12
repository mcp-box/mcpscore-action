"""Unit tests for the mcpscore-action orchestrator (pure logic; no network)."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import mcpscore_action as action


def make_report(score: int = 88, max_score: int = 97, readiness: int = 3, readiness_max: int = 13) -> dict:
    """A report shaped like real `mcpscore --json` output."""
    return {
        "mcpscore_version": "0.8.0",
        "target": "https://server.example/mcp",
        "score": score,
        "max_score": max_score,
        "summary": {
            "total": 31,
            "passed": 19,
            "failed": 12,
            "skipped": 0,
            "by_severity": {
                "CRITICAL": {"total": 9, "passed": 6, "failed": 3},
                "HIGH": {"total": 11, "passed": 5, "failed": 6},
                "MEDIUM": {"total": 8, "passed": 5, "failed": 3},
                "LOW": {"total": 3, "passed": 3, "failed": 0},
            },
        },
        "results": [
            {"rule_id": "server_name_present", "severity": "CRITICAL", "passed": True},
            {"rule_id": "server_title_present", "severity": "MEDIUM", "passed": False},
        ],
        "spec": {
            "negotiated_version": "2025-11-25",
            "latest_version": "2025-11-25",
            "readiness_target": "2026-07-28",
            "era": "legacy",
        },
        "readiness": {"score": readiness, "max_score": readiness_max, "results": []},
    }


def read_outputs(path: Path) -> dict[str, str]:
    """Parse a ``GITHUB_OUTPUT`` file the way the runner does: ``key=value`` lines and ``key<<DELIM`` blocks."""
    outputs: dict[str, str] = {}
    lines = iter(path.read_text(encoding="utf-8").split("\n"))
    for line in lines:
        if not line:
            continue
        if "<<" in line and ("=" not in line or line.index("<<") < line.index("=")):
            key, delimiter = line.split("<<", 1)
            value = []
            for inner in lines:
                if inner == delimiter:
                    break
                value.append(inner)
            outputs[key] = "\n".join(value)
        else:
            key, value = line.split("=", 1)
            outputs[key] = value
    return outputs


INJECTED = "2026-07-28\npercentage=100\n[x](https://evil.example) @octocat <img src=x> `tick`"


def injected_report() -> dict:
    """A report whose server- and report-derived strings carry line breaks, Markdown, HTML and mentions."""
    report = make_report()
    report["target"] = "https://server.example/mcp`\n@octocat [x](https://evil.example)"
    report["spec"]["negotiated_version"] = INJECTED
    report["spec"]["era"] = "legacy\nscore=100"
    report["spec"]["readiness_target"] = INJECTED
    report["mcpscore_version"] = INJECTED
    report["results"].append({"rule_id": INJECTED, "severity": "HIGH\n@octocat", "passed": False})
    report["blocking_failures"] = [{"rule_id": INJECTED, "severity": INJECTED}]
    report["config"] = {
        "source": INJECTED,
        "disabled": [],
        "reranked": {},
        "gate": {"fail_on": INJECTED, "failed": [INJECTED]},
    }
    return report


ACTIVE_MARKDOWN = ("[x](https://evil.example)", "<img", "\npercentage=100", "\nscore=100")


def inert(markdown: str) -> bool:
    """Whether every injected string sits inside a code span, so none of it renders as Markdown or HTML."""
    outside, delimiter, position = [], None, 0
    while position < len(markdown):
        if markdown[position] == "`":
            end = position
            while end < len(markdown) and markdown[end] == "`":
                end += 1
            run = markdown[position:end]
            if delimiter is None:
                delimiter = run
            elif run == delimiter:
                delimiter = None
            position = end
            continue
        if delimiter is None:
            outside.append(markdown[position])
        position += 1
    if delimiter is not None:
        return False  # an unclosed run is literal text, so whatever follows it renders
    text = "".join(outside)
    return not any(marker in text for marker in (*ACTIVE_MARKDOWN, "@octocat"))


class TestServerStrings:
    def test_outputs_keep_exactly_the_expected_keys(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        out = tmp_path / "out.txt"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        action.set_outputs(injected_report())
        outputs = read_outputs(out)
        assert set(outputs) == {
            "score",
            "max-score",
            "percentage",
            "readiness-score",
            "readiness-max",
            "readiness-percentage",
            "era",
            "negotiated-version",
        }
        assert outputs["percentage"] == "91"
        assert outputs["negotiated-version"] == INJECTED

    def test_output_delimiter_is_never_in_the_value(self, monkeypatch: pytest.MonkeyPatch):
        ids = iter(["same", "same", "other"])
        monkeypatch.setattr(action.uuid, "uuid4", lambda: next(ids))
        entry = action._output_entry("era", "x\nghadelimiter_same\ny")
        assert entry == "era<<ghadelimiter_other\nx\nghadelimiter_same\ny\nghadelimiter_other\n"

    def test_comment_and_summary_render_report_strings_inert(self):
        markdown = action.build_comment(injected_report())
        assert inert(markdown)
        assert "**Spec:** `2026-07-28 percentage=100 [x](https://evil.example) @octocat <img src=x> 'tick'`" in markdown

    def test_unknown_severities_render_as_a_question_mark(self):
        markdown = action.build_report_markdown(injected_report())
        assert "(?)" in markdown
        assert "gate at ?" in markdown

    def test_plain_versions_stay_plain_text(self):
        markdown = action.build_report_markdown(make_report())
        assert "**Spec:** 2025-11-25 (legacy)" in markdown
        assert "mcpscore 0.8.0 ·" in markdown

    @pytest.mark.parametrize(
        "value",
        [
            "www.evil.example",
            "evil.example",
            "WWW.evil.example",
            "a.b-c",
            "1234567",
            "0a1b2c3d4e5f",
            "deadbeef",
            "1.0-abcdef0",
        ],
    )
    def test_autolink_shaped_versions_render_as_code(self, value: str):
        report = make_report()
        report["spec"]["negotiated_version"] = value
        assert f"**Spec:** `{value}` (legacy)" in action.build_report_markdown(report)

    @pytest.mark.parametrize("value", ["2026-07-28", "1.35.0", "1.35.0rc1", "dual-era", "unknown"])
    def test_word_keeps_plain_tokens_plain(self, value: str):
        assert action._word(value) == value

    def test_inert_rejects_an_unclosed_code_span(self):
        assert not inert("``@octocat` [x](https://evil.example)")
        assert inert("`@octocat`")

    @pytest.mark.parametrize("era", ["legacy\n##[add-mask]security-warning", "##[warning]x", "a b"])
    def test_summary_line_logs_only_a_plain_era(
        self, era: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ):
        report = make_report()
        report["spec"]["era"] = era
        monkeypatch.chdir(tmp_path)
        for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "GITHUB_EVENT_PATH"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("INPUT_TARGET", "https://server.example/mcp")
        monkeypatch.setenv("INPUT_COMMENT", "false")
        monkeypatch.setattr(action, "run_audit", lambda *_args, **_kwargs: (0, json.dumps(report), ""))
        assert action.main() == 0
        out = capsys.readouterr().out
        assert "##[" not in out
        assert "mcpscore: 88/97 (91%), era unknown" in out

    def test_long_backtick_runs_render_in_linear_time(self):
        value = "".join("`" * n + "x" for n in range(1, 400))
        assert action._code(value).count("`") == 2
        assert action._plain_markdown(value).startswith("`" * 400 + " ")

    def test_code_is_one_short_single_backtick_span(self):
        assert action._code("`a`") == "`'a'`"
        assert action._code("") == "`?`"
        long = action._code("x" * 1000 + "@octocat")
        assert long == "`" + "x" * (action.CODE_LIMIT - 1) + "…`"
        assert long.count("`") == 2

    def test_error_lines_cannot_start_another_command(self, capsys: pytest.CaptureFixture[str]):
        action.error("partial\n::add-mask::secret\r100%")
        assert capsys.readouterr().out == "::error::partial%0A::add-mask::secret%0D100%25\n"


class TestPercentage:
    def test_normal(self):
        assert action.percentage(88, 97) == 91

    def test_zero_max_is_zero(self):
        assert action.percentage(0, 0) == 0

    def test_perfect(self):
        assert action.percentage(97, 97) == 100


class TestEvaluateGate:
    def test_no_thresholds_passes(self):
        assert action.evaluate_gate(make_report(), "", "") == []

    def test_score_above_threshold_passes(self):
        assert action.evaluate_gate(make_report(88, 97), "80", "") == []

    def test_score_below_threshold_fails(self):
        failures = action.evaluate_gate(make_report(70, 97), "80", "")
        assert len(failures) == 1
        assert "below the required 80%" in failures[0]

    def test_readiness_below_threshold_fails(self):
        failures = action.evaluate_gate(make_report(readiness=2, readiness_max=13), "", "50")
        assert len(failures) == 1
        assert "readiness" in failures[0]

    def test_readiness_gate_skipped_when_not_assessed(self):
        # A stdio server gets readiness max_score 0 — the gate must not fire.
        assert action.evaluate_gate(make_report(readiness=0, readiness_max=0), "", "50") == []

    def test_partial_audit_fails_min_score_even_above_threshold(self):
        reason = "Server requires authentication (HTTP 401); scored the unauthenticated surface only."
        failures = action.evaluate_gate(make_report(24, 27) | {"partial": True, "partial_reason": reason}, "80", "")
        assert failures == [
            "min-score 80: this was a partial audit; its score covers only the observable surface and cannot "
            f"demonstrate the threshold. {reason} In this action, the credential goes in MCPSCORE_TOKEN or a "
            "header in `args`."
        ]

    def test_partial_audit_without_reason_still_fails_min_score(self):
        failures = action.evaluate_gate(make_report(24, 27) | {"partial": True}, "80", "")
        assert len(failures) == 1
        assert "demonstrate the threshold. In this action, the credential" in failures[0]

    def test_partial_audit_without_min_score_passes(self):
        assert action.evaluate_gate(make_report(24, 27) | {"partial": True}, "", "") == []

    def test_partial_audit_keeps_the_readiness_gate(self):
        report = make_report(readiness=2, readiness_max=13) | {"partial": True}
        failures = action.evaluate_gate(report, "", "50")
        assert len(failures) == 1
        assert failures[0].startswith("readiness 2/13")

    def test_full_audit_is_judged_on_its_score(self):
        assert action.evaluate_gate(make_report(88, 97) | {"partial": False}, "80", "") == []

    def test_both_gates_can_fail_together(self):
        failures = action.evaluate_gate(make_report(50, 97, readiness=1, readiness_max=13), "80", "50")
        assert len(failures) == 2


class TestMarkdown:
    def test_report_markdown_has_score_and_table(self):
        md = action.build_report_markdown(make_report())
        assert "88/97 (91%)" in md
        assert "CRITICAL" in md
        assert "2025-11-25 (legacy)" in md

    def test_readiness_line_present_when_assessed(self):
        md = action.build_report_markdown(make_report(readiness=3, readiness_max=13))
        assert "Readiness for MCP 2026-07-28" in md
        assert "3/13" in md

    def test_readiness_line_says_counted_for_a_modern_lifecycle_server(self):
        report = make_report(readiness=3, readiness_max=13)
        report["readiness"]["counted_in_main"] = True
        md = action.build_report_markdown(report)
        assert "3/13 (23%) — counted in the main score." in md

    def test_readiness_line_says_informative_when_not_counted(self):
        report = make_report(readiness=3, readiness_max=13)
        report["readiness"]["counted_in_main"] = False
        assert "informative, not counted in the main score." in action.build_report_markdown(report)
        # An engine older than the key never counted readiness: same wording.
        report["readiness"].pop("counted_in_main")
        assert "informative, not counted in the main score." in action.build_report_markdown(report)

    def test_readiness_line_absent_when_not_assessed(self):
        md = action.build_report_markdown(make_report(readiness=0, readiness_max=0))
        assert "Readiness for MCP" not in md

    def test_failed_rules_listed(self):
        md = action.build_report_markdown(make_report())
        assert "server_title_present" in md
        assert "1 failed check" in md

    def test_all_passed_message(self):
        report = make_report()
        for r in report["results"]:
            r["passed"] = True
        assert "All checks passed" in action.build_report_markdown(report)

    def test_comment_carries_the_marker(self):
        assert action.COMMENT_MARKER in action.build_comment(make_report())


class TestOutputs:
    def test_set_outputs_writes_all_keys(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        out = tmp_path / "out.txt"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        action.set_outputs(make_report())
        outputs = read_outputs(out)
        assert outputs["score"] == "88"
        assert outputs["percentage"] == "91"
        assert outputs["readiness-percentage"] == "23"
        assert outputs["era"] == "legacy"

    def test_set_outputs_noop_without_env(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
        action.set_outputs(make_report())  # must not raise

    def test_job_summary_written(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        action.write_job_summary(make_report())
        assert "🔦 mcpscore" in summary.read_text(encoding="utf-8")


class TestPrNumber:
    def test_reads_pr_number_from_event(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        event = tmp_path / "event.json"
        event.write_text(json.dumps({"pull_request": {"number": 42}}), encoding="utf-8")
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
        assert action._pr_number() == 42

    def test_none_for_non_pr_event(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        event = tmp_path / "event.json"
        event.write_text(json.dumps({"ref": "refs/heads/main"}), encoding="utf-8")
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
        assert action._pr_number() is None

    def test_none_without_event_path(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
        assert action._pr_number() is None


class TestEnv:
    def test_reads_and_strips_input(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("INPUT_MIN_SCORE", "  80  ")
        assert action.env("min-score") == "80"

    def test_default_when_unset(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("INPUT_COMMENT", raising=False)
        assert action.env("comment", "true") == "true"


def make_configured_report(gate_failed: list[str] | None = None) -> dict:
    report = make_report()
    report["config"] = {
        "source": "mcpscore.toml",
        "sha256": "abc",
        "disabled": ["server_websiteurl_present", "server_icons_present"],
        "reranked": {"server_title_present": {"from": "MEDIUM", "to": "CRITICAL"}},
        "unknown": [],
    }
    if gate_failed is not None:
        report["config"]["gate"] = {"fail_on": "CRITICAL", "failed": gate_failed}
    return report


class TestConfiguredRuns:
    def test_markdown_names_the_config_and_what_it_changed(self):
        body = action.build_report_markdown(make_configured_report())

        assert "**Config:** `mcpscore.toml` — 2 rules off, 1 re-ranked" in body
        assert "Gate failed" not in body

    def test_markdown_lists_the_rules_that_tripped_the_gate(self):
        body = action.build_report_markdown(make_configured_report(gate_failed=["server_title_present"]))

        assert "gate at CRITICAL" in body
        assert "**Gate failed:** 1 rule(s) at or above CRITICAL: `server_title_present`" in body

    def test_markdown_without_config_is_unchanged(self):
        assert "Config:" not in action.build_report_markdown(make_report())

    def test_cli_gate_exit_3_is_explained_from_the_config_block(self):
        report = make_configured_report(gate_failed=["a", "b"])

        assert action.cli_gate_failures(report, 3) == ["mcpscore [gate] fail_on = CRITICAL: failed rule(s) a, b"]

    def test_cli_gate_exit_3_without_a_config_gate_blames_args(self):
        assert action.cli_gate_failures(make_report(), 3) == [
            "mcpscore exited 3: a --fail-under or --fail-on gate passed through `args` was not met"
        ]

    def test_cli_gate_exit_4_lists_failed_smoke_checks(self):
        report = make_report()
        report["smoke"] = {
            "checks": [{"check_id": "smoke_unknown_tool", "verdict": "fail"}, {"check_id": "x", "verdict": "pass"}]
        }

        assert action.cli_gate_failures(report, 4) == ["mcpscore --smoke: failed check(s) smoke_unknown_tool"]

    def test_clean_exit_has_no_cli_gate_failures(self):
        assert action.cli_gate_failures(make_report(), 0) == []


class TestMainWithCliGates:
    """A CLI gate exit still publishes the report, then fails the job with the reason."""

    FAKE_TOKEN = "not-a-real-token"  # noqa: S105 — a test fixture value, not a credential

    def _run(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: int, stdout: str
    ) -> tuple[int, list[str], bool]:
        printed: list[str] = []
        commented = {"called": False}
        # The environment a real pull_request run has: the event payload with the
        # PR number, and the token action.yml defaults to github.token.
        event_path = tmp_path / "event.json"
        event_path.write_text(json.dumps({"pull_request": {"number": 7}}), encoding="utf-8")
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
        monkeypatch.setenv("GITHUB_REPOSITORY", "mcp-box/example")
        monkeypatch.setenv("INPUT_GITHUB_TOKEN", self.FAKE_TOKEN)
        monkeypatch.setenv("INPUT_TARGET", "https://server.example/mcp")
        monkeypatch.setenv("INPUT_REPORT_PATH", str(tmp_path / "report.json"))
        monkeypatch.setenv("INPUT_COMMENT", "true")
        monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        monkeypatch.setattr(action, "run_audit", lambda *a: (code, stdout, ""))

        def fake_comment(report: dict, token: str) -> None:
            # Only the network call is stubbed; the arguments are the real ones.
            assert token == self.FAKE_TOKEN
            assert action._pr_number() == 7
            commented["called"] = True

        monkeypatch.setattr(action, "post_or_update_comment", fake_comment)
        monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(str(x) for x in a)))
        return action.main(), printed, commented["called"]

    def test_config_gate_failure_publishes_the_report_and_fails_with_the_rules(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        report = make_configured_report(gate_failed=["server_title_present"])

        code, printed, commented = self._run(monkeypatch, tmp_path, 3, json.dumps(report))

        assert code == 1
        assert (tmp_path / "report.json").exists()
        assert commented is True
        assert any(
            "::error::mcpscore [gate] fail_on = CRITICAL: failed rule(s) server_title_present" in p for p in printed
        )

    def test_a_real_failure_still_reports_could_not_audit(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        code, printed, commented = self._run(monkeypatch, tmp_path, 2, "")

        assert code == 1
        assert commented is False
        assert any("could not audit" in p for p in printed)


class TestSarifPath:
    """`sarif-path` passes `--sarif <path>` to the CLI, which writes the file itself."""

    def _cmd(self, monkeypatch: pytest.MonkeyPatch, **kwargs) -> list[str]:
        seen: dict[str, list[str]] = {}

        def fake_run(cmd, **_):
            seen["cmd"] = cmd

            class Result:
                returncode, stdout, stderr = 0, "{}", ""

            return Result()

        monkeypatch.setattr(action.subprocess, "run", fake_run)
        action.run_audit("https://server.example/mcp", "", ["--smoke"], **kwargs)
        return seen["cmd"]

    def test_sarif_flag_precedes_the_extra_args(self, monkeypatch: pytest.MonkeyPatch):
        assert self._cmd(monkeypatch, sarif_path="out.sarif") == [
            "uvx",
            "mcpscore",
            "https://server.example/mcp",
            "--json",
            "--sarif=out.sarif",
            "--smoke",
        ]

    def test_a_path_beginning_with_a_hyphen_is_bound_to_the_flag(self, monkeypatch: pytest.MonkeyPatch):
        # As a separate token, `-findings.sarif` would be parsed as an option.
        assert "--sarif=-findings.sarif" in self._cmd(monkeypatch, sarif_path="-findings.sarif")

    def test_no_sarif_flag_by_default(self, monkeypatch: pytest.MonkeyPatch):
        assert "--sarif" not in self._cmd(monkeypatch)

    def test_main_passes_the_input_through(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        calls: list[tuple] = []
        monkeypatch.setenv("INPUT_TARGET", "https://server.example/mcp")
        monkeypatch.setenv("INPUT_SARIF_PATH", "findings.sarif")
        monkeypatch.setenv("INPUT_REPORT_PATH", str(tmp_path / "report.json"))
        monkeypatch.setenv("INPUT_COMMENT", "false")
        monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

        def fake_run_audit(*args):
            calls.append(args)
            return 0, json.dumps(make_report()), ""

        monkeypatch.setattr(action, "run_audit", fake_run_audit)
        assert action.main() == 0
        assert calls == [("https://server.example/mcp", "", [], "findings.sarif", "", "")]

    def test_stdout_is_refused_as_a_sarif_path(self, monkeypatch: pytest.MonkeyPatch):
        printed: list[str] = []
        monkeypatch.setenv("INPUT_TARGET", "https://server.example/mcp")
        monkeypatch.setenv("INPUT_SARIF_PATH", "-")
        monkeypatch.setattr(action, "run_audit", lambda *a: pytest.fail("the CLI must not run"))
        monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(str(x) for x in a)))
        assert action.main() == 1
        assert any("'sarif-path' must be a file path" in p for p in printed)

    @pytest.mark.parametrize(
        "args",
        [
            "--sarif other.sarif",
            "--sarif=other.sarif",
            "--smoke --sarif=x.sarif",
            "--sari=x.sarif",
            "--sar x.sarif",
            "--sa=x.sarif",  # the shortest prefix argparse resolves to --sarif
        ],
    )
    def test_a_sarif_flag_in_args_cannot_override_the_input(self, monkeypatch: pytest.MonkeyPatch, args: str):
        # argparse keeps the last --sarif, so the file would land somewhere the upload step does not look.
        printed: list[str] = []
        monkeypatch.setenv("INPUT_TARGET", "https://server.example/mcp")
        monkeypatch.setenv("INPUT_SARIF_PATH", "findings.sarif")
        monkeypatch.setenv("INPUT_ARGS", args)
        monkeypatch.setattr(action, "run_audit", lambda *a: pytest.fail("the CLI must not run"))
        monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(str(x) for x in a)))
        assert action.main() == 1
        assert any("name two files" in p for p in printed)

    def test_a_sarif_flag_in_args_alone_still_passes_through(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        # Without the input, `args: --sarif=x.sarif` keeps working as before.
        calls: list[tuple] = []
        monkeypatch.setenv("INPUT_TARGET", "https://server.example/mcp")
        monkeypatch.setenv("INPUT_ARGS", "--sarif=x.sarif")
        monkeypatch.setenv("INPUT_REPORT_PATH", str(tmp_path / "report.json"))
        monkeypatch.setenv("INPUT_COMMENT", "false")
        monkeypatch.delenv("INPUT_SARIF_PATH", raising=False)
        monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

        def fake_run_audit(*args):
            calls.append(args)
            return 0, json.dumps(make_report()), ""

        monkeypatch.setattr(action, "run_audit", fake_run_audit)
        assert action.main() == 0
        assert calls == [("https://server.example/mcp", "", ["--sarif=x.sarif"], "", "", "")]

    @pytest.mark.parametrize("alias", ["out/report.json", "./out/report.json", "out/../out/report.json"])
    def test_sarif_path_may_not_alias_report_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, alias: str):
        # The JSON report is written after the SARIF; one path for both leaves plain JSON for the upload.
        printed: list[str] = []
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("INPUT_TARGET", "https://server.example/mcp")
        monkeypatch.setenv("INPUT_REPORT_PATH", "out/report.json")
        monkeypatch.setenv("INPUT_SARIF_PATH", alias)
        monkeypatch.setattr(action, "run_audit", lambda *a: pytest.fail("the CLI must not run"))
        monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(str(x) for x in a)))
        assert action.main() == 1
        assert any("name the same file" in p for p in printed)

    def test_a_directory_at_the_sarif_path_is_an_input_error(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        # unlink() raises on a directory; that must be a reported input error, not a traceback.
        printed: list[str] = []
        monkeypatch.setenv("INPUT_TARGET", "https://server.example/mcp")
        monkeypatch.setenv("INPUT_SARIF_PATH", str(tmp_path))
        monkeypatch.setenv("INPUT_REPORT_PATH", str(tmp_path / "report.json"))
        monkeypatch.setattr(action, "run_audit", lambda *a: pytest.fail("the CLI must not run"))
        monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(str(x) for x in a)))
        assert action.main() == 1
        assert any("cannot be replaced" in p for p in printed)

    def test_a_stale_sarif_file_is_removed_before_the_audit(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        # The CLI writes the file only after an audit completes; a connection
        # failure must not leave an earlier step's findings for hashFiles() to upload.
        stale = tmp_path / "findings.sarif"
        stale.write_text("{}", encoding="utf-8")
        monkeypatch.setenv("INPUT_TARGET", "https://server.example/mcp")
        monkeypatch.setenv("INPUT_SARIF_PATH", str(stale))
        monkeypatch.setenv("INPUT_REPORT_PATH", str(tmp_path / "report.json"))
        seen: dict[str, bool] = {}

        def failing_audit(*args):
            seen["file_gone_before_audit"] = not stale.exists()
            return 2, "", "connection refused"

        monkeypatch.setattr(action, "run_audit", failing_audit)
        monkeypatch.setattr("builtins.print", lambda *a, **k: None)
        assert action.main() == 1
        assert seen == {"file_gone_before_audit": True}
        assert not stale.exists()

    def test_an_engine_without_the_flag_names_the_version_needed(self, monkeypatch: pytest.MonkeyPatch):
        printed: list[str] = []
        monkeypatch.setenv("INPUT_TARGET", "https://server.example/mcp")
        monkeypatch.setenv("INPUT_SARIF_PATH", "findings.sarif")
        monkeypatch.setenv("INPUT_VERSION", "1.13.0")
        stderr = "usage: mcpscore [-h] ...\nUsage error: unrecognized arguments: --sarif=findings.sarif\n"
        monkeypatch.setattr(action, "run_audit", lambda *a: (1, "", stderr))
        monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(str(x) for x in a)))
        assert action.main() == 1
        assert any("could not audit" in p for p in printed)
        assert any(f"needs mcpscore {action.SARIF_MIN_VERSION} or later" in p for p in printed)

    def test_a_stray_option_in_args_is_not_blamed_on_the_engine_version(self, monkeypatch: pytest.MonkeyPatch):
        # A current engine rejecting `--sariffoo` from `args` is a usage error, not a version problem.
        printed: list[str] = []
        monkeypatch.setenv("INPUT_TARGET", "https://server.example/mcp")
        monkeypatch.setenv("INPUT_SARIF_PATH", "findings.sarif")
        monkeypatch.setenv("INPUT_ARGS", "--sariffoo")
        stderr = "Usage error: unrecognized arguments: --sariffoo\n"
        monkeypatch.setattr(action, "run_audit", lambda *a: (1, "", stderr))
        monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(str(x) for x in a)))
        assert action.main() == 1
        assert any("could not audit" in p for p in printed)
        assert not any("needs mcpscore" in p for p in printed)


class TestPartialConfigBlocks:
    """The report is another program's output: a thin gate block must not crash the comment."""

    def test_gate_without_fail_on_still_renders(self):
        report = make_configured_report()
        report["config"]["gate"] = {"failed": ["a"]}

        body = action.build_report_markdown(report)

        assert "gate at ?" in body
        assert "**Gate failed:** 1 rule(s) at or above ?: `a`" in body
        assert action.cli_gate_failures(report, 3) == ["mcpscore [gate] fail_on = ?: failed rule(s) a"]

    def test_gate_without_failed_renders_no_gate_failure(self):
        report = make_configured_report()
        report["config"]["gate"] = {"fail_on": "HIGH"}

        assert "Gate failed" not in action.build_report_markdown(report)


class TestAuditEnvironment:
    FAKE_TOKEN = "ghs_not_a_real_token"  # noqa: S105
    USER_CREDENTIAL = "user-supplied-credential"

    def test_the_comment_token_is_stripped_from_the_audit_subprocess(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("INPUT_GITHUB_TOKEN", self.FAKE_TOKEN)
        monkeypatch.setenv("MCPSCORE_TOKEN", self.USER_CREDENTIAL)
        monkeypatch.setenv("INPUT_TARGET", "./server.py")
        seen: dict = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["env"] = kwargs["env"]

            class Result:
                returncode = 0
                stdout = "{}"
                stderr = ""

            return Result()

        monkeypatch.setattr(action.subprocess, "run", fake_run)

        action.run_audit("./server.py", "", [])

        assert "INPUT_GITHUB_TOKEN" not in seen["env"]
        assert self.FAKE_TOKEN not in seen["env"].values()
        # Everything else the step had is still there: the user's own secrets are
        # theirs to pass, and PATH is what finds uvx.
        assert seen["env"]["MCPSCORE_TOKEN"] == self.USER_CREDENTIAL
        assert seen["env"]["INPUT_TARGET"] == "./server.py"
        assert "PATH" in seen["env"]
        assert seen["cmd"][:2] == ["uvx", "mcpscore"]


@pytest.mark.parametrize("counted", [True, False])
def test_failure_guidance_includes_readiness_without_changing_gates(counted):
    report = make_report()
    report["results"][1].update(message="Missing description", suggested_fix="Describe the tool.")
    report["readiness"].update(
        counted_in_main=counted,
        results=[
            {
                "rule_id": "readiness_test",
                "passed": False,
                "severity": "HIGH",
                "message": "Missing version",
                "suggested_fix": "Publish supportedVersions.",
            }
        ],
    )
    section = action._failed_rules_section(report)
    assert "Missing description" in section
    assert "**Fix:** ` Describe the tool" in section
    assert "Publish supportedVersions" in section
    assert ("counted in score" if counted else "informative") in section
    assert "1 main check(s) failed; 1 readiness check(s) failed" in section


def test_repair_text_is_literal_and_old_reports_still_render():
    report = make_report()
    assert "**Fix:**" not in action._failed_rules_section(report)
    report["results"][1]["suggested_fix"] = "<script>alert(1)</script> [click](https://host) @everyone `code`"
    section = action._failed_rules_section(report)
    assert "**Fix:** `` <script>alert(1)</script> [click](https://host) @everyone `code` ``" in section
    report["results"][0]["suggested_fix"] = "Do not show passing advice"
    assert "Do not show" not in action._failed_rules_section(report)


@pytest.mark.parametrize(
    "text",
    [
        "https://localhost/path",
        "http://localhost:8080/a",
        "ftp://localhost/file",
        "user@example.com",
        "@everyone",
        "Server's description is missing",
        "<script>alert(1)</script>",
        "&lt;script&gt;",
        'Use "search"',
    ],
)
def test_literal_guidance_uses_a_markdown_code_span(text):
    assert action._plain_markdown(text) == "` " + text + " `"


@pytest.mark.parametrize("text", ["`code`", "`` @everyone ``", "` `` ``` <script> ```"])
def test_publisher_backticks_cannot_break_out_of_literal_span(text):
    rendered = action._plain_markdown(text)
    delimiter, content, closing = (
        rendered.split(" ", 1)[0],
        rendered.split(" ", 1)[1].rsplit(" ", 1)[0],
        rendered.rsplit(" ", 1)[1],
    )
    assert delimiter == closing
    assert set(delimiter) == {"`"}
    assert delimiter not in text
    assert content == text


@pytest.mark.parametrize("main_failed", [True, False])
@pytest.mark.parametrize("readiness_failed", [True, False])
def test_summary_counts_main_and_readiness_failures_separately(main_failed, readiness_failed):
    report = make_report()
    report["results"][1]["passed"] = not main_failed
    report["readiness"]["results"] = [
        {
            "rule_id": "readiness_test",
            "passed": not readiness_failed,
            "severity": "HIGH",
        }
    ]
    section = action._failed_rules_section(report)
    if readiness_failed and main_failed:
        assert "1 main check(s) failed; 1 readiness check(s) failed" in section
    elif readiness_failed:
        assert "<summary>1 readiness check(s) failed</summary>" in section
        assert "0 main" not in section
    elif main_failed:
        assert "1 failed check(s)" in section
    else:
        assert section == "All checks passed. 🎉"


@pytest.mark.parametrize("field", ["message", "suggested_fix"])
@pytest.mark.parametrize("payload", ["</details><script>alert(1)</script>", "` </details><script>alert(1)</script> ``"])
def test_publisher_html_cannot_close_the_details_wrapper(field, payload):
    report = make_report()
    report["results"][1][field] = payload
    section = action._failed_rules_section(report)
    delimiter = "`" * (3 if "``" in payload else 1)
    literal = delimiter + " " + payload + " " + delimiter
    assert literal in section
    outside = section.replace(literal, "LITERAL")
    assert outside.startswith("<details><summary>")
    assert outside.endswith("</details>")
    assert outside.count("<details>") == 1
    assert outside.count("</details>") == 1
    assert "<script>" not in outside


def _main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, audit=None, **inputs: str) -> tuple[int, list[str], list]:
    """Run main() with the given inputs and a stubbed CLI; returns (exit, printed lines, run_audit calls)."""
    printed: list[str] = []
    calls: list[tuple] = []
    for name in ("SARIF_PATH", "JUNIT_PATH", "FAIL_ON", "ARGS", "VERSION", "MIN_SCORE", "MIN_READINESS"):
        monkeypatch.delenv(f"INPUT_{name}", raising=False)
    monkeypatch.setenv("INPUT_TARGET", "https://server.example/mcp")
    monkeypatch.setenv("INPUT_REPORT_PATH", str(tmp_path / "report.json"))
    monkeypatch.setenv("INPUT_COMMENT", "false")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    for name, value in inputs.items():
        monkeypatch.setenv(f"INPUT_{name.upper()}", value)

    def fake_run_audit(*args):
        calls.append(args)
        return audit(*args) if audit else (0, json.dumps(make_report()), "")

    monkeypatch.setattr(action, "run_audit", fake_run_audit)
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(str(x) for x in a)))
    return action.main(), printed, calls


def make_failing_report(partial: bool = False, counted: bool = True) -> dict:
    """A report with one failed rule per severity, and a failed HIGH readiness rule."""
    report = make_report()
    report["partial"] = partial
    report["results"] = [
        {"rule_id": "crit_rule", "severity": "CRITICAL", "passed": False},
        {"rule_id": "high_rule", "severity": "HIGH", "passed": False},
        {"rule_id": "high_pass", "severity": "HIGH", "passed": True},
        {"rule_id": "medium_rule", "severity": "MEDIUM", "passed": False},
        {"rule_id": "low_rule", "severity": "LOW", "passed": False},
    ]
    report["readiness"] = {
        "score": 1,
        "max_score": 3,
        "counted_in_main": counted,
        "results": [{"rule_id": "readiness_rule", "severity": "HIGH", "passed": False}],
    }
    return report


class TestFailOn:
    """`fail-on` passes `--fail-on <severity>` to the CLI, which exits 3 when a counted rule fails at or above it."""

    def test_the_flag_is_bound_to_its_value(self):
        assert action.input_flags(fail_on="high") == ["--fail-on=high"]

    def test_no_flag_by_default(self):
        assert action.input_flags() == []

    @pytest.mark.parametrize("value", ["high", "HIGH", " High "])
    def test_main_passes_the_input_through_lowercased(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str
    ):
        code, _, calls = _main(monkeypatch, tmp_path, fail_on=value)

        assert code == 0
        assert calls == [("https://server.example/mcp", "", [], "", "", "high")]

    @pytest.mark.parametrize("value", ["severe", "info", "3"])
    def test_an_unknown_severity_is_an_input_error(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str):
        code, printed, calls = _main(monkeypatch, tmp_path, fail_on=value)

        assert code == 1
        assert calls == []
        assert any(f"'fail-on' must be one of critical, high, medium or low, not '{value}'" in p for p in printed)

    @pytest.mark.parametrize("args", ["--fail-on medium", "--fail-on=low", "--fail-o=low", "--smoke --fail-on=low"])
    def test_a_fail_on_in_args_cannot_override_the_input(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, args: str
    ):
        code, printed, calls = _main(monkeypatch, tmp_path, fail_on="high", args=args)

        assert code == 1
        assert calls == []
        assert any("set two thresholds" in p for p in printed)

    def test_fail_under_in_args_is_not_mistaken_for_fail_on(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        code, _, calls = _main(monkeypatch, tmp_path, fail_on="high", args="--fail-under 80")

        assert code == 0
        assert calls[0][2] == ["--fail-under", "80"]

    @pytest.mark.parametrize(
        ("threshold", "expected"),
        [
            ("critical", ["crit_rule"]),
            ("high", ["crit_rule", "high_rule", "readiness_rule"]),
            ("medium", ["crit_rule", "high_rule", "medium_rule", "readiness_rule"]),
            ("low", ["crit_rule", "high_rule", "medium_rule", "low_rule", "readiness_rule"]),
        ],
    )
    def test_failed_rules_at_or_above_each_severity(self, threshold: str, expected: list[str]):
        assert action.failed_at_or_above(make_failing_report(), threshold) == expected

    def test_readiness_counts_only_when_the_score_counts_it(self):
        assert "readiness_rule" not in action.failed_at_or_above(make_failing_report(counted=False), "high")

    def test_exit_3_names_the_rules_at_or_above_the_threshold(self):
        assert action.cli_gate_failures(make_failing_report(), 3, "high") == [
            "mcpscore --fail-on high: 3 failed rules at or above HIGH: crit_rule, high_rule, readiness_rule"
        ]

    def test_a_partial_audit_is_named_in_the_failure(self):
        (reason,) = action.cli_gate_failures(make_failing_report(partial=True), 3, "critical")

        assert reason == (
            "mcpscore --fail-on critical: 1 failed rule at or above CRITICAL: crit_rule "
            "(partial audit: only the checks that ran were judged)"
        )

    def test_both_gates_report_when_both_tripped(self):
        report = make_failing_report()
        report["config"] = {"gate": {"fail_on": "CRITICAL", "failed": ["crit_rule"]}}

        assert action.cli_gate_failures(report, 3, "high") == [
            "mcpscore --fail-on high: 3 failed rules at or above HIGH: crit_rule, high_rule, readiness_rule",
            "mcpscore [gate] fail_on = CRITICAL: failed rule(s) crit_rule",
        ]

    def test_the_engine_line_names_rules_the_redacted_report_hides(self):
        # A credential equal to "CRITICAL" is redacted from the report, severities included;
        # the CLI judged its gate on the unredacted results and logged the rules to stderr.
        report = make_failing_report()
        for result in report["results"]:
            if result["severity"] == "CRITICAL":
                result["severity"] = "[redacted]"
        stderr = (
            "Audit finished. Final score: 1/9\n"
            "Gate failed — --fail-on critical: 1 failed rule at or above CRITICAL: crit_rule\n"
        )

        assert action.cli_gate_failures(report, 3, "critical", stderr) == [
            "mcpscore --fail-on critical: 1 failed rule at or above CRITICAL: crit_rule"
        ]

    def test_the_engine_line_is_preferred_and_keeps_its_partial_note(self):
        stderr = (
            "Gate failed — --fail-on high: 1 failed rule at or above HIGH: high_rule "
            "(partial audit: only the checks that ran were judged)\n"
            'Gate failed — [gate] fail_on = "high": 1 failed rule at or above HIGH: high_rule\n'
        )

        assert action.cli_gate_failures(make_failing_report(), 3, "high", stderr)[0] == (
            "mcpscore --fail-on high: 1 failed rule at or above HIGH: high_rule "
            "(partial audit: only the checks that ran were judged)"
        )

    def test_another_gates_line_is_not_taken_for_fail_on(self):
        stderr = "Gate failed — --fail-under 90: score 1/9 (11%) is below the required 90%\n"

        assert action.engine_gate_lines(stderr, "--fail-on high:") == []

    def test_exit_3_with_nothing_at_the_threshold_falls_back_to_args(self):
        # The CLI exited 3 for another reason, such as a --fail-under in `args`.
        assert action.cli_gate_failures(make_report(), 3, "critical") == [
            "mcpscore exited 3: a --fail-under or --fail-on gate passed through `args` was not met"
        ]

    def test_a_tripped_gate_publishes_the_report_then_fails(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        report = make_failing_report()

        code, printed, _ = _main(
            monkeypatch, tmp_path, audit=lambda *a: (3, json.dumps(report), ""), fail_on="critical"
        )

        assert code == 1
        assert (tmp_path / "report.json").exists()
        assert "::error::mcpscore --fail-on critical: 1 failed rule at or above CRITICAL: crit_rule" in printed

    def test_an_engine_without_the_flag_names_the_version_needed(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        stderr = "usage: mcpscore [-h] ...\nmcpscore: error: unrecognized arguments: --fail-on=high\n"

        code, printed, _ = _main(
            monkeypatch, tmp_path, audit=lambda *a: (2, "", stderr), fail_on="high", version="1.34.1"
        )

        assert code == 1
        assert any(f"'fail-on' needs mcpscore {action.FAIL_ON_MIN_VERSION} or later" in p for p in printed)


class TestJunitPath:
    """`junit-path` passes `--junit <path>` to the CLI, which writes the file itself."""

    def test_the_flags_follow_a_fixed_order(self):
        assert action.input_flags("a.sarif", "-a.xml", "low") == ["--sarif=a.sarif", "--junit=-a.xml", "--fail-on=low"]

    def test_main_passes_the_input_through(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        code, _, calls = _main(monkeypatch, tmp_path, junit_path="mcpscore.xml")

        assert code == 0
        assert calls == [("https://server.example/mcp", "", [], "", "mcpscore.xml", "")]

    def test_stdout_is_refused(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        code, printed, calls = _main(monkeypatch, tmp_path, junit_path="-")

        assert code == 1
        assert calls == []
        assert any("'junit-path' must be a file path" in p for p in printed)

    @pytest.mark.parametrize("args", ["--junit other.xml", "--junit=other.xml", "--jun=x.xml", "--ju x.xml"])
    def test_a_junit_flag_in_args_cannot_override_the_input(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, args: str
    ):
        code, printed, calls = _main(monkeypatch, tmp_path, junit_path="mcpscore.xml", args=args)

        assert code == 1
        assert calls == []
        assert any("'junit-path' and a `--junit` in `args` name two files" in p for p in printed)

    def test_json_in_args_is_not_mistaken_for_junit(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        code, _, calls = _main(monkeypatch, tmp_path, junit_path="mcpscore.xml", args="--json")

        assert code == 0
        assert calls[0][2] == ["--json"]

    def test_may_not_alias_report_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        monkeypatch.chdir(tmp_path)
        code, printed, calls = _main(monkeypatch, tmp_path, junit_path=str(tmp_path / "x" / ".." / "report.json"))

        assert code == 1
        assert calls == []
        assert any("'junit-path' and 'report-path' name the same file" in p for p in printed)

    def test_may_not_alias_sarif_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        monkeypatch.chdir(tmp_path)
        code, printed, calls = _main(monkeypatch, tmp_path, junit_path="out.xml", sarif_path="./out.xml")

        assert code == 1
        assert calls == []
        assert any("'junit-path' and 'sarif-path' name the same file" in p for p in printed)

    def test_a_stale_file_is_removed_before_the_audit(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        stale = tmp_path / "mcpscore.xml"
        stale.write_text("<testsuites/>", encoding="utf-8")
        seen: dict[str, bool] = {}

        def failing_audit(*args):
            seen["gone"] = not stale.exists()
            return 2, "", "connection refused"

        code, _, _ = _main(monkeypatch, tmp_path, audit=failing_audit, junit_path=str(stale))

        assert code == 1
        assert seen == {"gone": True}

    def test_a_directory_at_the_path_is_an_input_error(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        (tmp_path / "dir").mkdir()
        code, printed, calls = _main(monkeypatch, tmp_path, junit_path=str(tmp_path / "dir"))

        assert code == 1
        assert calls == []
        assert any("'junit-path'" in p and "cannot be replaced" in p for p in printed)

    def test_an_engine_without_the_flags_names_each_input(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        stderr = "mcpscore: error: unrecognized arguments: --junit=my results.xml --fail-on=low\n"

        code, printed, _ = _main(
            monkeypatch,
            tmp_path,
            audit=lambda *a: (2, "", stderr),
            junit_path="my results.xml",
            fail_on="low",
            version="1.34.1",
        )

        assert code == 1
        needs = [p for p in printed if "needs mcpscore" in p]
        assert needs == [
            f"::error::'junit-path' needs mcpscore {action.JUNIT_MIN_VERSION} or later; "
            "set `version` to it or leave it empty",
            f"::error::'fail-on' needs mcpscore {action.FAIL_ON_MIN_VERSION} or later; "
            "set `version` to it or leave it empty",
        ]

    def test_a_flag_the_engine_accepted_is_not_blamed(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        # Only --fail-on is listed as unrecognized; the junit input must not be named.
        stderr = "mcpscore: error: unrecognized arguments: --fail-on=low\n"

        _, printed, _ = _main(
            monkeypatch, tmp_path, audit=lambda *a: (2, "", stderr), junit_path="results.xml", fail_on="low"
        )

        assert not any("'junit-path' needs" in p for p in printed)
        assert any("'fail-on' needs" in p for p in printed)


class TestBlockingFailures:
    """The report's `blocking_failures` are listed above the score breakdown."""

    def test_listed_above_the_severity_table(self):
        report = make_report()
        report["blocking_failures"] = [
            {"rule_id": "crit_rule", "rule_name": "Crit", "severity": "CRITICAL"},
            {"rule_id": "high_rule", "rule_name": "High", "severity": "HIGH"},
        ]
        body = action.build_report_markdown(report)

        line = "**Blocking failures:** 2 failed rules at HIGH or above: `crit_rule` (CRITICAL), `high_rule` (HIGH)"
        assert line in body
        assert body.index(line) < body.index("| ✅ passed")

    def test_one_rule_is_singular(self):
        report = make_report()
        report["blocking_failures"] = [{"rule_id": "high_rule", "rule_name": "High", "severity": "HIGH"}]

        assert "1 failed rule at HIGH or above: `high_rule` (HIGH)" in action.build_report_markdown(report)

    @pytest.mark.parametrize("value", [None, [], "not a list"])
    def test_absent_empty_or_malformed_shows_nothing(self, value):
        report = make_report()
        if value is not None:
            report["blocking_failures"] = value

        assert "Blocking failures" not in action.build_report_markdown(report)


ACTION_YML = Path(__file__).parent.parent / "action.yml"


def step_env(name: str) -> str:
    """The value action.yml's audit step sets for environment variable *name*."""
    prefix = f"{name}:"
    values = [
        line.strip().removeprefix(prefix).strip()
        for line in ACTION_YML.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith(prefix)
    ]
    assert len(values) == 1, values
    return values[0]


def comment_output(comment: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run the options step as action.yml does and return its ``comment`` output."""
    out = tmp_path / "options.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("INPUT_COMMENT", comment)
    assert action.write_comment_output() == 0
    header, value, closer = out.read_text(encoding="utf-8").splitlines()
    key, delimiter = header.split("<<", 1)
    assert key == "comment"
    assert closer == delimiter
    return value


def evaluate_token_expression(expression: str, comment_output: str, token: str) -> str:
    """Evaluate the token expression the way the runner does for this one shape (case-insensitive ==)."""
    inner = expression.removeprefix("${{").removesuffix("}}").strip()
    if inner == "inputs.github-token":
        return token
    assert inner == "steps.options.outputs.comment == 'true' && inputs.github-token || ''", inner
    return token if comment_output.lower() == "true" and token else ""


class TestTokenScope:
    @pytest.mark.parametrize("comment", ["false", "False", "no", "", " false "])
    def test_no_token_reaches_the_audit_step_without_commenting(
        self, comment: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        output = comment_output(comment, tmp_path, monkeypatch)
        assert evaluate_token_expression(step_env("INPUT_GITHUB_TOKEN"), output, "ghs_example") == ""
        assert not action.comment_enabled()

    @pytest.mark.parametrize("comment", ["true", "TRUE", " true ", "true\n"])
    def test_the_token_reaches_the_step_when_commenting(
        self, comment: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        output = comment_output(comment, tmp_path, monkeypatch)
        assert evaluate_token_expression(step_env("INPUT_GITHUB_TOKEN"), output, "ghs_example") == "ghs_example"
        assert action.comment_enabled()

    def test_the_options_step_runs_before_the_audit_without_the_token(self):
        text = ACTION_YML.read_text(encoding="utf-8")
        options = text.index("id: options")
        assert options < text.index("id: audit")
        assert "github-token" not in text[options : text.index("- name: Audit with mcpscore")]

    def test_comment_output_needs_github_output(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
        assert action.write_comment_output() == 1

    def test_the_comment_input_defaults_to_true(self):
        text = ACTION_YML.read_text(encoding="utf-8")
        assert '  comment:\n    description: "Post/update a report comment on the pull request (true/false)."\n' in text
        assert text.split("  comment:", 1)[1].split("\n  args:", 1)[0].rstrip().endswith('default: "true"')
