"""What the gate needs from a mutation tool. mutmut_adapter.py is the example to copy for another language.

The gate calls an adapter in this order: inspect() for each file, prepare(), plan(), run(). Only prepare() and
run() may execute anything from the repository under test. An adapter raises GateError when it cannot answer. It never
guesses, and it never leaves a mutant out in silence.
"""

from dataclasses import dataclass, field

OUTCOMES = ("killed", "timeout", "survived", "no_coverage", "compile_error", "runtime_error", "ignored",
            "accepted_equivalent")
BOTH_TIERS, ONLY_T3, NO_TIER = ("T2", "T3"), ("T3",), ()
MODULE = "<module>"  # the name of the code of a file that belongs to no function


@dataclass(frozen=True)
class Gap:
    """A part of the change that no mutant checks: code that the tool cannot mutate, or code that is gone."""
    path: str
    name: str  # the name in accepted_unmutated or accepted_removals, for example "Shop.open"
    code: str  # the same for a reader
    fails: tuple = NO_TIER  # the tiers in which it fails, unless the base commit accepts it
    removed: bool = False
    # For changed lines of a function: (line, the code of its statement). At T3, Adapter.settle() must still judge them.
    lines: tuple = ()
    skipped: frozenset = frozenset()  # those of the lines where the tool skips the code that changed
    old: tuple = ()  # the code of the statements before the change that had other code that the tool skips


@dataclass(frozen=True)
class Inspection:
    """What a parser sees in one changed file, before any tool runs."""
    path: str
    changed: frozenset = frozenset()  # the units (functions) to mutate
    units: frozenset = frozenset()  # every unit of the head file
    lines: dict = field(default_factory=dict)  # the first line of each definition of a unit
    fresh: dict = field(default_factory=dict)  # for each changed unit, the changed lines that a mutant should touch
    code: dict = field(default_factory=dict)  # for each line, the code of its statement
    old_code: dict = field(default_factory=dict)  # the same before the change
    before: str = ""  # the text of the file before the change, or nothing when it cannot be read
    losses: dict = field(default_factory=dict)  # for each changed unit, what it lost although no mutant shows it
    gaps: tuple = ()
    unchanged: str | None = None  # why there is nothing to judge; None when there is


@dataclass(frozen=True)
class Mutant:
    key: str  # stable when lines move; the allowlist uses it
    path: str
    unit: str
    line: int
    change: str  # what the mutator did, on one line


@dataclass
class Context:
    """Where and how an adapter runs."""
    repository: object
    head: str
    config: object
    folder: object  # an empty folder for this adapter
    execute: object  # the Runner of cli.py: execute(command, cwd, name), or execute.attempt() to get the exit status
    options: object  # the command line
    versions: dict = field(default_factory=dict)
    unchanged: dict = field(default_factory=dict)  # non-mutable changes identified by the installed parser


class Adapter:
    language = ""
    level = ""  # what the tool can select, for example "function-scoped"
    suffixes = ()

    def valid_key(self, key):
        """Say whether a key has the format of this adapter."""
        raise NotImplementedError

    def in_scope(self, key, inspections, deleted):
        """Say whether the change could have made a listed survivor stale."""
        raise NotImplementedError

    def inspect(self, change):
        """Return the Inspection of a Change whose head file exists."""
        raise NotImplementedError

    def prepare(self, context):
        """Install the tool at its pinned version, and add the versions to context.versions."""
        raise NotImplementedError

    def plan(self, context, inspections):
        """Return every Mutant of the changed units, and a Gap for each changed part without one. Run no test.

        A part is a unit, a function inside a unit that the tool skips, the changed lines that no mutant touches, or a removed
        piece of code that the tool skips.
        """
        raise NotImplementedError

    def settle(self, context, gaps):
        """Return the final gaps for these gaps with lines, all of T3 files.

        A line fails when no test runs it, or when the tool skips the code that changed on it. Only listed: any other line.
        A line that this cannot decide counts as not run, and the code of its gap says so.
        """
        raise NotImplementedError

    def run(self, context, mutants):
        """Test these mutants, and return the outcome of each by key. Never "accepted_equivalent": the gate decides that.

        One mutant at a time, and each between two control runs: the same tests in the same order without a mutant.
        Raise GateError when a control run fails, because a failing test then says nothing about the mutant.
        """
        raise NotImplementedError
