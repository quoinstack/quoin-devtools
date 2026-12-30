"""CI parity parser, AST extraction, comparison and CLI."""

from __future__ import annotations

from pathlib import Path

import pytest

from quoin_devtools import ci_parity
from quoin_devtools.ci_parity import (
    ParityReport,
    WorkflowStep,
    assert_ci_parity,
    check_ci_parity,
    compare_steps,
    extract_commands_ast,
    main,
    missing_required,
    normalize_command,
    normalize_cwd,
    parse_workflow_commands,
    parse_workflow_steps,
)

SAMPLE_WORKFLOW = """\
name: CI

on: pull_request

jobs:
  build:
    defaults:
      run:
        working-directory: web
    steps:
      - uses: actions/checkout@v1
      - name: Lint
        working-directory: ./web/
        run: uv run ruff check .
      - run: |
          first line
            second line
      - name: Folded
        run: >-
          echo one
          echo two
      - name: Nested value ignored
        with:
          run: not-a-step-command
        run: third
  test:
    steps:
      - name: Test
        run: "uv run pytest -q"
"""


def test_parse_workflow_steps_handles_blocks_workdir_jobs_and_nesting() -> None:
    steps = parse_workflow_steps(SAMPLE_WORKFLOW)
    assert [(step.job, step.cwd, step.command) for step in steps] == [
        ("build", "web", "uv run ruff check ."),
        ("build", "web", "first line\n  second line"),
        ("build", "web", "echo one\necho two"),
        ("build", "web", "third"),
        ("test", "", "uv run pytest -q"),
    ]
    assert steps[0].name == "Lint"
    assert steps[2].name == "Folded"
    assert parse_workflow_commands(SAMPLE_WORKFLOW) == [step.command for step in steps]


def test_parse_workflow_ignores_non_step_bullets_and_blank_steps() -> None:
    sample = (
        "jobs:\n"
        "  x:\n"
        "    steps:\n"
        "      - uses: actions/checkout@v1\n"
        "      - name: Empty\n"
        "        run: |\n"
        "      - run: |\n"
        "          alpha\n"
        "\n"
        "          beta\n"
        "        working-directory: ./sub/\n"
    )
    steps = parse_workflow_steps(sample)
    assert len(steps) == 1
    assert steps[0].cwd == "sub"
    assert steps[0].command == "alpha\n\nbeta"
    # A non-list `run:` key (job-level defaults) is not a step.
    sample_defaults = "jobs:\n  x:\n    defaults:\n      run:\n        shell: bash\n"
    assert parse_workflow_steps(sample_defaults) == []


def test_normalization_helpers() -> None:
    assert normalize_command("  uv\t run\n  ruff  ") == "uv run ruff"
    assert normalize_cwd("'./web\\sub/'") == "web/sub"
    assert normalize_cwd(" . ") == ""
    assert normalize_cwd(".") == normalize_cwd("./") == normalize_cwd("") == ""
    assert normalize_cwd("") == ""


def test_extract_commands_ast_variants() -> None:
    source = """\
COMMANDS: list[tuple[str, ...]] = [
    ("Lint", "uv run ruff check ."),
    ("Web", "web", "pnpm lint"),
    ("Ignored", 123),
    "not-a-tuple",
    ("Also ignored", "web", 123),
]
"""
    steps = extract_commands_ast(source)
    assert [(s.name, s.cwd, s.command) for s in steps] == [
        ("Lint", "", "uv run ruff check ."),
        ("Web", "web", "pnpm lint"),
    ]
    assigned = extract_commands_ast('OTHER = [("A", "./sub/", "echo hi")]\n', variable="OTHER")
    assert assigned == [WorkflowStep(cwd="sub", command="echo hi", name="A")]
    plain = extract_commands_ast('COMMANDS = [("No name", "cmd")]\n')
    assert plain[0].name == "No name"
    tuple_entries = extract_commands_ast('COMMANDS = (\n ("A", "x"),\n)\n')
    assert tuple_entries[0].command == "x", tuple_entries
    non_string_entries = extract_commands_ast(
        'COMMANDS = [([("x", "cmd")], "cmd"), (123, "cmd")]\n'
    )
    assert non_string_entries[0].name is None
    assert non_string_entries[1].name is None
    # The entry's last element must be a string; otherwise it is ignored.
    assert extract_commands_ast('COMMANDS = [("Only name", 123)]\n') == []
    with pytest.raises(ValueError, match="no MISSING table"):
        extract_commands_ast("COMMANDS = []\n", variable="MISSING")
    with pytest.raises(ValueError, match="no COMMANDS table"):
        extract_commands_ast("COMMANDS = 5\n")
    assert extract_commands_ast("COMMANDS = []\n") == []


def test_extract_commands_annotation_without_value_is_ignored() -> None:
    source = "COMMANDS: list[tuple[str, str]]\n"
    with pytest.raises(ValueError):
        extract_commands_ast(source)
    source_with_value = "COMMANDS: list[tuple[str, str]] = [('A', 'cmd')]\n"
    assert extract_commands_ast(source_with_value)[0].command == "cmd"


def test_compare_steps_reports_both_directions_and_required() -> None:
    workflow = [
        WorkflowStep(cwd="./web/", command="pnpm   lint", name="Lint"),
        WorkflowStep(cwd="", command="uv lock --check"),
    ]
    verify = [
        WorkflowStep(cwd="web", command="pnpm lint"),
        WorkflowStep(cwd="", command="uv lock --check"),
        WorkflowStep(cwd="", command="uv run pytest -q"),
    ]
    report = compare_steps(
        workflow,
        verify,
        required=["uv lock --check", "uv run pytest -q"],
        verify_label="tools/verify.py",
        workflow_label="ci.yml",
    )
    assert not report.ok
    assert [step.command for step in report.missing_in_workflow] == ["uv run pytest -q"]
    assert report.missing_in_verify == ()
    text = report.format()
    assert "tools/verify.py" in text
    assert "ci.yml" in text
    assert ".: uv run pytest -q" in text
    assert "required gates missing" in text
    assert "uv run pytest -q" in text
    assert len(report.problems()) == 2


def test_compare_steps_ignore_cwd_and_passes() -> None:
    workflow = [WorkflowStep(cwd="web", command="pnpm lint")]
    verify = [WorkflowStep(cwd="other", command="pnpm   lint")]
    report = compare_steps(workflow, verify, include_cwd=False)
    assert report.ok
    assert report.format() == ""
    assert report.problems() == []


def test_missing_required_detects_absent_gate() -> None:
    assert missing_required(["a  b"], ["a b", "c"]) == ["c"]


def test_exclude_names_filters_ci_only_steps(tmp_path: Path) -> None:
    workflow = tmp_path / "ci.yml"
    workflow.write_text(
        "jobs:\n  x:\n    steps:\n      - name: Local\n        run: local-cmd\n"
        "      - name: CI only\n        run: heredoc-cmd\n",
        encoding="utf-8",
    )
    verify = tmp_path / "verify.py"
    verify.write_text('COMMANDS = [("Local", "local-cmd")]\n', encoding="utf-8")
    assert main([str(workflow), "--verify", str(verify)]) == 1
    assert main([str(workflow), "--verify", str(verify), "--exclude-name", "CI only"]) == 0
    assert assert_ci_parity([workflow], verify, exclude_names=["CI only"]).ok


def test_check_and_assert_ci_parity_with_files(tmp_path: Path) -> None:
    workflows = tmp_path / "ci.yml"
    workflows.write_text(SAMPLE_WORKFLOW, encoding="utf-8")
    verify = tmp_path / "verify.py"
    verify.write_text(
        """\
COMMANDS = [
    ("Lint", "web", "uv run ruff check ."),
    ("Block", "web", "first line\\n  second line"),
    ("Folded", "web", "echo one echo two"),
    ("Third", "web", "third"),
    ("Test", "uv run pytest -q"),
]
""",
        encoding="utf-8",
    )
    report = check_ci_parity([workflows], verify)
    assert report.ok, report.format()
    assert report.verify_label.endswith("verify.py")
    assert report.workflow_label == "ci.yml"
    assert assert_ci_parity([workflows], verify).ok

    verify.write_text('COMMANDS = [("Lint", "web", "uv run ruff check .")]\n', encoding="utf-8")
    report = check_ci_parity([workflows], verify)
    assert not report.ok
    assert report.missing_in_workflow == ()
    assert len(report.missing_in_verify) == 4
    with pytest.raises(AssertionError, match="missing from"):
        assert_ci_parity([workflows], verify)


def test_parity_report_assertion_with_local_helper() -> None:
    report = ParityReport(
        missing_in_workflow=(WorkflowStep(cwd="", command="x"),),
        missing_in_verify=(),
        workflow_label="w",
        verify_label="v",
    )
    assert not report.ok
    assert "v but missing from w" in report.problems()[0]
    ok = ParityReport(missing_in_workflow=(), missing_in_verify=())
    assert ok.ok
    assert ok.format() == ""


def test_cli_main_success_failure_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workflows = tmp_path / "ci.yml"
    workflows.write_text("jobs:\n  x:\n    steps:\n      - run: cmd a\n", encoding="utf-8")
    verify = tmp_path / "verify.py"
    verify.write_text('COMMANDS = [("A", "cmd a")]\n', encoding="utf-8")
    assert main([str(workflows), "--verify", str(verify), "--required", "cmd a"]) == 0
    assert "ci-parity: OK" in capsys.readouterr().out

    verify.write_text('COMMANDS = [("A", "cmd b")]\n', encoding="utf-8")
    assert main([str(workflows), "--verify", str(verify)]) == 1
    captured = capsys.readouterr()
    assert "cmd b" in captured.err
    assert "cmd a" in captured.err

    assert main([str(verify), "--verify", str(verify)]) == 1

    missing = tmp_path / "missing.yml"
    assert main([str(missing), "--verify", str(verify)]) == 2
    assert "ci-parity:" in capsys.readouterr().err

    bad = tmp_path / "bad.py"
    bad.write_text("COMMANDS =\n", encoding="utf-8")
    assert main([str(workflows), "--verify", str(bad)]) == 2
    assert "ci-parity:" in capsys.readouterr().err

    # No workflows found under cwd.
    (tmp_path / "empty").mkdir()
    monkeypatch.chdir(tmp_path / "empty")
    assert main([]) == 2
    assert "no workflow files" in capsys.readouterr().err


def test_cli_default_workflow_discovery_and_ignore_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "a.yml").write_text(
        "jobs:\n  x:\n    steps:\n      - run: cmd\n        working-directory: web\n",
        encoding="utf-8",
    )
    (workflows / "b.yaml").write_text(
        "jobs:\n  y:\n    steps:\n      - run: other\n", encoding="utf-8"
    )
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "verify.py").write_text(
        'COMMANDS = [("A", "other", "cmd"), ("B", "other")]\n', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    assert main([]) == 1
    assert main(["--ignore-cwd"]) == 0


def test_module_has_public_helper_aliases() -> None:
    assert ci_parity.WorkflowStep is WorkflowStep


def test_any_step_first_key_bare_dash_and_false_pass_prevention() -> None:
    sample = """\
jobs:
  x:
    steps:
      - id: first
        name: ID first
        run: cmd-id
      - if: always()
        run: cmd-if
      - env:
          SECRET: value
        name: Env first
        run: cmd-env
      - shell: bash
        run: cmd-shell
      - timeout-minutes: 5
        run: cmd-timeout
      -
        name: Bare dash
        run: cmd-bare
      - uses: actions/checkout@v1
      - name: No run
        uses: actions/setup@v1
"""
    steps = parse_workflow_steps(sample)
    assert [(step.name, step.command) for step in steps] == [
        ("ID first", "cmd-id"),
        (None, "cmd-if"),
        ("Env first", "cmd-env"),
        (None, "cmd-shell"),
        (None, "cmd-timeout"),
        ("Bare dash", "cmd-bare"),
    ]
    # A first-key step that used to be skipped must now participate in parity.
    verify_steps = [
        WorkflowStep(cwd="", command="cmd-id"),
        WorkflowStep(cwd="", command="cmd-if"),
        WorkflowStep(cwd="", command="cmd-env"),
        WorkflowStep(cwd="", command="cmd-shell"),
        WorkflowStep(cwd="", command="cmd-timeout"),
        WorkflowStep(cwd="", command="cmd-bare"),
        WorkflowStep(cwd="", command="missing-from-ci"),
    ]
    report = compare_steps(steps, verify_steps)
    assert not report.ok
    assert [step.command for step in report.missing_in_workflow] == ["missing-from-ci"]


def test_scalar_headers_comments_and_inline_quotes() -> None:
    sample = """\
jobs:
  x:
    steps:
      - run: |2
          indented one
            indented two
      - run: |+ # keep trailing comment
          plus line
      - run: >- # folded comment
          folded one
          folded two
      - run: 'single quoted cmd'
      - run: "double quoted cmd" # trailing comment
      - run: echo hi # yaml comment
        working-directory: './web/' # cwd comment
"""
    steps = parse_workflow_steps(sample)
    assert [step.command for step in steps] == [
        "indented one\n  indented two",
        "plus line",
        "folded one\nfolded two",
        "single quoted cmd",
        "double quoted cmd",
        "echo hi",
    ]
    assert steps[-1].cwd == "web"


def test_dot_working_directory_matches_omitted_cwd() -> None:
    workflow = (
        "jobs:\n  x:\n    steps:\n      - run: cmd\n        working-directory: .\n"
        "      - run: cmd2\n        working-directory: ./\n"
    )
    verify = [
        WorkflowStep(cwd="", command="cmd"),
        WorkflowStep(cwd="", command="cmd2"),
    ]
    assert [(step.cwd, step.command) for step in parse_workflow_steps(workflow)] == [
        ("", "cmd"),
        ("", "cmd2"),
    ]
    assert compare_steps(parse_workflow_steps(workflow), verify).ok


def test_steps_outside_steps_list_are_ignored() -> None:
    sample = """\
jobs:
  x:
    strategy:
      matrix:
        include:
          - id: matrix
            run: should-not-be-a-step
    steps:
      - run: real
"""
    assert [step.command for step in parse_workflow_steps(sample)] == ["real"]


def test_jobs_header_with_comment_parses_steps_and_defaults() -> None:
    sample = """\
jobs: # trailing comment on jobs header
  x:
    defaults:
      run:
        working-directory: web
    steps:
      - run: cmd
        name: Run
"""
    assert parse_workflow_steps(sample) == [
        WorkflowStep(cwd="web", command="cmd", name="Run", job="x")
    ]
    assert parse_workflow_commands(sample) == ["cmd"]
