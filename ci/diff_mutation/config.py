"""Read the config file of a consumer. An unknown key or a wrong value is an error, never a default."""

from dataclasses import dataclass, field
from fractions import Fraction
import re
import tomllib

from . import GateError, risk_map

# ADR 0002, Decision 3, item d. A config can only be stricter.
MINIMUM_FLOORS = {"T2": Fraction(70), "T3": Fraction(85)}
MAXIMUM_TIMEOUT_SHARE = Fraction(20, 100)
# A smaller sample says too little about a change.
SMALLEST_SAMPLE = 100
KEYS = {"version", "max_mutants", "max_timeout_share", "test_files", "floors", "exclude", "python", "accepted_survivors",
        "accepted_unmutated", "accepted_removals"}


@dataclass(frozen=True)
class Config:
    # The policy. The gate takes it from the base commit, so a change cannot relax its own check. The three accepted
    # lists are policy too, but an entry that the change removes does not count any more (cli.load_config).
    floors: dict = field(default_factory=lambda: dict(MINIMUM_FLOORS))
    max_timeout_share: Fraction = MAXIMUM_TIMEOUT_SHARE
    max_mutants: int = 300
    test_files: tuple = ()
    exclude: tuple = ()  # (globs, reason)
    accepted: dict = field(default_factory=dict)  # survivor key: reason
    unmutated: dict = field(default_factory=dict)  # "path::name" of code that the tool cannot mutate: reason
    removals: dict = field(default_factory=dict)  # "path::name" of a method that may go: reason
    # How to run the tests. The gate takes it from the head commit.
    requirements: tuple = ()
    tests: tuple = ()
    pytest_args: tuple = ()

    def exclusion(self, path):
        return next((reason for globs, reason in self.exclude if risk_map.matches_any(globs, path)), None)


def _keys(table, allowed, where):
    if not isinstance(table, dict):
        raise GateError(f"{where}: must be a table")
    for key in sorted(set(table) - set(allowed)):
        raise GateError(f"{where}: unknown key {risk_map.shown(key)}")


def _strings(value, where):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise GateError(f"{where}: must be a list of non-empty strings")
    return tuple(value)


def _globs(value, where):
    globs = _strings(value, where)
    for glob in globs:
        if not re.fullmatch(risk_map.GLOB, glob):
            raise GateError(f"{where}: invalid glob {glob!r}")
    return globs


def _number(value, where):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GateError(f"{where}: must be a number")
    try:
        return Fraction(str(value))
    except ValueError:  # nan and inf
        raise GateError(f"{where}: must be a finite number") from None


def _reason(value, where):
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise GateError(f"{where}: needs a reason, as one non-empty line")
    return value.strip()


def parse(text, valid_key):
    """Return the Config of a TOML text. valid_key says whether an adapter knows the format of a survivor key."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise GateError(f"config: invalid TOML: {error}") from None
    _keys(data, KEYS, "config")
    if type(data.get("version")) is not int or data["version"] != 1:
        raise GateError("config: version must be 1")

    floors = dict(MINIMUM_FLOORS)
    table = data.get("floors", {})
    _keys(table, MINIMUM_FLOORS, "floors")
    for tier, value in table.items():
        floors[tier] = _number(value, f"floors {tier}")
        if not MINIMUM_FLOORS[tier] <= floors[tier] <= 100:
            raise GateError(f"floors {tier}: {value} is not between the minimum of ADR 0002, {MINIMUM_FLOORS[tier]}, and 100")

    share = _number(data.get("max_timeout_share", 0.2), "max_timeout_share")
    if not 0 <= share <= MAXIMUM_TIMEOUT_SHARE:
        raise GateError(f"max_timeout_share: must be between 0 and the limit of ADR 0002, {float(MAXIMUM_TIMEOUT_SHARE)}")
    max_mutants = data.get("max_mutants", Config.max_mutants)
    if type(max_mutants) is not int or max_mutants < SMALLEST_SAMPLE:
        raise GateError(f"max_mutants: must be a whole number of at least {SMALLEST_SAMPLE}")

    exclude = []
    entries = data.get("exclude", [])
    if not isinstance(entries, list):
        raise GateError("exclude: must be a list of tables")
    for number, entry in enumerate(entries, 1):
        where = f"exclude {number}"
        _keys(entry, {"paths", "reason"}, where)
        if not entry.get("paths"):
            raise GateError(f"{where}: needs paths")
        exclude.append((_globs(entry["paths"], where), _reason(entry.get("reason"), where)))

    python = data.get("python", {})
    _keys(python, {"requirements", "tests", "pytest_args"}, "python")
    python = {key: _strings(value, f"python {key}") for key, value in python.items()}

    def accepted(name, valid, what):
        table = data.get(name, {})
        if not isinstance(table, dict):
            raise GateError(f"{name}: must be a table")
        for key in table:
            if not valid(key):
                raise GateError(f"{name}: {risk_map.shown(key)} is not {what}; copy it from the gate's report")
        return {key: _reason(reason, f"{name} {risk_map.shown(key)}") for key, reason in table.items()}

    def place(key):
        path, separator, name = key.partition("::")
        return bool(path and separator and name) and key.isprintable()

    return Config(floors=floors, max_timeout_share=share, max_mutants=max_mutants, exclude=tuple(exclude),
                  test_files=_globs(data.get("test_files", []), "test_files"), **python,
                  accepted=accepted("accepted_survivors", valid_key, "a survivor key"),
                  unmutated=accepted("accepted_unmutated", place, "a path::name"),
                  removals=accepted("accepted_removals", place, "a path::name"))
