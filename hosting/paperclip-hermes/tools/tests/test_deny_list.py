"""Exact results of the deny-list, called in process so that mutation testing reaches them."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_terraform_guards import TOOLS, module

sys.path.insert(0, str(TOOLS))
deny = module("deny-list")

# Built from parts, so that this file passes the deny-list itself.
GUID = "-".join(("1234abcd", "12ab", "34cd", "56ef", "1234567890ab"))
EMAIL = "private.operator" + "@" + "real-mail.invalid"
TAILNET = "host.tail123abc" + ".ts.net"
NAME = "Private-Organization"
DIGEST = hashlib.sha256(NAME.lower().encode()).hexdigest()


class DecodeTests(unittest.TestCase):
    def test_every_supported_encoding(self):
        text = "id: caf\u00e9 \u4e2d\n"
        plain = "plain text\n"
        for encoding, bom in (("utf-8", b"\xef\xbb\xbf"), ("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff"),
                              ("utf-32-le", b"\xff\xfe\x00\x00"), ("utf-32-be", b"\x00\x00\xfe\xff")):
            with self.subTest(encoding=encoding):
                self.assertEqual(deny.decode_text(bom + text.encode(encoding)), text)
                self.assertEqual(deny.decode_text(plain.encode(encoding)), plain)
                self.assertEqual(deny.decode_text("ab".encode(encoding)), "ab")
                # Most of the text decides the encoding, not all of it.
                self.assertEqual(deny.decode_text((plain + "\u0101").encode(encoding)), plain + "\u0101")
        self.assertEqual(deny.decode_text(b""), "")

    def test_text_that_is_not_clearly_one_encoding_is_refused(self):
        half = "a\u0101"
        for data, message in (
                (half.encode("utf-16-le"), "unsupported NUL-interleaved text"), (half.encode("utf-16-be"), "unsupported NUL-interleaved text"),
                (b"text \x00 text", "unsupported NUL-interleaved text"), (b"a\0\0b" * 2, "unsupported NUL-interleaved text"),
                (half.encode("utf-32-le"), "decoded text contains NULs"),
                (half.encode("utf-32-be"), "decoded text contains NULs"), (b"\xff\xfe" + "a\0".encode("utf-16-le"), "decoded text contains NULs")):
            with self.subTest(data=data), self.assertRaises(UnicodeError) as caught:
                deny.decode_text(data)
            self.assertEqual(str(caught.exception), message)
        for data in (b"\xff", b"\x00", b"\xff\xfea"):
            with self.subTest(data=data), self.assertRaises(UnicodeDecodeError):
                deny.decode_text(data)


class FindingsTests(unittest.TestCase):
    def test_spellings(self):
        self.assertEqual(list(deny.spellings("plain")), ["plain"])
        self.assertEqual(list(deny.spellings("%2541")), ["%2541", "%41", "A"])
        self.assertEqual(list(deny.spellings("%25252541")), ["%25252541", "%252541", "%2541", "%41"])

    def test_each_kind_is_found_on_its_line_in_any_case(self):
        for value, kind in ((GUID, "guid"), (EMAIL, "email"), (TAILNET, "tailnet"), (NAME, "private-name")):
            for spelling in (value, value.upper(), value.lower(), value.replace("-", "%2D").replace(".", "%2E")):
                with self.subTest(value=spelling):
                    self.assertIn((3, kind), list(deny.findings(f"first\n\n<{spelling}>\nlast", set(), {DIGEST})))
            with self.subTest(allowed=value):
                self.assertEqual(list(deny.findings(value.upper(), {value.lower()}, set())), [])
        self.assertEqual(list(deny.findings(f"{GUID} {EMAIL} {TAILNET} {NAME}", set(), {DIGEST})),
                         [(1, "guid"), (1, "email"), (1, "tailnet"), (1, "private-name")])
        self.assertEqual(list(deny.findings(NAME, set(), set())), [])

    def test_an_allowed_or_reserved_value_does_not_hide_the_next_one(self):
        noreply = "1+bot" + "@users.noreply.github.com"
        for harmless in (noreply, noreply.upper(), "example.ts.net", "test.ts.net", "Host.Example.ts.net", "a.b.test.ts.net", "*.example.ts.net"):
            with self.subTest(value=harmless):
                self.assertEqual(list(deny.line_findings(harmless, set(), set())), [])
        for first, second, kind in ((noreply, EMAIL, "email"), ("example.ts.net", TAILNET, "tailnet"), (GUID, GUID.replace("1", "2"), "guid")):
            with self.subTest(kind=kind):
                self.assertEqual(list(deny.line_findings(f"{first} {second}", {GUID}, set())), [kind])
        for value, kind in (("bot" + "@sub.users.noreply.github.com", "email"), ("notexample" + ".ts.net", "tailnet"),
                            ("example" + ".ts.net" + ".tail1" + ".ts.net", "tailnet")):
            with self.subTest(value=value):
                self.assertEqual(list(deny.line_findings(value, set(), set())), [kind])

    def test_patterns(self):
        """mutmut changes no code outside functions, so these cases check the patterns themselves."""
        for value in (GUID[:-1] + "g", "a" + GUID, GUID + "a", "name" + "@localhost", "name" + "@mail.x", "host.ts.network"):
            with self.subTest(harmless=value):
                self.assertEqual(list(deny.line_findings(value, set(), set())), [])
        for value, kind in (("a" + "@b.co", "email"), ("a.b+c" + "@mail-1.sub.real.invalid", "email"), ("h" + ".ts.net", "tailnet")):
            with self.subTest(value=value):
                self.assertEqual(list(deny.line_findings(f"({value})", set(), set())), [kind])
                # The match is the whole value, so an exact allow entry covers it.
                self.assertEqual(list(deny.line_findings(value, {value}, set())), [])
        for separator in "_@.+-":
            name = f"Private{separator}Name"
            with self.subTest(name=name):
                digest = hashlib.sha256(name.lower().encode()).hexdigest()
                self.assertEqual(list(deny.line_findings(f"({name})", set(), {digest})), ["private-name"])


class MainTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / "deny-list").mkdir()
        self.write("deny-list/allow.txt", "# comment\n\n  # indented comment\n  " + EMAIL.upper() + "  \n")

    def write(self, name, value):
        path = self.root / name
        path.write_bytes(value.encode() if isinstance(value, str) else value)
        return path

    def run_main(self, *arguments, listed=(), environment=None):
        def files(root):
            self.assertEqual(root, self.root)
            return [root / name for name in listed]
        environment = {} if environment is None else {"SF_PRIVATE_NAMES_HASH_FILE": str(environment)}
        with patch.object(sys, "argv", ["deny-list.py", *map(str, arguments)]), patch.object(deny, "files", files), \
                patch.dict(os.environ, environment), redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
            if not environment:
                os.environ.pop("SF_PRIVATE_NAMES_HASH_FILE", None)
            try:
                status = deny.main()
            except SystemExit as stop:
                status = stop.code
        return status, output.getvalue(), errors.getvalue()

    def test_entries_drop_comments_blank_lines_and_case(self):
        self.assertEqual(deny.entries(self.write("list.txt", "# a\n\n  B b \n #c\nd # e\n")), {"b b", "d # e"})

    def test_clean_tree(self):
        self.write("clean.txt", EMAIL)
        self.assertEqual(self.run_main("--root", self.root, listed=["clean.txt"]), (0, "deny-list: 0 finding(s)\n", ""))

    def test_the_current_directory_is_the_default_root(self):
        self.write("clean.txt", "clean")
        with patch.object(deny.Path, "cwd", return_value=self.root):
            self.assertEqual(self.run_main(listed=["clean.txt"]), (0, "deny-list: 0 finding(s)\n", ""))

    def test_findings_name_the_file_the_line_and_the_kind_once(self):
        self.write("a.txt", f"clean\n{GUID} {GUID}\n{TAILNET} {GUID}")
        self.write("binary", b"\xff\xff")
        self.write("c.txt", GUID)
        (self.root / "link").symlink_to(TAILNET)
        self.assertEqual(self.run_main("--root", self.root, listed=["a.txt", "binary", "link", "c.txt"]), (1, (
            "a.txt:2: denied guid\na.txt:3: denied guid\na.txt:3: denied tailnet\nbinary: denied undecodable text\n"
            "link:1: denied tailnet\nc.txt:1: denied guid\ndeny-list: 6 finding(s)\n"), ""))
        self.assertEqual(self.run_main("--root", self.root, listed=["binary", "binary"]),
                         (1, "binary: denied undecodable text\n" * 2 + "deny-list: 2 finding(s)\n", ""))

    def test_a_relative_root_is_resolved(self):
        self.write("a.txt", GUID)
        relative = os.path.relpath(self.root)
        self.assertEqual(self.run_main("--root", relative, listed=["a.txt"]), (1, "a.txt:1: denied guid\ndeny-list: 1 finding(s)\n", ""))

    def test_other_allow_list(self):
        self.write("a.txt", EMAIL)
        allow = self.write("other.txt", "")
        self.assertEqual(self.run_main("--root", self.root, "--allow", allow, listed=["a.txt"]),
                         (1, "a.txt:1: denied email\ndeny-list: 1 finding(s)\n", ""))

    def test_private_hashes_come_from_the_argument_or_the_environment(self):
        self.write("a.txt", NAME)
        hashes = self.write("hashes.txt", DIGEST.upper() + "\n")
        found = (1, "a.txt:1: denied private-name\ndeny-list: 1 finding(s)\n", "")
        self.assertEqual(self.run_main("--root", self.root, "--private-hashes", hashes, listed=["a.txt"]), found)
        self.assertEqual(self.run_main("--root", self.root, listed=["a.txt"], environment=hashes), found)
        self.assertEqual(self.run_main("--root", self.root, listed=["a.txt"]), (0, "deny-list: 0 finding(s)\n", ""))

    def test_configuration_errors_stop_the_run(self):
        prefix = "deny-list configuration/read error: "
        cases = (("--allow", "*.example.com\nplain\n", "allow entries must be exact strings"),
                 ("--private-hashes", DIGEST + "\n" + DIGEST[1:] + "\n", "private hash entries must be SHA-256 digests"),
                 ("--private-hashes", "g" * 64, "private hash entries must be SHA-256 digests"))
        for option, value, message in cases:
            with self.subTest(option=option, value=value):
                self.assertEqual(self.run_main("--root", self.root, option, self.write("config.txt", value)), (2, "", prefix + message + "\n"))
        for arguments, listed in ((("--allow", self.root / "absent"), ()), (("--private-hashes", self.root / "absent"), ()), ((), ["absent"])):
            with self.subTest(arguments=arguments):
                status, output, errors = self.run_main("--root", self.root, *arguments, listed=listed)
                self.assertEqual((status, output), (2, ""))
                self.assertTrue(errors.startswith(prefix) and "absent" in errors, errors)

    def test_help(self):
        status, output, _ = self.run_main("--help")
        self.assertEqual(status, 0)
        self.assertIn(deny.__doc__, output)


if __name__ == "__main__":
    unittest.main()
