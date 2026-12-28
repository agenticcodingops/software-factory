"""Write the result for a reader (Markdown) and for a program (JSON). Every name in it comes from the change."""

import html

from . import risk_map
from .adapters import OUTCOMES


def cell(value):
    """Show text of the change inside a table, so that it cannot add markup, a row or a column."""
    return f"<code>{html.escape(risk_map.shown(str(value)), quote=False).replace('|', '&#124;')}</code>"


def _table(header, rows):
    return ["", "| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |",
            *("| " + " | ".join(map(str, row)) + " |" for row in rows)]


def markdown(result):
    lines = [f"### Diff mutation: {result['verdict'].replace('_', ' ')}", "", html.escape(result["reason"], quote=False)]
    if len(result["problems"]) > 1:
        lines += ["", *(f"- {cell(problem)}" for problem in result["problems"])]
    if result["tiers"]:
        lines += _table(["Tier", "Floor", "Score", "Strict score (no timeouts)", *OUTCOMES, "total"], [
            [tier, f"{row['floor']:.2f}%", *("none" if row[key] is None else f"{row[key]:.2f}%" for key in ("score", "strict_score")),
             *(row["counts"][name] for name in (*OUTCOMES, "total"))] for tier, row in result["tiers"].items()])
        lines += _table(["File", "Tier", *OUTCOMES, "total"], [
            [cell(row["path"]), row["tier"], *(row["counts"][name] for name in (*OUTCOMES, "total"))] for row in result["files"]])
    if result["survivors"]:
        lines += ["", "#### Mutants that no test detected", "", "Add a test that fails for the change shown. For a survivor that does "
                  "not change behaviour, add its key and a reason to `accepted_survivors`, in a change of its own that merges first."]
        lines += _table(["Place", "Mutation", "Outcome", "Key"], [
            [cell(f"{row['path']}:{row['line']}"), cell(row["mutator"]), row["outcome"], cell(row["key"])]
            for row in result["survivors"]])
    if result["undecided"]:
        lines += ["", "#### Mutants that stopped the tests in another way", "", "A timeout counts as detected, up to a limit. The other "
                  "outcomes say nothing about the tests. A test that waits for something needs a time limit of its own."]
        lines += _table(["Place", "Mutation", "Outcome"], [
            [cell(f"{row['path']}:{row['line']}"), cell(row["mutator"]), row["outcome"]] for row in result["undecided"]])
    if result["accepted"]:
        lines += ["", "#### Accepted survivors"]
        lines += _table(["Key", "Reason"], [[cell(row["key"]), cell(row["reason"])] for row in result["accepted"]])
    if result["later"]:
        lines += ["", "#### Added by this change, takes effect later", "", "These entries do not count for this change."]
        lines += _table(["List", "Entry", "Reason"], [
            [row["list"], cell(row["entry"]), cell(row["reason"])] for row in result["later"]])
    for removed, title in ((False, "Changed code that got no mutants"), (True, "Code removed")):
        if rows := [row for row in result["not_mutated"] if row["removed"] == removed]:
            lines += ["", f"#### {title}", "", "The score says nothing about it."]
            lines += _table(["File", "Tier", "Code", "Key", "Result"], [
                [cell(row["path"]), row["tier"], cell(row["code"]), cell(row["key"]),
                 "fails" if row["fails"] else f"accepted: {cell(row['accepted'])}" if row["accepted"] else "listed only"] for row in rows])
    if result["skipped"]:
        lines += ["", "#### Changed T2 and T3 paths that were not mutated"]
        lines += _table(["Path", "Tier", "Case", "Reason"], [
            [cell(row["path"]), row["tier"], row["case"], cell(row["reason"])] for row in result["skipped"]])
    level = "none"
    if result["level"]:
        level = f"{result['level']}, {result['mutants_run']} of {result['mutants_planned']} mutants"
    selection = ", ".join(f"{language} {text}" for language, text in result["selection"].items())
    tools = ", ".join(f"{name} {version}" for name, version in result["tool_versions"].items())
    lines += _table(["Item", "Value"], [
        ["Level", level], ["Selection", cell(selection or "none")], ["Seed", cell(result["seed"])],
        ["Tools", cell(tools or "none")], ["Base", cell(result["base_sha"])], ["Head", cell(result["head_sha"])]])
    return "\n".join([*lines, "", html.escape(result["trust"], quote=False)]) + "\n"
