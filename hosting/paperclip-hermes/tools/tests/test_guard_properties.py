"""Generated plans and generated text for the plan guard and the deny-list."""

import copy
import hashlib
import os
import re
import sys
import tempfile
import unittest

# Hypothesis caches character tables on disk even without an example database: keep them out of the checkout.
STORAGE = tempfile.TemporaryDirectory()
os.environ.setdefault("HYPOTHESIS_STORAGE_DIRECTORY", STORAGE.name)

from hypothesis import assume, given, settings, strategies as st

from test_terraform_guards import TOOLS, module, plan

sys.path.insert(0, str(TOOLS))
deny = module("deny-list")

# Fixed seed and a bounded count: CI time and results stay the same from run to run.
BOUNDED = settings(max_examples=int(os.environ.get("SF_HYPOTHESIS_EXAMPLES") or 200),
                   database=None, deadline=None, derandomize=True)

VALUES = st.text("ab=", min_size=1, max_size=3)
VM_KIND = "Microsoft.Compute/virtualMachines"
VM_TYPES = ("azurerm_linux_virtual_machine", "azurerm_windows_virtual_machine", "azurerm_virtual_machine", "azapi_resource")
ACTIONS = (["update"], ["no-op"], ["read"], ["create"], ["delete", "create"], ["create", "delete"], ["forget"], [])
CUSTOM_DATA = (("custom_data",), ("body", "properties", "osProfile", "customData"))


def any_case(text):
    return st.sampled_from((text.lower(), text.upper(), text.title()))


@st.composite
def vms(draw):
    """A VM type and one state of it, with the protected values present or absent."""
    state = {"name": "fixture", "tags": {"owner": draw(VALUES)}, "body": {"properties": {"osProfile": {}}}}
    for tag in draw(st.sets(st.sampled_from(plan.LIVE_TAGS))):
        state["tags"][draw(any_case(tag))] = draw(VALUES)
    for path in CUSTOM_DATA:
        if draw(st.booleans()):
            put(state, path, draw(VALUES))
    typ = draw(st.sampled_from(VM_TYPES))
    if typ == "azapi_resource":
        state["type"] = draw(any_case(VM_KIND)) + "@2024-07-01"
    return typ, state


def put(state, path, value):
    for key in path[:-1]:
        state = state.setdefault(key, {})
    state[path[-1]] = value


def get(state, path):
    for key in path:
        state = state.get(key, {})
    return state or None


@st.composite
def protected_changes(draw):
    """A VM change in which one live tag or custom_data value differs or is unknown."""
    typ, before = draw(vms())
    after, unknown = copy.deepcopy(before), {}
    new = draw(st.none() | VALUES)
    if draw(st.booleans()):
        path = draw(st.sampled_from(CUSTOM_DATA))
        put(after, path, new)
        differs = get(before, path) != get(after, path)
    else:
        name = draw(st.sampled_from(plan.LIVE_TAGS))
        path = ("tags", draw(any_case(name)))
        if draw(st.booleans()):
            after["tags"] = {key: value for key, value in after["tags"].items() if key.lower() != name}
        if new is not None:
            after["tags"][path[1]] = new
        differs = before["tags"] != after["tags"]
    if draw(st.booleans()):
        put(unknown, path[:draw(st.integers(1, len(path)))], True)
    assume(differs or unknown)
    change = {"actions": draw(st.sampled_from(ACTIONS)), "before": before, "after": after, "after_unknown": unknown}
    return {"address": "fixture", "type": typ, "change": change}


JSON = st.recursive(st.none() | st.booleans() | st.integers(-1, 1) | st.sampled_from(("", "x", VM_KIND, "Locked")),
                    lambda inner: st.lists(inner, max_size=2) | st.dictionaries(st.sampled_from((
                        "tags", "body", "properties", "osProfile", "storageProfile", "dataDisks", "type",
                        "replace_triggers_external_values", "immutableStorageWithVersioning", *plan.LIVE_TAGS)), inner, max_size=3),
                    max_leaves=8)


class PlanGuardProperties(unittest.TestCase):
    @BOUNDED
    @given(protected_changes())
    def test_changed_or_unknown_protected_value_is_rejected(self, resource):
        for override in (False, True):
            self.assertTrue(plan.guard({"resource_changes": [resource]}, override), resource)

    @BOUNDED
    @given(vms(), st.sampled_from((["update"], ["no-op"])), st.booleans())
    def test_unchanged_protected_values_are_accepted(self, vm, actions, override):
        typ, state = vm
        change = {"actions": actions, "before": state, "after": {**state, "size": "changed"}, "after_unknown": {"id": True}}
        self.assertEqual(plan.guard({"resource_changes": [{"type": typ, "change": change}]}, override), [])

    @BOUNDED
    @given(vms(), st.sampled_from(plan.LIVE_TAGS).flatmap(any_case), st.booleans(), st.booleans())
    def test_new_vm_with_a_live_tag_is_rejected(self, vm, tag, known, override):
        typ, state = vm
        state["tags"] = {tag: "value"} if known else None
        unknown = {} if known else {"tags": {tag: True}}
        change = {"actions": ["create"], "before": None, "after": state, "after_unknown": unknown}
        self.assertTrue(plan.guard({"resource_changes": [{"type": typ, "change": change}]}, override))

    @BOUNDED
    @given(st.sampled_from((*VM_TYPES, "azurerm_storage_account", "azapi_update_resource", "azapi_resource_action")),
           st.fixed_dictionaries({}, optional={"actions": JSON, "before": JSON, "after": JSON, "after_unknown": JSON}))
    def test_malformed_changes_only_raise_errors_the_cli_reports(self, typ, change):
        try:
            plan.guard({"resource_changes": [{"type": typ, "change": change}]})
        except (AttributeError, TypeError, ValueError):
            pass


PRIVATE = "private-organization"
PLANTED = {
    "guid": st.uuids().filter(lambda value: value.int).map(str),
    "email": st.just("private-operator" + "@" + "real-mail.invalid"),
    "tailnet": st.just("host.tail123abc" + ".ts.net"),
    "private-name": st.just(PRIVATE),
}
# A neighbour that continues the value makes a different, longer value.
CONTINUES = {"guid": "[a-f0-9]", "email": "(?!)", "tailnet": "[a-z0-9]", "private-name": deny.TOKEN.pattern}
TEXT = st.text(st.characters(exclude_characters="%", codec="utf-8") | st.sampled_from("\"'`_-./:=&?\n"), max_size=6)


@st.composite
def wrapped(draw):
    """Text that hides one identifier, the line it is on and its kind."""
    kind = draw(st.sampled_from(sorted(PLANTED)))
    value = draw(PLANTED[kind].flatmap(any_case))
    before, after = (draw(TEXT) for _ in range(2))
    for neighbour in (before[-1:], after[:1]):
        if re.match(CONTINUES[kind], neighbour, re.I):
            before, after = before + '"', '"' + after
    parts = [before, value, after]
    for _ in range(draw(st.integers(0, deny.DECODE_PASSES))):
        text = "".join(parts)
        chosen = draw(st.sets(st.sampled_from(sorted(set(text))))) | {"%"}
        lower = draw(st.booleans())
        parts = ["".join(percent(char, lower) if char in chosen else char for char in part) for part in parts]
    return "".join(parts), parts[0].count("\n") + 1, kind


def percent(char, lower):
    return "".join(f"%{byte:02x}" if lower else f"%{byte:02X}" for byte in char.encode())


class DenyListProperties(unittest.TestCase):
    @BOUNDED
    @given(wrapped())
    def test_planted_identifier_is_found_on_its_line(self, planted):
        text, line, kind = planted
        private = {hashlib.sha256(PRIVATE.encode()).hexdigest()}
        self.assertIn((line, kind), set(deny.findings(text, set(), private)), text)


if __name__ == "__main__":
    unittest.main()
