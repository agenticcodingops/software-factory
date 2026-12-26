"""What the gate needs from a mutation tool. mutmut_adapter.py is the example to copy for another language.

The gate calls an adapter in this order: inspect() for each file, prepare(), plan(), run(), parse(). Only prepare() and
run() may execute anything from the repository under test. An adapter raises GateError when it cannot answer. It never
guesses, and it never leaves a mutant out in silence.
"""

from dataclasses import dataclass, field

OUTCOMES = ("killed", "timeout", "survived", "no_coverage", "compile_error", "runtime_error", "ignored",
            "accepted_equivalent")


@dataclass(frozen=True)
class Inspection:
    """What a parser sees in one changed file, before any tool runs."""
    path: str
    changed: frozenset = frozenset()  # the units (functions) to mutate
    units: frozenset = frozenset()  # every unit of the head file
    outside: bool = False  # code that belongs to no unit changed
    lines: tuple = ()  # the head lines of that code, when it has any
    unchanged: str | None = None  # why there is nothing to mutate; None when there is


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
    execute: object  # execute(command, cwd, name): run with the time limit and a clean environment, return the output
    options: object  # the command line
    versions: dict = field(default_factory=dict)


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
        """Return every Mutant of the changed units, without running a test."""
        raise NotImplementedError

    def run(self, context, mutants):
        """Run the tests against these mutants."""
        raise NotImplementedError

    def parse(self, context, mutants):
        """Return the outcome of each mutant by key. Never "accepted_equivalent": the gate decides that."""
        raise NotImplementedError
