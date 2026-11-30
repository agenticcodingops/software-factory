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

    def test_refresh_replaces_omitted_branch_files_from_trusted_tree(self):
        trees = {"trusted-tree": {"config/kept.json": "trusted", "config/update.json": "old"},
                 "branch-tree": {"config/kept.json": "branch edit", "config/update.json": "branch"}}
        self.exists = True
        def respond(method, path, body):
            if "matching-refs" in path:
                return 200, [{"ref": "refs/heads/sf/demo", "object": {"sha": "b" * 40}}]
            if method == "GET" and "/git/commits/" in path:
                return 200, {"tree": {"sha": "trusted-tree" if path.endswith("a" * 40) else "branch-tree"}}
            if path.endswith("/git/trees"):
                trees["new-tree"] = dict(trees[body["base_tree"]], **{item["path"]: item["content"] for item in body["tree"]})
                return 200, {"sha": "new-tree"}
            return 200, {"sha": "d" * 40}
        self.respond = respond
        with mock.patch.object(context, "trusted_config_sha", return_value="a" * 40):
            push.push_branch("sf/demo", {"config/update.json": "new"}, refresh=True)
        self.assertEqual(trees["new-tree"], {"config/kept.json": "trusted", "config/update.json": "new"})
        commit = next(call for call in self.calls if call[0] == "POST" and call[1].endswith("/git/commits"))
        self.assertEqual(commit[2]["parents"], ["b" * 40])
        from test_sfwf_stdlib import TOOLS
        self.assertIn("Refresh replaces the branch tree", (TOOLS / "README.md").read_text())

    def test_create_and_refresh(self):
        with mock.patch.object(context, "trusted_config_sha", return_value="a" * 40):
            self.assertIsNone(push.push_branch("sf/demo", {"config/demo.json": "{}"}))
            self.assertTrue(any(call[0] == "POST" and call[1].endswith("/git/refs") for call in self.calls))
            self.exists = True
            push.push_branch("sf/demo", {"config/demo.json": "{}"}, refresh=True)
        self.assertFalse(any("/pulls" in call[1] for call in self.calls))
        patch = next(call for call in self.calls if call[0] == "PATCH")
        self.assertFalse(patch[2]["force"])
