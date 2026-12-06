"""Runtime dependency boundary and isolated CLI execution."""

import ast
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
sys.path.insert(0, str(TOOLS))


class StdlibTests(unittest.TestCase):
    def test_stdlib_imports(self):
        from sfwf.selfref import CHECK
        sources = list((TOOLS / "sfwf").glob("*.py")) + [TOOLS / name for name in ("sf-workflow.py", "gate_history.py", "ref-bump-check.py")]
        texts = [(str(path), path.read_text()) for path in sources]
        texts.append(("self step", CHECK.split("\n", 1)[1].rsplit("\nPY", 1)[0]))
        for path, text in texts:
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, (ast.Import, ast.ImportFrom)) and not getattr(node, "level", 0):
                    names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module]
                    for name in names:
                        with self.subTest(path=path, module=name):
                            self.assertIn(name.split(".")[0], sys.stdlib_module_names | {"sfwf"} | ({"gate_history"} if Path(path).name in ("sf-workflow.py", "gate_history.py", "ref-bump-check.py") else set()))

    def test_isolated_help(self):
        with tempfile.TemporaryDirectory() as directory:
            env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
            result = subprocess.run([sys.executable, "-I", str(TOOLS / "sf-workflow.py"), "--help"], cwd=directory, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("self-verify", result.stdout)
