"""Target resolution never accepts a path or inactive configuration."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from test_sfwf_stdlib import TOOLS
from sfwf import config, resolve


class ResolveTests(unittest.TestCase):
    def test_active_target_output_and_refusals(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, GITHUB_OUTPUT=directory + "/output"), mock.patch.object(config, "target", return_value={"status": "active"}) as read:
            self.assertEqual(resolve.resolve("demo"), "demo")
            self.assertEqual(Path(directory + "/output").read_text(), "target=demo\n")
            for name in ("../demo", "Demo", "a" * 32, "demo\n", ""):
                with self.subTest(name=name), self.assertRaises(config.ConfigError):
                    resolve.resolve(name)
            read.return_value = {"status": "removed"}
            with self.assertRaises(config.ConfigError):
                resolve.resolve("demo")
        resolve.register_push_resolver(lambda: "push-result")
        self.assertEqual(resolve.push(), "push-result")
        resolve.register_push_resolver(None)
