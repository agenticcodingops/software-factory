"""Offline installer tests stub downloads, archives, signatures and POSIX tools."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_sfwf_stdlib import ROOT, TOOLS
from sfwf import install

NMAP = "7.94+git20230807.3be01efb1+dfsg-3build2"
PIN = "C874011F0AB405110D02105534365D9472D7468F"
DEFAULT_DOWNLOADS = (
    "https://github.com/rhysd/actionlint/releases/download/v1.7.7/actionlint_1.7.7_linux_amd64.tar.gz",
    "https://github.com/terraform-linters/tflint/releases/download/v0.66.0/tflint_linux_amd64.zip",
    "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz",
    "https://github.com/docker/compose/releases/download/v5.8.1/docker-compose-linux-x86_64",
)
DEFAULT_CHECKSUMS = (
    "023070a287cd8cccd71515fedc843f1985bf96c436b7effaecce67290e7e0757  actionlint.tar.gz",
    "22be11cadc25cd02401e94c0ccc91aa63467debb8485c2a755d98f4c0a9d1e2e  tflint.zip",
    "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb  gitleaks.tar.gz",
    "cf2713394ca63900da5d00e0be12045634cea93a504e1ab2f2ae24eed7f2d359  docker-compose",
)
STUB = r'''
import json, os, pathlib, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ['STUB_LOG'], 'a') as stream:
    stream.write(json.dumps([name, *args]) + '\n')
if name == 'curl':
    dest = pathlib.Path(args[args.index('-o') + 1])
    if dest.name.endswith('_SHA256SUMS'):
        dest.write_text('' if os.environ.get('MISSING_SUM') else 'a' * 64 + '  terraform_' + os.environ['TF_VERSION'] + '_linux_amd64.zip\n')
    else:
        dest.write_text('fixture\n')
elif name == 'tar':
    path = pathlib.Path(args[-1]); path.parent.mkdir(parents=True, exist_ok=True); path.write_text('fixture ' + str(path) + '\n')
elif name == 'unzip':
    pathlib.Path(args[-1]).write_text('fixture ' + args[-1] + '\n')
elif name == 'sha256sum':
    sys.stdin.read() if args[-1] == '-' else pathlib.Path(args[-1]).read_text()
    if os.environ.get('BAD_HASH'): sys.exit(1)
    print('fixture: OK')
elif name == 'gpg' and '--verify' in args:
    print(os.environ.get('SIGNATURE', '[GNUPG:] VALIDSIG ' + 'B' * 40 + ' 2026-11-30 1 0 4 0 1 8 00 C874011F0AB405110D02105534365D9472D7468F'))
elif name == 'gpg' and '--list-keys' in args:
    print(os.environ.get('KEYS', 'pub:-:2048:1:fixture:1:1920000000::::::\nfpr:::::::::C874011F0AB405110D02105534365D9472D7468F:\nsub:-:2048:1:fixture:1:1920000000::::::\nfpr:::::::::' + 'B' * 40 + ':\nsub:e:2048:1:fixture:1:1650413312::::::\nfpr:::::::::B36CBA91A2C0730C435FC280B0B441097685B676:'))
elif name == 'sudo':
    os.execvp(args[0], args)
elif name == 'dpkg-query':
    print(os.environ.get('PACKAGE_VERSION', '7.94+git20230807.3be01efb1+dfsg-3build2'), end='')
elif name == 'sed':
    print(os.environ.get('OS_CODENAME', 'noble'))
'''


class InstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "calls"
        self.log.touch()
        for name in ("curl", "unzip", "tar", "sha256sum", "gpg", "sudo", "apt-get", "dpkg-query", "sed"):
            path = self.bin / name
            path.write_text("#!" + sys.executable + "\n" + STUB)
            path.chmod(0o755)
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ["PATH"], STUB_LOG=str(self.log), TF_VERSION=(ROOT / ".terraform-version").read_text().strip())
        self.dest = self.root / "destination"

    def run_install(self, *args, expected=0, script=None, **env):
        self.log.write_text("")
        result = subprocess.run(["bash", str(script or ROOT / ("ci/install-host-tools.sh" if args else "ci/install-tools.sh")), str(self.dest), *args], cwd=self.root, env=dict(self.env, **env), capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, expected == 0, result.stdout + result.stderr)
        return result

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_default_exactly_four_tools_unchanged(self):
        self.run_install()
        names = ("actionlint", "tflint", "gitleaks", "docker-compose")
        self.assertEqual(set(p.name for p in self.dest.iterdir()), set(names))
        self.assertFalse(any(call[0] in ("sudo", "apt-get", "gpg") for call in self.calls()))
        self.assertEqual(len([call for call in self.calls() if call[0] == "curl"]), 4)
        # The default path as it was before --only existed (0ff2be8), pinned here so the check needs no git history
        # (CI uses a shallow clone) and keeps meaning the same after merge.
        urls = [call[call.index("-o") - 1] for call in self.calls() if call[0] == "curl"]
        self.assertEqual(urls, list(DEFAULT_DOWNLOADS))
        text = (ROOT / "ci/install-tools.sh").read_text()
        for line in DEFAULT_CHECKSUMS:
            with self.subTest(line=line):
                self.assertEqual(text.count(f"echo '{line}' | sha256sum -c -"), 1)

    def test_only_terraform_signature_and_checksum(self):
        result = self.run_install("--only", "terraform")
        self.assertEqual(set(p.name for p in self.dest.iterdir()), {"terraform"})
        urls = [call[call.index('-o') - 1] for call in self.calls() if call[0] == "curl"]
        version = self.env["TF_VERSION"]
        self.assertEqual(urls[:3], [f"https://releases.hashicorp.com/terraform/{version}/terraform_{version}{suffix}" for suffix in ("_linux_amd64.zip", "_SHA256SUMS", "_SHA256SUMS.sig")])
        (self.dest / "terraform").unlink()
        for env in ({"SIGNATURE": "[GNUPG:] GOODSIG fixture"}, {"SIGNATURE": "[GNUPG:] VALIDSIG " + "A" * 40}, {"SIGNATURE": "[GNUPG:] EXPKEYSIG fixture\n[GNUPG:] VALIDSIG " + PIN}, {"SIGNATURE": "[GNUPG:] REVKEYSIG fixture"}, {"MISSING_SUM": "yes"}, {"BAD_HASH": "yes"}):
            with self.subTest(env=env):
                self.run_install("--only", "terraform", expected=1, **env)
                self.assertFalse((self.dest / "terraform").exists())

    def test_terraform_signature_key_expiry_scope(self):
        valid = "[GNUPG:] VALIDSIG " + PIN + " 2026-11-30 1 0 4 0 1 8 00 " + PIN
        real_shape = "[GNUPG:] KEYEXPIRED 1650413312\n[GNUPG:] KEYEXPIRED 1650413312\n[GNUPG:] GOODSIG 34365D9472D7468F fixture\n" + valid
        self.run_install("--only", "terraform", SIGNATURE=real_shape)
        (self.dest / "terraform").unlink()
        for status in (valid + "\n" + valid, valid + "\n[GNUPG:] BADSIG fixture",
                       valid + "\n[GNUPG:] ERRSIG fixture", valid + "\n[GNUPG:] EXPKEYSIG fixture",
                       valid + "\n[GNUPG:] REVKEYSIG fixture", valid + "\n[GNUPG:] SIGEXPIRED 1",
                       real_shape.replace("VALIDSIG " + PIN, "VALIDSIG B36CBA91A2C0730C435FC280B0B441097685B676")):
            with self.subTest(status=status):
                self.run_install("--only", "terraform", SIGNATURE=status, expected=1)
                self.assertFalse((self.dest / "terraform").exists())
        for validity in ("e", "r"):
            with self.subTest(validity=validity):
                keys = "pub:" + validity + ":2048:1:fixture:1:1920000000::::::\nfpr:::::::::" + PIN + ":"
                self.run_install("--only", "terraform", SIGNATURE=valid, KEYS=keys, expected=1)
                self.assertFalse((self.dest / "terraform").exists())

    def test_terraform_empty_key_records_refuse_before_signature_awk(self):
        result = self.run_install("--only", "terraform", KEYS="", expected=1)
        self.assertIn("Empty signing key validity records", result.stderr)
        self.assertFalse((self.dest / "terraform").exists())
        self.assertFalse(any(call[0] in ("sha256sum", "unzip") for call in self.calls()))

    def test_nmap_pin_and_platform(self):
        self.run_install("--only", "nmap")
        self.assertIn(["sudo", "apt-get", "install", "-y", "--no-install-recommends", "nmap=" + NMAP], self.calls())
        self.run_install("--only", "nmap", expected=1, PACKAGE_VERSION="wrong")
        self.run_install("--only", "nmap", expected=1, OS_CODENAME="bookworm")
        self.assertFalse(any(call[0] in ("sudo", "apt-get") for call in self.calls()))

    def test_unknown_and_missing_tool_before_network(self):
        for args in (("--only",), ("--only", "unknown"), ("--other", "age")):
            with self.subTest(args=args):
                self.run_install(*args, expected=1)
                self.assertEqual(self.calls(), [])

    def test_unrelated_directory_uses_repository_version(self):
        (self.root / ".terraform-version").write_text("0.0.1\n")
        self.run_install("--only", "terraform")
        self.assertTrue(any(self.env["TF_VERSION"] in arg for call in self.calls() for arg in call if arg.startswith("https://releases.hashicorp.com/")))
        fake = self.root / "checkout"
        (fake / "ci").mkdir(parents=True)
        script = fake / "ci/install-host-tools.sh"
        script.write_text((ROOT / "ci/install-host-tools.sh").read_text())
        (fake / ".terraform-version").write_text("invalid-version\n")
        self.run_install("--only", "terraform", script=script, expected=1)
        self.assertEqual(self.calls(), [])

    def test_age_pinned_and_cli_one_to_one(self):
        self.run_install("--only", "age")
        self.assertEqual(set(p.name for p in self.dest.iterdir()), {"age"})
        with mock.patch.object(install.subprocess, "run") as run:
            for tool in ("age", "terraform", "nmap"):
                with self.subTest(tool=tool):
                    install.install(tool, self.dest)
                    self.assertEqual(run.call_args.args[0], ["bash", str(ROOT / "ci/install-host-tools.sh"), str(self.dest), "--only", tool])
        with self.assertRaises(ValueError):
            install.install("unknown", self.dest)
