"""Test the rules, the config and the readers of the diff mutation gate, on plain values."""

from fractions import Fraction
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import patch

CI = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("diff_mutation_entry", CI / "diff-mutation.py")
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)  # it also puts ci/ on sys.path

from diff_mutation import GateError, changes, config, mutmut_adapter, python_lines, report, rules  # noqa: E402
from diff_mutation.adapters import MODULE, Mutant  # noqa: E402

KEY = "shop.price.x_discount__mutmut_2#c52a4d96"


def load_plan():
    """Import mutmut_plan.py without mutmut, which the unit tests do not install. What they call in it needs none of it."""
    class Stub(ModuleType):
        def __getattr__(self, name):
            return type(name, (), {})

    names = ("coverage", "coverage.exceptions", "libcst", "libcst.metadata", "mutmut", "mutmut.mutation", "mutmut.mutation.diff_apply",
             "mutmut.mutation.file_mutation", "mutmut.mutation.mutators", "mutmut.mutation.pragma_handling", "mutmut.utils",
             "mutmut.utils.format_utils")
    spec = importlib.util.spec_from_file_location("mutmut_plan", CI / "diff_mutation/mutmut_plan.py")
    plan = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {name: Stub(name) for name in names}):
        spec.loader.exec_module(plan)
    return plan


PLAN = load_plan()


def counts(**numbers):
    return rules.count([name for name, number in numbers.items() for _ in range(number)])


def judge(tier="T2", floor=None, share=config.MAXIMUM_TIMEOUT_SHARE, **numbers):
    return rules.judge(tier, counts(**numbers), floor or config.MINIMUM_FLOORS[tier], share)


class ScoreAndFloorTests(unittest.TestCase):
    def test_score_is_the_formula_of_the_adr(self):
        numbers = counts(killed=5, timeout=1, survived=2, no_coverage=1, ignored=1, accepted_equivalent=3, compile_error=1,
                         runtime_error=1)
        self.assertEqual(numbers["total"], 15)
        self.assertEqual(rules.score(numbers), rules.Score(Fraction(60), Fraction(50)))

    def test_every_undetected_outcome_lowers_the_score(self):
        for outcome in ("survived", "no_coverage", "ignored"):
            with self.subTest(outcome=outcome):
                self.assertEqual(rules.score(counts(killed=1, **{outcome: 1})).score, 50)

    def test_a_score_exactly_on_the_floor_passes(self):
        self.assertEqual(judge(killed=7, survived=3), [])
        self.assertEqual(judge(floor=Fraction("72.5"), killed=29, survived=11), [])

    def test_a_score_just_below_the_floor_fails_and_is_not_rounded_up(self):
        problem, = judge(killed=69999, survived=30001)
        self.assertEqual(problem, "T2: score 69.99% is below the floor of 70.00%")

    def test_t3_has_the_higher_floor(self):
        self.assertIn("T3: score 84.00% is below the floor of 85.00%", judge("T3", killed=84, survived=16))

    def test_t3_fails_on_any_survivor_that_is_not_accepted(self):
        self.assertEqual(judge("T3", killed=99, accepted_equivalent=1), [])
        for outcome in ("survived", "no_coverage", "ignored"):
            with self.subTest(outcome=outcome):
                self.assertEqual(judge("T3", killed=99, **{outcome: 1}),
                                 ["T3: 1 of 100 mutants were not detected and are not accepted"])
                self.assertEqual(judge("T2", killed=99, **{outcome: 1}), [])

    def test_no_mutant_left_to_score_fails(self):
        for numbers in ({}, {"accepted_equivalent": 3}):
            with self.subTest(numbers=numbers):
                self.assertIn("no mutant is left to score", judge(**numbers)[0])

    def test_too_many_timeouts_fail(self):
        self.assertEqual(judge(killed=8, timeout=2), [])
        self.assertEqual(judge(killed=79, timeout=21), ["T2: 21 of 100 detected mutants timed out, more than 20.00%"])
        self.assertEqual(len(judge(killed=9, timeout=1, share=Fraction(0))), 1)

    def test_too_many_errors_fail(self):
        self.assertEqual(judge(killed=8, runtime_error=1, compile_error=1), [])
        self.assertEqual(judge(killed=7, runtime_error=2, compile_error=1),
                         ["T2: 3 of 10 mutants failed to build or run, more than 20.00%"])


class SampleTests(unittest.TestCase):
    def setUp(self):
        self.mutants = [Mutant(f"m{number}", f"file{number % 3}.py", "u", 1, "") for number in range(500)]

    def test_a_small_plan_runs_whole(self):
        self.assertEqual(rules.sample(self.mutants[:300], 300, "seed"), self.mutants[:300])

    def test_the_seed_decides_the_sample(self):
        first = rules.sample(self.mutants, 300, "seed")
        self.assertEqual(len(first), 300)
        self.assertEqual(first, rules.sample(self.mutants, 300, "seed"))
        self.assertEqual({m.key for m in first}, {m.key for m in rules.sample(self.mutants[::-1], 300, "seed")})
        self.assertNotEqual(first, rules.sample(self.mutants, 300, "other"))

    def test_the_sample_is_the_same_in_every_python_version(self):
        self.assertEqual([m.key for m in rules.sample(self.mutants, 5, "seed")], ["m20", "m63", "m315", "m319", "m487"])

    def test_every_file_is_in_the_sample(self):
        mutants = [*self.mutants, Mutant("alone", "small.py", "u", 1, "")]
        for seed in range(20):
            self.assertIn("alone", {m.key for m in rules.sample(mutants, 100, seed)})


class AllowlistTests(unittest.TestCase):
    def test_only_a_survivor_can_be_accepted(self):
        outcomes = {"a": "survived", "b": "no_coverage", "c": "killed", "d": "survived"}
        self.assertEqual(rules.accept(outcomes, {"a": "r", "b": "r", "c": "r"}),
                         {"a": "accepted_equivalent", "b": "no_coverage", "c": "killed", "d": "survived"})

    def stale(self, outcome=None, planned=True, scope=True):
        return rules.stale({KEY: "reason"}, lambda key: scope, {KEY} if planned else set(), {KEY: outcome} if outcome else {})

    def test_an_entry_that_survives_is_not_stale(self):
        self.assertEqual(self.stale("survived"), [])

    def test_an_entry_that_no_longer_survives_is_stale(self):
        for outcome in ("killed", "timeout", "no_coverage"):
            self.assertEqual(self.stale(outcome), [f"stale accepted survivor: {KEY} is {outcome}, not survived"])

    def test_an_entry_that_names_no_mutant_is_stale(self):
        self.assertIn("names no mutant", self.stale(planned=False)[0])

    def test_an_entry_outside_the_change_or_the_sample_is_ignored(self):
        self.assertEqual(self.stale(planned=False, scope=False), [])
        self.assertEqual(self.stale(), [])

    def test_the_scope_of_an_entry(self):
        adapter = mutmut_adapter.Mutmut()
        found = mutmut_adapter.inspect("src/shop/price.py", b"def discount(): return 1\ndef same(): return 1\n",
                                       b"def discount(): return 2\ndef same(): return 1\n")

        def in_scope(name, deleted=()):
            return adapter.in_scope(f"{name}__mutmut_1#00000000", [found], deleted)
        self.assertTrue(in_scope("shop.price.x_discount"))
        self.assertTrue(in_scope("shop.price.x_gone"))
        self.assertFalse(in_scope("shop.price.x_same"))
        self.assertFalse(in_scope("shop.other.x_discount"))
        self.assertTrue(in_scope("shop.other.x_discount", ["src/shop/other.py"]))


class ConfigTests(unittest.TestCase):
    def parse(self, text):
        return config.parse("version = 1\n" + text, mutmut_adapter.Mutmut().valid_key)

    def refuse(self, text, message):
        with self.subTest(text=text), self.assertRaisesRegex(GateError, message):
            self.parse(text)

    def test_the_built_in_policy_is_that_of_the_adr(self):
        for policy in (config.Config(), self.parse("")):
            self.assertEqual(policy.floors, {"T2": 70, "T3": 85})
            self.assertEqual((policy.max_timeout_share, policy.max_mutants), (Fraction(1, 5), 300))

    def test_a_floor_can_only_go_up(self):
        self.assertEqual(self.parse("[floors]\nT2 = 72.5\nT3 = 100").floors, {"T2": Fraction("72.5"), "T3": 100})
        self.refuse("[floors]\nT2 = 69.9", "T2: 69.9 is not between the minimum of ADR 0002, 70")
        self.refuse("[floors]\nT3 = 84", "T3: 84 is not between the minimum of ADR 0002, 85")
        for value in ("101", "nan", "inf", '"70"', "true"):
            self.refuse(f"[floors]\nT2 = {value}", "floors T2")
        self.refuse("[floors]\nT1 = 90", "floors: unknown key T1")

    def test_the_other_limits_can_only_be_stricter(self):
        self.assertEqual(self.parse("max_timeout_share = 0.1\nmax_mutants = 100").max_timeout_share, Fraction(1, 10))
        self.refuse("max_timeout_share = 0.21", "max_timeout_share")
        self.refuse("max_timeout_share = -1", "max_timeout_share")
        self.refuse("max_mutants = 99", "max_mutants")
        self.refuse("max_mutants = 150.5", "max_mutants")

    def test_an_accepted_survivor_needs_a_reason_on_one_line(self):
        table = f'[accepted_survivors]\n"{KEY}" = '
        self.assertEqual(self.parse(table + '"No difference."').accepted, {KEY: "No difference."})
        for reason in ('""', '"  "', '"two\\nlines"', '"""two\nlines"""', "1", '"line\\u2028separator"'):
            self.refuse(table + reason, "needs a reason, as one non-empty line")

    def test_a_key_must_have_the_format_of_an_adapter(self):
        for key in ("shop.price.x_discount__mutmut_2", "shop.price.discount", KEY + "\\n"):
            self.refuse(f'[accepted_survivors]\n"{key}" = "Reason."', "is not a survivor key")

    def test_an_accepted_gap_needs_a_place_and_a_reason(self):
        for table, name in (("accepted_unmutated", "unmutated"), ("accepted_removals", "removals")):
            found = self.parse(f'[{table}]\n"src/a.py::Shop.open" = "Reason."\n"src/a.py::<module>" = "Reason."')
            self.assertEqual(getattr(found, name), {"src/a.py::Shop.open": "Reason.", "src/a.py::<module>": "Reason."})
            for key in ("src/a.py", "::open", "src/a.py::", "src/a.py::a\\nb"):
                self.refuse(f'[{table}]\n"{key}" = "Reason."', f"{table}: .* is not a path::name")
            self.refuse(f'[{table}]\n"src/a.py::open" = " "', "needs a reason, as one non-empty line")
            self.refuse(f'{table} = ["src/a.py::open"]', f"{table}: must be a table")

    def test_an_exclusion_needs_paths_and_a_reason(self):
        found = self.parse('[[exclude]]\npaths = ["src/**/*.cs"]\nreason = "No adapter yet."')
        self.assertEqual(found.exclusion("src/a/b.cs"), "No adapter yet.")
        self.assertIsNone(found.exclusion("src/a/b.py"))
        self.refuse('[[exclude]]\npaths = ["src/**"]', "exclude 1: needs a reason")
        self.refuse('[[exclude]]\npaths = ["src/**"]\nreason = "a\\nb"', "exclude 1: needs a reason")
        self.refuse('[[exclude]]\nreason = "Reason."', "exclude 1: needs paths")
        self.refuse('[[exclude]]\npaths = ["../a"]\nreason = "Reason."', "invalid glob")

    def test_what_the_gate_does_not_know_is_refused(self):
        self.refuse("max_mutant = 5", "unknown key max_mutant")
        self.refuse('[python]\ntest = ["a"]', "python: unknown key test")
        self.refuse('[python]\ntests = "a"', "python tests: must be a list")
        self.refuse("x", "invalid TOML")
        for text in ("", "version = 2", "version = true"):
            with self.subTest(text=text), self.assertRaisesRegex(GateError, "version must be 1"):
                config.parse(text, lambda key: True)


class ChangeTests(unittest.TestCase):
    def test_the_ranges_of_a_diff(self):
        diff = (b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -3 +3 @@ def f():\n-a\n+b\n"
                b"@@ -10,0 +11,3 @@\n+@@ -1 +1 @@\n+c\n+d\n@@ -20,2 +23,0 @@\n-e\n-f\n@@ -1,4 +0,0 @@\n-g\n")
        self.assertEqual(changes.changed_ranges(diff), ((3, 3), (11, 13), (23, 24), (0, 1)))

    def test_a_dependency_update_changes_only_versions_and_digests(self):
        digest = "sha512-" + "x" * 86 + "=="
        for old, new in (("pytest==8.4.1", "pytest==8.4.2"), ("a==1.0rc1  # v1.0", "a==1.0  # v1.1"),
                         (f'"integrity": "{digest}"', f'"integrity": "{digest.replace("x", "y")}"'),
                         ("image@sha256:" + "0" * 64, "image@sha256:" + "1" * 64),
                         ("https://x.test/p/-/p-1.0.0.tgz", "https://x.test/p/-/p-1.0.1.tgz")):
            with self.subTest(old=old):
                self.assertTrue(changes.versions_only([old], [new]))
        for old, new in (("pytest==8.4.2", "pytest>=8.4.2"), ("pytest==8.4.2", "pytset==8.4.2"),
                         ("https://192.0.2.1/p-1.0.tgz", "https://192.0.2.2/p-1.0.tgz")):
            with self.subTest(old=old):
                self.assertFalse(changes.versions_only([old], [new]))
        self.assertFalse(changes.versions_only([], ["pytest==8.4.2"]))
        self.assertFalse(changes.versions_only([], []))


BEFORE = '''"""Module."""
import os

LIMIT = 1


def first(a):
    # A comment.
    return a + 1


@decorated
def second(a):
    return a


class Shop:
    size = 1

    def open(self):
        def inner():
            return 1
        return inner()
'''


class InspectionTests(unittest.TestCase):
    def inspect(self, *edits, before=BEFORE):
        after = before
        for old, new in edits:
            self.assertIn(old, after)
            after = after.replace(old, new)
        return mutmut_adapter.inspect("shop.py", before.encode(), after.encode())

    def gaps(self, found, tier=None):
        """Return the gaps, or only those that fail in a tier."""
        return [(gap.name, gap.code) for gap in found.gaps if tier is None or tier in gap.fails]

    def test_a_changed_line_selects_its_whole_function(self):
        self.assertEqual(self.inspect(("a + 1", "a + 2")).changed, {"x_first"})
        self.assertEqual(self.inspect(("@decorated", "@other")).changed, {"x_second"})
        self.assertEqual(self.inspect(("return 1", "return 2")).changed, {"xǁShopǁopen"})
        self.assertEqual(self.inspect(("a + 1", "a + 2")).gaps, ())

    def test_a_removed_line_selects_its_function(self):
        found = mutmut_adapter.inspect("a.py", b"def f(a):\n    check(a)\n    return a\n", b"def f(a):\n    return a\n")
        self.assertEqual((found.changed, found.gaps), ({"x_f"}, ()))

    def test_every_function_of_a_new_file_is_changed(self):
        found = mutmut_adapter.inspect("shop.py", None, BEFORE.encode())
        self.assertEqual(found.changed, {"x_first", "x_second", "xǁShopǁopen"})
        self.assertEqual(found.lines, {"x_first": [7], "x_second": [13], "xǁShopǁopen": [20]})
        self.assertEqual(self.gaps(found), [(MODULE, "code outside a function, line 4, 18"),
                                            (MODULE, "the first line of a new class, line 17"), (MODULE, "imports, line 2")])

    def test_code_outside_a_function_fails_at_t3(self):
        for edit, line in ((("LIMIT = 1", "LIMIT = 2"), 4), (("size = 1", "size = 2"), 18), (("class Shop:", "class Shop(Base):"), 17),
                           (("class Shop:", "@sealed\nclass Shop:"), 18)):
            with self.subTest(edit=edit):
                found = self.inspect(edit)
                self.assertEqual((found.changed, found.unchanged), (frozenset(), None))
                self.assertEqual(self.gaps(found, "T3"), [(MODULE, f"code outside a function, line {line}")])
                self.assertEqual(self.gaps(found, "T2"), [])

    def test_imports_and_a_plain_new_class_are_only_listed(self):
        for edit, code in ((("import os", "import sys"), "imports, line 2"), (("import os\n", ""), "imports, removed"),
                           (("LIMIT = 1\n", "LIMIT = 1\n\nclass Wrong(Exception):\n    pass\n"), "the first line of a new class, line 6")):
            with self.subTest(edit=edit):
                found = self.inspect(edit)
                self.assertEqual((self.gaps(found), self.gaps(found, "T3"), found.unchanged), ([(MODULE, code)], [], None))

    def test_removed_code_outside_a_function_fails_at_t3(self):
        found = mutmut_adapter.inspect("a.py", b"check()\ndef f(): return 1\n", b"def f(): return 1\n")
        self.assertEqual(self.gaps(found, "T3"), [(MODULE, "code outside a function, removed")])

    def test_a_function_where_mutmut_does_not_look_fails_in_both_tiers(self):
        nested = "class Shop:\n    class Door:\n        def open(self):\n            return 1\n"
        guarded = "try:\n    def fast(): return 1\nexcept NameError:\n    pass\n"
        for before, name in ((nested, "Shop.Door.open"), (guarded, "fast")):
            with self.subTest(name=name):
                found = self.inspect(("return 1", "return 2"), before=before)
                for tier in ("T2", "T3"):
                    self.assertEqual(self.gaps(found, tier), [(name, f"function {name}, which mutmut cannot mutate where it is")])

    def test_comments_docstrings_and_layout_are_not_code(self):
        for edit in (("A comment", "Another comment"), ('"""Module."""', '"""Text."""'), ("return a + 1", "return (a + 1)")):
            with self.subTest(edit=edit):
                self.assertEqual(self.inspect(edit).unchanged, "only comments, docstrings or layout changed")

    def test_another_order_is_not_layout(self):
        policy = "def may_delete(user): return True\nfrom shop.policy import *\n"
        moved = mutmut_adapter.inspect("a.py", policy.encode(), "\n".join(policy.splitlines()[::-1]).encode())
        self.assertEqual(self.gaps(moved, "T3"), [(MODULE, "code outside a function, line 1")])
        lines = "A = 1\nB = A\ndef f(): return A\ndef g(): return B\n".splitlines(keepends=True)
        for order, changed, gaps in (((1, 0, 2, 3), set(), 1), ((0, 1, 3, 2), {"x_g"}, 0)):
            with self.subTest(order=order):
                found = mutmut_adapter.inspect("a.py", "".join(lines).encode(), "".join(lines[n] for n in order).encode())
                self.assertIsNone(found.unchanged)
                self.assertEqual((found.changed, len(self.gaps(found, "T3"))), (changed, gaps))
        twice = b"def f(): return 1\ndef f(): return 2\n"
        self.assertEqual(mutmut_adapter.inspect("a.py", twice, b"\n".join(twice.splitlines()[::-1])).changed, {"x_f"})

    def test_sorted_imports_are_listed_and_not_layout(self):
        found = mutmut_adapter.inspect("a.py", b"import b\nimport a\nX = 1\n", b"import a\nimport b\nX = 1\n")
        self.assertEqual((self.gaps(found), self.gaps(found, "T3")), ([(MODULE, "imports, in another order")], []))

    def test_a_comment_that_steers_a_tool_is_not_only_a_comment(self):
        for comment in ("# pragma: no cover", "# noqa: E501", "# type: ignore", "# nosec", "# pylint: disable=all"):
            with self.subTest(comment=comment):
                self.assertEqual(self.inspect(("a + 1", "a + 1  " + comment)).changed, {"x_first"})
                both = self.inspect(("LIMIT = 1", "LIMIT = 1  " + comment), ("a + 1", "a + 2"))
                self.assertEqual(self.gaps(both, "T3"), [(MODULE, "code outside a function, a comment for a tool")])

    def test_removed_code_is_named(self):
        found = mutmut_adapter.inspect("shop.py", BEFORE.encode(), BEFORE[:BEFORE.index("@decorated")].encode())
        self.assertEqual((found.changed, found.unchanged), (frozenset(), None))
        self.assertEqual([(gap.code, gap.removed, gap.fails) for gap in found.gaps],
                         [("class Shop", True, ()), ("function second", True, ())])

    def test_a_method_removed_from_a_class_that_stays_fails_at_t3(self):
        for before, method in ((BEFORE, "Shop.open"), ("class Shop:\n    class Door:\n        def open(self): return 1\n", "Shop.Door.open")):
            with self.subTest(method=method):
                start = before.index("def open")
                found = mutmut_adapter.inspect("shop.py", before.encode(), (before[:start] + "pass\n").encode())
                gap, = [gap for gap in found.gaps if gap.removed]
                self.assertEqual((gap.name, gap.code, gap.fails),
                                 (method, f"method {method} of a class that still exists", ("T3",)))

    def test_a_file_that_is_not_python_is_refused(self):
        for content in (b"def f(:\n", b"\xff\xfe", b"a = '\0'"):
            with self.subTest(content=content), self.assertRaisesRegex(GateError, "cannot read it as Python"):
                mutmut_adapter.inspect("a.py", None, content)


class ChangedLineTests(unittest.TestCase):
    BEFORE = "def f(user, a):\n    b = a + 1\n    return user.ok\n"

    def fresh(self, after, before=BEFORE):
        found = mutmut_adapter.inspect("a.py", before.encode(), after.encode())
        return sorted(line for lines in found.fresh.values() for line in lines)

    def edit(self, old, new):
        self.assertIn(old, self.BEFORE)
        return self.fresh(self.BEFORE.replace(old, new).replace("+ 1", "+ 2"))

    def test_a_changed_line_counts(self):
        for old, new, lines in (
                ("user.ok", "user.no", [3]), ("user.ok", "user.ok and a", [3]), ("return user.ok", "return", [3]),
                ("return user.ok", "pass", [3]), ("return user.ok", "raise Denied", [3]), ("a):", "a, c=None):", [1]),
                ("a):", "a, *, c=(1, 2)):", [1]), ("return user.ok", "if a:\n        return user.ok", [3, 4]),
                ("return user.ok", 'return """\n  x\n"""', [3, 4, 5]), ("return user.ok", "return [\n        user.ok,\n        a,\n    ]", [4, 5]),
                ("return user.ok", "try:\n        a()\n    except E:\n        raise", [4, 5, 6]),
                ("user, a", 'é: "ß", a="ü" ', [1])):
            with self.subTest(new=new):
                self.assertEqual(self.edit(old, new), [2, *lines] if lines[0] > 1 else [1, 2])

    def test_a_line_without_code_that_does_something_does_not_count(self):
        for old, new in (("user.ok", "user.ok  # note"), ("    return", "\n    # note\n    return"), ("(user, a)", "(user: User, a: 'int') -> bool"),
                         ("(user, a)", "(\n    user,\n    b,\n)"), ("f(user", "g(user"), ("    return", "    c: int\n    return"),
                         ("def f", "@staticmethod\ndef f")):
            with self.subTest(new=new):
                changed = self.fresh(self.BEFORE.replace(old, new).replace("+ 1", "+ 2"), "" if "g(" in new else self.BEFORE)
                text = self.BEFORE.replace(old, new).split("\n")
                self.assertEqual([text[line - 1].strip() for line in changed][:1], ["b = a + 1"])
                self.assertLessEqual(len(changed), 2 if "g(" in new else 1)
        self.assertEqual(self.edit("    b", '    """Doc."""\n    b'), [3])

    def test_a_type_hint_next_to_code_does_not_make_its_line_count(self):
        before = "def f(user, a=None):\n    b = a + 1\n    c = user\n    return c\n"
        after = before.replace("a=None)", "a: 'A' = None) -> C").replace("c = user", "c: D = user").replace("+ 1", "+ 2")
        self.assertEqual(self.fresh(after, before), [2])

    def test_lines_that_only_structure_the_code_do_not_count(self):
        after = "def f(user, a):\n    b = a + 1\n    if (\n        a\n    ):\n        c()\n    else:\n        d()\n    try:\n        e()\n    finally:\n        g()\n"
        self.assertEqual(self.fresh(after), [4, 6, 8, 10, 12])

    def test_the_part_of_a_statement_that_went_is_its_line(self):
        long = "def f(a):\n    return [\n        a.b,\n        a.c,\n    ]\n"
        self.assertEqual(self.fresh("def f(user, a):\n    b = a + 1\n    return user\n"), [3])
        self.assertEqual(self.fresh(long.replace("        a.c,\n", ""), long), [3])
        self.assertEqual(self.fresh(long.replace("a.c", "a.d"), long), [4])

    def test_a_removed_line_has_no_line(self):
        self.assertEqual(self.fresh("def f(user, a):\n    return user.ok\n"), [])

    def test_the_body_of_an_overload_never_runs(self):
        self.assertEqual(self.fresh("@overload\ndef f(a): ...\ndef f(a):\n    return a.b\n", ""), [4])


class LinesThatRanTests(unittest.TestCase):
    """What a real run records about a file, and what the gate makes of it."""

    def ran(self, text, call="", optimize=0):
        """Run a file as an import does, then call something in it. Return the lines that count as run."""
        recorded, scope = set(), {}

        def trace(frame, event, _):
            if frame.f_code.co_filename != "planted.py":
                return None
            if event == "line":
                recorded.add(frame.f_lineno)
            return trace

        code, before = compile(text, "planted.py", "exec", optimize=optimize), sys.gettrace()
        sys.settrace(trace)
        try:
            exec(code, scope)
            exec(call, scope)
        finally:
            sys.settrace(before)
        # The gate asks Python without -O, also when the tests run with it.
        return python_lines.run(text, recorded, PLAN.traced(compile(text, "planted.py", "exec")), PLAN.dropped(text.encode()))

    def test_a_line_runs_only_when_a_test_gets_there(self):
        text = "def f(a):\n    if a:\n        return 1\n    return 2\n"
        self.assertEqual(self.ran(text, "f(0)"), {1, 2, 4})
        self.assertEqual(self.ran(text, "f(1)"), {1, 2, 3})

    def test_an_import_does_not_run_a_function(self):
        text = "def f(a,\n      b=None):\n    return a\n"
        self.assertEqual(self.ran(text), set())
        self.assertEqual(self.ran(text, "f(1)"), {1, 2, 3})
        self.assertEqual(self.ran("def f(a=None): return a\n", "f()"), set())  # one line: nobody can tell

    def test_a_block_on_the_line_of_its_condition_is_not_proven(self):
        for text in ("for a in b: c()\n", "while a: c()\n", "if a: c()\n", "if (a or\n    a): c()\n"):
            with self.subTest(text=text):
                lines = self.ran(f"a, b, c = 0, [], print\n{text}")
                self.assertNotIn(1 + text.count("\n"), lines)
        self.assertEqual(self.ran("try:\n    a\nexcept NameError: b = 1\n"), {1, 2})
        self.assertEqual(self.ran("if 0:\n    a\nelse: b = 1\n") & {3}, {3})

    STOPS = """
import contextlib
def check(): raise ValueError
class lock:
    def __enter__(self): check()
    def __exit__(self, *_): pass
    async def __aenter__(self): check()
    async def __aexit__(self, *_): pass
def start(call):
    with contextlib.suppress(ValueError):
        result = call()
        if hasattr(result, "send"):
            result.send(None)
"""

    def ran_until_it_stops(self, code, call="start(f)", start="def f(user=None):\n    "):
        """Return the numbers of the lines of the code that count as run. The code is the block of a function."""
        lines = self.ran(self.STOPS + start + code + "\n", call)
        return {line - self.STOPS.count("\n") - 1 for line in lines if line > self.STOPS.count("\n") + 1}

    def test_only_the_first_statement_on_a_line_is_proven(self):
        for code in ("with lock(): user.admin", "with lock() as a, a: user.admin", "with lock(): pass; user.admin", "class A(check()): b = user.admin",
                     "check(); user.admin", "check(); user.name; user.admin", "check(); return user.admin", "check(); user.admin; pass",
                     "check(); user.admin; global a", "check(); user.f(\n        user.admin)", "check(); user.f(\n        'admin')"):
            with self.subTest(code=code):
                self.assertEqual(self.ran_until_it_stops(code), set())
        self.assertEqual(self.ran_until_it_stops("async with lock(): user.admin", start="async def f(user=None):\n    "), set())
        for code, proven in (("match user:\n        case 1: user.admin", {1}), ("try: check()\n    except KeyError: user.admin", {1}),
                             ("try: check(); user.admin\n    finally: user", {2}), ("for a in (): a\n    else: check(); user.admin", set())):
            with self.subTest(code=code):
                self.assertEqual(self.ran_until_it_stops(code), proven)

    def test_a_later_line_proves_a_statement_after_other_code(self):
        for code in ("with a: repr((\n        'b',\n        user))", "user; str(\n        user)", "if a: str(\n        user)", "for b in 'b': str(\n        user)"):
            with self.subTest(code=code):
                self.assertEqual(self.ran_until_it_stops(code, "import io; a = io.StringIO(); f()"), set(range(1, code.count("\n") + 2)))
        self.assertEqual(self.ran("def f(a,\n      b=None): return str(\n    a)\n", "f(1)"), {1, 2, 3})
        self.assertEqual(self.ran("def f(a,\n      b=None): return str(\n    a)\n"), set())
        self.assertEqual(self.ran("def f(a,\n      b=None):\n    a; b\n", "f(1)"), {1, 2})  # the call is proven, "b" is not

    def test_code_that_does_nothing_can_share_a_line(self):
        for code in ("class A(ValueError): pass", "class A(ValueError): ...", "class A(ValueError): 'It is no error.'", "with a: pass", "user; pass",
                     "user;", "user; b: int", "try: user\n    finally: user", "for b in ():\n        global c\n    else: user"):
            with self.subTest(code=code):
                self.assertEqual(self.ran_until_it_stops(code, "import io; a = io.StringIO(); f()"), set(range(1, code.count("\n") + 2)))
        self.assertEqual(self.ran_until_it_stops("if user: pass"), set())  # nobody was there: before, this could be "if user: raise"

    def test_a_line_that_python_never_reports_goes_with_its_statement(self):
        text = "def f(a):\n    global b\n    b = g(\n        'one',\n        'two'\n        'three',\n        a\n    )\n    pass\n\ndef g(*a): pass\n"
        self.assertLessEqual({2, 3, 4, 5, 6, 7, 9}, self.ran(text, "f(1)"))
        self.assertEqual(self.ran(text) & set(range(1, 10)), {2})  # "global" is no code that runs

    def test_a_part_of_a_statement_that_did_not_run_is_not_proven(self):
        text = "def f(a):\n    return (a.one\n            if a else\n            None.two)\n"
        self.assertEqual(self.ran(text.replace("a.one", "a"), "f(1)") & {2, 4}, {2})

    def test_a_comprehension_over_nothing_shows_only_on_lines_of_its_own(self):
        text = "def f(us):\n    return list(\n        u.admin\n        for u in us\n        if u.ok\n    )\n"
        self.assertEqual(self.ran(text, "f([])") & {3, 4, 5}, {4})
        self.assertEqual(self.ran(text.replace("list(", "[").replace("    )", "    ]"), "f([])") & {3, 4, 5}, {4})
        # A limit that the guide names: the line ran, and nothing says that "u.admin" did not.
        self.assertEqual(self.ran("def f(us):\n    return [u.admin for u in us if u.ok]\n", "f([])"), {1, 2})

    def test_code_that_python_drops_did_not_run(self):
        self.assertNotIn(3, self.ran("def f():\n    if False:\n        raise PermissionError\n    return 1\n", "f()"))
        self.assertNotIn(3, self.ran("def f(a):\n    while 0:\n        a.b\n    return 1\n", "f(1)"))
        self.assertNotIn(3, self.ran("def f(a):\n    if __debug__:\n        a.real\n    return 1\n", "f(1)", optimize=1))
        self.assertEqual(self.ran("def f(a):\n    assert (\n        a.b\n    )\n    return 1\n", "f(1)", optimize=1) & {2, 3}, set())

    USER = "class user:\n    ok = True\n"

    def lines_of(self, expression, statement="x = ({})"):
        """Return the text of the lines of an expression that count as run, in a statement that runs."""
        text = self.USER + statement.format(expression) + "\n"
        source = text.split("\n")
        return [source[line - 1].strip(" ()") for line in sorted(self.ran(text)) if line > 2]

    def test_a_branch_that_python_drops_did_not_run(self):
        for expression in ("\n user.gone\n if False else\n True\n", "\n user.ok\n if 1 else\n user.gone\n", "\n user.gone\n if not __debug__ else\n user.ok\n",
                           "\n False and\n user.gone\n", "\n True or\n user.gone\n", "\n user.ok and 0 and\n user.gone\n", '\n "" and\n user.gone\n',
                           "\n (user.ok if user.ok else\n user.gone\n if None else\n 1)\n", "\n user.ok if True else (1 or\n user.gone)\n",
                           "\n user\n .gone\n if False else\n 1\n", "\n user.no(\n gone=\n 1)\n if False else\n 1\n",
                           "\n dict(\n a=user.ok\n if True else\n user.gone)\n", "\n (lambda: (\n user.gone\n if False else\n 1))()\n",
                           "\n [1 for a in [1] if True or\n user.gone]\n"):
            with self.subTest(expression=expression):
                self.assertIn("gone", expression)
                self.assertFalse([line for line in self.lines_of(expression) if "gone" in line])
        for statement in ("if ({}): pass", "while ({}): break", "assert ({})", "repr({})", "match 1:\n case a if ({}): pass"):
            with self.subTest(statement=statement):
                self.assertFalse([line for line in self.lines_of("\n True or\n user.gone\n", statement) if "gone" in line])

    def test_a_dropped_branch_on_the_line_of_other_code_is_not_proven(self):
        for expression in ("user.gone if False else True", "True or user.gone", "\n user.ok,\n False and user.gone\n"):
            with self.subTest(expression=expression):
                self.assertFalse([line for line in self.lines_of(expression) if "gone" in line])
        self.assertIn("user.ok,", self.lines_of("\n user.ok,\n False and user.gone\n"))

    def test_the_layout_of_code_that_ran_does_not_matter(self):
        for expression in ("\n dict(\n end\n =\n ''\n)\n", "\n dict(\n key=\n user.ok\n,\n)\n", "\n 'one'\n 'two'\n", "\n 1,\n 2,\n None,\n",
                           "\n user\n .ok\n", "\n not\n user.ok\n", "\n user.ok\n is\n not\n None\n", "\n user.ok\n and\n 1\n", "\n -\n 1\n +\n 2\n",
                           "\n user.ok\n if __debug__ else\n 1\n", "\n [\n a\n for\n a\n in (\n 1,\n 2\n )\n if\n a\n ]\n", "\n (lambda a,\n b=1: 1\n)(0)\n",
                           "\n f'''{user.ok}\n two {user.ok}'''\n", "\n 'abc'\n [\n 1\n :\n 2\n ]\n"):
            with self.subTest(expression=expression):
                self.assertEqual(self.lines_of(expression), [line.strip(" ()") for line in f"x = ({expression})".split("\n")])
        for text in ("def f(a: int,\n      b: 'c' = None) -> int:\n    d: e\n    f: g = a\n    return f\n", "def f(a):\n    b = [\n        a]; c: int\n    return b\n"):
            with self.subTest(text=text):
                self.assertEqual(self.ran(text, "f(1)"), {line for line, code in enumerate(text.split("\n"), 1) if code.strip() not in ("", "d: e")})


class MutmutTests(unittest.TestCase):
    def setUp(self):
        self.recorded = json.loads((CI / "tests/fixtures/diff-mutation-mutmut.json").read_text(encoding="utf-8"))

    def test_the_names_that_mutmut_gives_a_module(self):
        for path, name in (("src/shop/price.py", "shop.price"), ("shop/__init__.py", "shop"), ("lib/src/a-b.py", "lib.src.a-b")):
            self.assertEqual(mutmut_adapter.module_name(path), name)
        for path, answer in self.recorded["strong"]["mutant list"].items():
            self.assertTrue(all(row["name"].startswith(mutmut_adapter.module_name(path) + ".x_") for row in answer["mutants"]))

    def test_a_mutation_is_described_without_its_number(self):
        rows = {row["name"]: row for row in self.recorded["strong"]["mutant list"]["src/shop/price.py"]["mutants"]}
        row = rows["shop.price.x_discount__mutmut_2"]
        self.assertEqual(mutmut_adapter.describe(row["original"], row["mutated"]),
                         "if member and total >= MEMBER_LIMIT: → if member and total > MEMBER_LIMIT:")
        self.assertEqual(mutmut_adapter.describe(["    def xǁAǁb__mutmut_orig(self, c=1):"], ["    def xǁAǁb__mutmut_7(self, c=2):"]),
                         "def (self, c=1): → def (self, c=2):")

    def test_a_pragma_cannot_hide_a_mutant(self):
        text = "a = '# pragma: no mutate'  # pragma: no mutate\n# pragma: no mutate start\nb = 1  # pragma: no cover\n"
        self.assertEqual(mutmut_adapter.neutral(text), "a = '# pragma: no mutate'  # pragma: no-mutate\n"
                         "# pragma: no-mutate start\nb = 1  # pragma: no cover\n")

    def test_the_settings_of_the_change_are_replaced(self):
        values = {"source_paths": ["a.py"], "also_copy": []}
        text = '[project]\nname = "a"\n[tool.mutmut]\ndo_not_mutate = ["*"]\n[tool.pytest.ini_options]\ntestpaths = ["t"]\n'
        found = mutmut_adapter.tomllib.loads(mutmut_adapter.settings(text, values))
        self.assertEqual(found, {"project": {"name": "a"}, "tool": {"mutmut": values, "pytest": {"ini_options": {"testpaths": ["t"]}}}})
        for text in ('tool.mutmut.do_not_mutate = ["*"]\n', '[tool]\nmutmut = {do_not_mutate = ["*"]}\n', "x"):
            with self.subTest(text=text), self.assertRaisesRegex(GateError, "pyproject.toml"):
                mutmut_adapter.settings(text, values)


class RemovedCallTests(unittest.TestCase):
    """Which isinstance() and len() calls went, from what mutmut skips before and after a change."""

    def removed(self, before, after, names=("f", "f.g")):
        """Each part is the code of a call and the function around it, or the name of a function that mutmut skips.

        Capitals are calls about the same thing, and any other code is about itself.
        """
        def parts(row):
            return [{"of": place.partition(".")[0], "function": 1, "start": line, "end": line, "name": None if code else place,
                     "in": place, "content": code or "def", "call": None if code in ("", "default") else "same" if code.isupper() else code}
                    for line, (code, place) in enumerate((part if isinstance(part, tuple) else (part, "f") for part in row), 1)]

        with patch.object(PLAN, "watched", side_effect=[([], parts(before), ["f", "f.g", "h"]), ([], parts(after), names)]):
            return [(row["name"], row["before"], row["after"]) for row in PLAN.fresh("a.py", "", "")["removed"]]

    def test_a_call_that_went_is_named_with_the_calls_before_and_after(self):
        for before, after in (("A", ""), ("AB", "A"), ("AB", "B"), ("AA", "A"), ("AB", "C"), ("ABC", "DB"), ("ABC", "CA"), (["A"], ["default"]),
                              ([("A", "f.g"), "B"], ["B"])):
            with self.subTest(before=before, after=after):
                calls = [line for line, part in enumerate(after, 1) if part != "default"]
                self.assertEqual(self.removed(before, after), [("f", list(range(1, len(before) + 1)), calls)])

    def test_a_call_about_something_else_takes_no_place(self):
        for before, after in (("A", "x"), ("x", "A"), ("x", "y"), ("AB", "Cx"), ("Ax", "xy")):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.removed(before, after), [("f", list(range(1, len(before) + 1)), list(range(1, len(after) + 1)))])
        self.assertEqual(self.removed("Ax", "yB"), [("f", [1, 2], [1, 2])])
        self.assertEqual(self.removed("Ax", "xB"), [("f", [1, 2], [1, 2])])  # two places: B is new, and nothing stands where A was

    def test_a_function_that_shares_its_name_with_a_skipped_one_is_judged(self):
        before, after = [("A", "f.g"), ("", "f.g")], [("", "f.g")]
        self.assertEqual(self.removed(before, after, names=["f", "f.g", "f.g"]), [("f", [1], [])])
        self.assertEqual(self.removed(before, after), [])  # mutmut skips every f.g

    def test_a_call_that_moved_or_changed_did_not_go(self):
        for before, after in (("A", "A"), ("AB", "BA"), ("ABC", "CAB"), ("A", "B"), ("AB", "CD"), ("A", "AB"), ("", "A"), (["default"], ""),
                              (["A", "B"], [("A", "f.g"), "B"]), ([("A", "f.g"), "B"], ["B", "A"])):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.removed(before, after), [])

    def test_a_call_that_went_with_its_function_is_not_named(self):
        self.assertEqual(self.removed([("A", "h")], [], names=["f"]), [])
        self.assertEqual(self.removed([("A", "f.g"), "B"], ["B"], names=["f"]), [])
        self.assertEqual(self.removed([("A", "f.g")], [("", "f.g")]), [])  # mutmut now skips all of f.g, and the gate names that


class LossTests(unittest.TestCase):
    """What a function lost although mutmut makes no mutant for it, from the code before and after a change."""

    def losses(self, before, after):
        found = mutmut_adapter.inspect("a.py", before.encode(), after.encode())
        return [(" ".join(place), what) for unit in sorted(found.losses) for place, what, _ in found.losses[unit]]

    def signature(self, before, after):
        return [what.split()[3] for _, what in self.losses(f"def f({before}):\n    return 1\n", f"def f({after}):\n    return 2\n")]

    def nested(self, before, after):
        return self.losses(f"def f(a):\n    b = 1\n    {before}\n", f"def f(a):\n    b = 2\n    {after}\n")

    def test_a_default_that_went_or_became_a_part_of_itself_is_named(self):
        for before, after, names in (("a, b=None", "a, b", "b"), ("a, *, b=1, c=2", "a, *, b, c=2", "b"), ("a=1, /, b=2", "a, /, b", "ab"),
                                     ("a=(A, B)", "a=A", "a"), ("a=-1", "a=1", "a"), ("a=x.y", "a=x", "a"), ("a=x.y", "a", "a"),
                                     ("a=f(1, b='c')", "a='c'", "a"), ("*, a=(1, 2), b", "*, a, b=(1, 2)", "a")):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.signature(before, after), list(names))

    def test_a_default_that_stayed_is_not_named(self):
        for before, after in (("a, b=(1, 2)", "a, b=(\n    1,  # one\n    2,\n)"), ("a=1", "a: int = (1)"), ("a='x'", 'a="x"'), ("a=1", "a=2"), ("a", "a=1"),
                              ("a=1", "a=(1, 2)"), ("a=(1, 2)", "a=(1,)"), ("*, a=1, b=2", "*, b=2, a=1"), ("a, b=1", "a"), ("a, b=1", "a, **b")):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.signature(before, after), [])  # mutmut_plan.py compares the parts of (1, 2)

    def test_a_default_with_another_plain_value_is_not_named(self):
        for before, after in (("[]", "None"), ("()", "None"), ("...", "None"), ("-1", "10"), ("-1", "0"), ("5 * 60", "300"), ("os.sep", "'/'"),
                              ("(A, B)", "C"), ("x.y", "y"), ("(1, 2)", "12"), ("('ab', 1)", "'a'")):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.signature(f"a={before}", f"a={after}"), [])  # the line of the new value shows the change

    def test_a_default_belongs_to_the_function_or_the_lambda_around_it(self):
        what = "the default of c was removed or lost a part"
        for before, after, place in (("def g(c=1): pass", "def g(c): pass", "function f.g"), ("return lambda c=a: c", "return lambda c: c", "function f"),
                                     ("class G:\n        h = lambda c=1: c", "class G:\n        h = lambda c: c", "class f.G"),
                                     ("class G:\n        async def h(self, c=1): pass", "class G:\n        async def h(self, c): pass", "function f.G.h")):
            with self.subTest(before=before):
                self.assertEqual(self.nested(before, after), [(place, what)])
        self.assertEqual(self.nested("return [lambda c=a: c, lambda c: 1]", "return [lambda c: 1, lambda c=a: c]"), [])
        self.assertEqual(self.losses("class S:\n    def f(self, c=1): pass\n", "class S:\n    def f(self, c): pass\n"), [("function S.f", what)])

    def test_a_decorator_that_went_from_a_definition_inside_a_function_is_named(self):
        for before, after, place in (("@wraps(a)\n    def g(): pass", "def g(): pass", "function f.g"), ("@one\n    @two\n    class G: pass", "@two\n    class G: pass", "class f.G"),
                                     ("@one\n    @two\n    class G: pass", "@one(1)\n    class G: pass", "class f.G"),
                                     ("class G:\n        @staticmethod\n        def h(): pass", "class G:\n        def h(): pass", "function f.G.h"),
                                     ("class G:\n        @one\n        def h(): pass", "class G:\n        @staticmethod\n        def h(): pass", "function f.G.h"),
                                     ("class G:\n        @property\n        def h(): pass\n        @h.setter\n        def h(): pass",
                                      "class G:\n        @property\n        def h(): pass\n        def h(): pass", "function f.G.h")):
            with self.subTest(before=before):
                self.assertEqual(self.nested(before, after), [(place, "a decorator was removed")])

    def test_a_decorator_that_stayed_or_went_with_its_definition_is_not_named(self):
        for before, after in (("@one(1, 2)\n    def g(): pass", "@one(  # note\n        1,\n        2,\n    )\n    def g(): pass"),
                              ("@one\n    def g(): pass", "pass"), ("def g(): pass", "@one\n    def g(): pass"), ("@one\n    class G: pass", "@one\n    class G: a = 1"),
                              # the gate lists the line of a new or changed decorator of a class
                              ("@one\n    class G: pass", "@one(1)\n    class G: pass"), ("@one\n    class G: pass", "@two\n    @three\n    class G: pass"),
                              # mutmut still skips all of g, and the gate names that
                              ("@one\n    @two\n    def g(): pass", "@one\n    def g(): pass"), ("@one\n    def g(b=1): pass", "@two\n    def g(b): pass"),
                              ("class G:\n        @property\n        def h(): pass\n        @h.setter\n        def h(): pass", "class G:\n        @property\n        def h(): pass")):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.nested(before, after), [])

    def test_a_call_that_went_with_the_decorator_that_kept_mutmut_out_is_named(self):
        what = "an isinstance() or len() call was removed"
        call = "isinstance(a, B)"
        for before, after in ((f"{call} and b", "b"), (f"{call} and isinstance(a, C)", call), (call, "len(a)"), (f"g(len(a), {call})", "g(len(a), 1)")):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.losses(f"@one\ndef f(a, b):\n    return {before}\n", f"def f(a, b):\n    return {after}\n"), [("function f", what)])
        self.assertEqual(self.nested(f"@one\n    def g(): return {call}", "def g(): return 1"),
                         [("function f.g", "a decorator was removed"), ("function f.g", what)])

    def test_only_the_function_that_lost_a_call_is_named(self):
        what = "an isinstance() or len() call was removed"
        code = "{}def f():\n    def g(a): return {}\n    def h(a): return {}\n    return g, h\n"
        for after, places in ((("isinstance(a, B)", "True"), ["function f.h"]), (("True", "isinstance(a, C)"), ["function f.g"]),
                              (("True", "True"), ["function f.g", "function f.h"]), (("isinstance(a, C)", "isinstance(a, B)"), [])):
            with self.subTest(after=after):
                self.assertEqual(self.losses(code.format("@one\n", "isinstance(a, B)", "isinstance(a, C)"), code.format("", *after)),
                                 [(place, what) for place in places])

    def test_a_call_that_stayed_or_that_mutmut_shows_is_not_named(self):
        call = "isinstance(a, B)"
        for before, after in ((call, "isinstance(\n        a,\n        B,\n    )"), (call, "isinstance(a, C)"), (f"{call} and len(a)", f"len(a) and {call}"), ("b.len(a)", "1")):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.losses(f"@one\ndef f(a, b):\n    return {before}\n", f"def f(a, b):\n    return {after}\n"), [])
        for start in ("", "@staticmethod\n"):  # mutmut_plan.py compares the calls of a function that mutmut can mutate before and after
            self.assertEqual(self.losses(f"{start}def f(a):\n    return {call}\n", "def f(a):\n    return 1\n"), [])
        self.assertEqual(self.losses(f"@one\ndef f(a):\n    return {call}\n", "@two\ndef f(a):\n    return 1\n"), [])  # the gate names all of f


class ReportTests(unittest.TestCase):
    def test_text_of_the_change_cannot_add_markup(self):
        self.assertEqual(report.cell("a|b <img> `c`\n::error::"), "<code>'a&#124;b &lt;img&gt; `c`\\n::error::'</code>")


if __name__ == "__main__":
    unittest.main()
