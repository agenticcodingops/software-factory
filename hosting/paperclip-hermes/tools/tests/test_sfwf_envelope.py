"""Instance binding and encryption enforce the delivery boundary."""

import os
from pathlib import Path
import tempfile
import unittest

from test_sfwf_stdlib import TOOLS
from test_sfwf_config import guid
from test_sfwf_azure import RECIPIENT, OTHER
from sfwf import envelope


class EnvelopeTests(unittest.TestCase):
    def test_check_recipient_requires_current_binding(self):
        vm = guid(10)
        current = RECIPIENT + ";vm=" + vm
        envelope.check_recipient(current, vm, RECIPIENT)
        envelope.check_recipient(RECIPIENT + ";vm=" + vm.upper(), vm.upper(), RECIPIENT)
        for tag, recipient in ((RECIPIENT + ";vm=" + guid(11), RECIPIENT), (None, RECIPIENT), (current, OTHER), (RECIPIENT, RECIPIENT), (current + "\n", RECIPIENT)):
            with self.subTest(tag=tag), self.assertRaises(envelope.RecipientMismatch):
                envelope.check_recipient(tag, vm, recipient)
        self.assertEqual(envelope.tag_state(None, vm), envelope.ABSENT)
        self.assertEqual(envelope.tag_state("garbage", vm), envelope.STALE)

    def test_encrypt_only_pinned_age_and_ciphertext_type(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "age"
            binary.write_text("#!/bin/sh\nif [ \"$1\" = --version ]; then echo v1.2.1; else cat >/dev/null; printf 'age-encryption.org/v1\\nfixture'; fi\n")
            binary.chmod(0o755)
            encrypted = envelope.encrypt(b"fixture plaintext", RECIPIENT, binary=binary)
            self.assertIsInstance(encrypted, envelope.Ciphertext)
            self.assertNotIn("fixture", repr(encrypted))
            binary.write_text("#!/bin/sh\necho v0.0.1\n")
            with self.assertRaises(ValueError):
                envelope.encrypt(b"fixture", RECIPIENT, binary=binary)
        for value in (b"plaintext", "plaintext"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                envelope.Ciphertext(value)
        with self.assertRaises(ValueError):
            envelope.encrypt(b"fixture", "bad", binary="age")
