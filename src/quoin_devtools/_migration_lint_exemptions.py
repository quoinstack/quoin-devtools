"""Exemption registry loading for migration lint."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from quoin_devtools._migration_lint_rules import (
    _PLACEHOLDER_REASONS,
    RULES,
    LintIssue,
)


@dataclass(frozen=True)
class _Exemption:
    file_name: str
    rule_id: str
    reason: str


def _load_exemptions(path: Path) -> tuple[list[_Exemption], list[LintIssue]]:
    """Load and validate an exemption registry TOML file.

    Returns the valid entries plus one EXEMPTION issue per problem found.
    Invalid entries are excluded, so they never suppress a violation --
    the same strictness as waiver pragmas. Each entry must be a table with
    exactly file, rule and reason: file is a revision basename, rule a
    known rule id, reason a non-blank, non-placeholder explanation.
    Duplicate (file, rule) entries are flagged and only the first applies.
    """
    issues: list[LintIssue] = []

    def add_issue(message: str) -> None:
        issues.append(LintIssue(str(path), 1, "EXEMPTION", message))

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        add_issue(f"could not read exemption registry: {exc}")
        return [], issues
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        add_issue(f"malformed exemption registry TOML: {exc}")
        return [], issues
    unknown_keys = sorted(set(data) - {"exemptions"})
    if unknown_keys:
        add_issue(
            f"exemption registry has unknown top-level key(s) {unknown_keys}; "
            "only 'exemptions' ([[exemptions]] tables) is allowed"
        )
    raw: object = data.get("exemptions", [])
    if not isinstance(raw, list):
        add_issue("'exemptions' must be a list of tables ([[exemptions]])")
        return [], issues
    exemptions: list[_Exemption] = []
    seen: set[tuple[str, str]] = set()
    for index, entry in enumerate(raw):
        label = f"exemptions entry {index + 1}"
        if not isinstance(entry, dict):
            add_issue(f"{label} must be a table with file, rule and reason")
            continue
        if set(entry) != {"file", "rule", "reason"}:
            add_issue(
                f"{label} must have exactly file, rule and reason "
                f"(got {sorted(str(key) for key in entry)})"
            )
            continue
        file_name = entry["file"]
        rule_id = entry["rule"]
        reason = entry["reason"]
        if (
            not isinstance(file_name, str)
            or not file_name.endswith(".py")
            or Path(file_name).name != file_name
        ):
            add_issue(f"{label} file must be a revision basename like '008_example.py'")
            continue
        if not isinstance(rule_id, str) or rule_id not in RULES:
            add_issue(f"{label} rule {rule_id!r} is not a known migration-lint rule")
            continue
        if (
            not isinstance(reason, str)
            or not reason.strip()
            or not any(char.isalnum() for char in reason.strip())
        ):
            add_issue(f"{label} ({file_name} {rule_id}) requires a non-blank reason")
            continue
        if reason.strip().lower() in _PLACEHOLDER_REASONS:
            add_issue(f"{label} ({file_name} {rule_id}) reason is a placeholder; explain why")
            continue
        key = (file_name, rule_id)
        if key in seen:
            add_issue(f"duplicate exemption for {file_name} {rule_id}")
            continue
        seen.add(key)
        exemptions.append(_Exemption(file_name, rule_id, reason.strip()))
    return exemptions, issues
