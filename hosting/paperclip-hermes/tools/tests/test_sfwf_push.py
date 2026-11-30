"""Branch-only publishing never calls the pulls API."""

from unittest import mock

from test_sfwf_config import FakeAPITestCase
from sfwf import context, push


class PushTests(FakeAPITestCase):
    def setUp(self):
        super().setUp()
        self.exists = False
        def respond(method, path, body):
            if "matching-refs" in path:
                return 200, [{"ref": "refs/heads/sf/demo", "object": {"sha": "b" * 40}}] if self.exists else []
            return 200, {"tree": {"sha": "c" * 40}, "sha": "d" * 40}
        self.respond = respond

    def test_branch_and_path_refusals(self):
        for branch, files in (("main", {"config/demo.json": "{}"}), ("sf/demo", {".github/workflows/demo.yml": "text"}), ("sf/demo", {"config/../.github/demo": "text"}), ("sf/demo", {})):
            with self.subTest(branch=branch, files=files), self.assertRaises(ValueError):
                push.push_branch(branch, files)
        self.assertEqual(self.calls, [])
        self.exists = True
        with self.assertRaises(ValueError):
            push.push_branch("sf/demo", {"config/demo.json": "{}"})
        self.assertFalse(any(call[0] != "GET" for call in self.calls))

    def test_create_and_refresh(self):
        with mock.patch.object(context, "trusted_config_sha", return_value="a" * 40):
            self.assertIsNone(push.push_branch("sf/demo", {"config/demo.json": "{}"}))
            self.assertTrue(any(call[0] == "POST" and call[1].endswith("/git/refs") for call in self.calls))
            self.exists = True
            push.push_branch("sf/demo", {"config/demo.json": "{}"}, refresh=True)
        self.assertFalse(any("/pulls" in call[1] for call in self.calls))
        patch = next(call for call in self.calls if call[0] == "PATCH")
        self.assertFalse(patch[2]["force"])
