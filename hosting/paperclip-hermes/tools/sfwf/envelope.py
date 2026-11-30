"""Recipient binding and age encryption. Plaintext stays on stdin."""

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import subprocess

RECIPIENT = r"age1[02-9ac-hj-np-z]{58}"
VMID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
CURRENT, STALE, ABSENT = "CURRENT", "STALE", "ABSENT"


class RecipientMismatch(ValueError):
    pass


@dataclass(frozen=True, repr=False)
class Ciphertext:
    data: bytes

    def __post_init__(self):
        if not isinstance(self.data, bytes) or not self.data.startswith(b"age-encryption.org/v1\n"):
            raise ValueError("age ciphertext required")

    def __repr__(self):
        return "Ciphertext(<redacted>)"


def parse_recipient_tag(value):
    if not isinstance(value, str):
        return None
    # Normalize only the GUID; the recipient alphabet remains strict and lowercase.
    parts = value.split(";vm=")
    if len(parts) != 2:
        return None
    match = re.fullmatch("(" + RECIPIENT + ");vm=(" + VMID + ")", parts[0] + ";vm=" + parts[1].lower())
    return match.groups() if match else None


def tag_state(value, vm_id):
    if value is None:
        return ABSENT
    parsed = parse_recipient_tag(value)
    return CURRENT if parsed and isinstance(vm_id, str) and parsed[1] == vm_id.lower() else STALE


def check_recipient(tag_value, vm_id, agent_recipient):
    if tag_state(tag_value, vm_id) != CURRENT or parse_recipient_tag(tag_value)[0] != agent_recipient:
        raise RecipientMismatch("recipient-mismatch")


def fingerprint(recipient):
    if not isinstance(recipient, str) or not re.fullmatch(RECIPIENT, recipient):
        raise ValueError("invalid recipient")
    return hashlib.sha256(recipient.encode("ascii")).hexdigest()


def encrypt(plaintext, recipient, *, binary):
    """binary is the absolute age path installed by install.age (v1.2.1)."""
    fingerprint(recipient)
    path = Path(binary)
    if not path.is_absolute():
        raise ValueError("absolute pinned age binary required")
    version = subprocess.run([str(path), "--version"], capture_output=True, text=True, check=True).stdout.strip()
    if version not in ("1.2.1", "v1.2.1"):
        raise ValueError("age v1.2.1 required")
    result = subprocess.run([str(path), "--encrypt", "--recipient", recipient], input=plaintext,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise ValueError("age encryption failed")
    return Ciphertext(result.stdout)
