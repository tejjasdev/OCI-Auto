"""SSH key pair for the new VM.

Oracle's Console can generate a key pair at launch, but the API cannot, and Oracle never keeps the private key
("without it the only remedy is a new instance"). So this tool generates the pair LOCALLY, BEFORE any launch, keeps the
private half on this server (0600) and NEVER prints it (an agent/terminal transcript must not contain it).
Platform images accept RSA, ECDSA and Ed25519 keys (Oracle docs: Managing Key Pairs on Linux Instances).
"""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ed25519


def fingerprint(public_key_line: str) -> str:
    """OpenSSH-style SHA256 fingerprint of an authorized_keys line."""
    blob = base64.b64decode(public_key_line.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def validate_public_line(line: str) -> str | None:
    """None if `line` is a structurally valid OpenSSH public key, else a human-readable problem.
    Catches truncated/mangled keys at 'plan' time instead of as a rejected launch at the one moment capacity exists."""
    parts = (line or "").split()
    if len(parts) < 2:
        return "does not look like an OpenSSH public key (expected: <type> <base64> [comment])"
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except ValueError:
        return "the key body is not valid base64 (truncated or mangled while copying?)"
    n = int.from_bytes(blob[:4], "big")
    if len(blob) < 4 + n or blob[4:4 + n] != parts[0].encode():
        return f"the key body does not match its declared type '{parts[0]}' (truncated, or the wrong file?)"
    return None


def generate(directory: Path, name: str, comment: str = "oci-a1-hunter") -> tuple[Path, Path]:
    """Create <directory>/<name> (private, 0600) and <name>.pub. Never overwrites anything."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    priv, pub = directory / name, directory / f"{name}.pub"
    for p in (priv, pub):
        if p.exists():
            raise FileExistsError(str(p))
    key = ed25519.Ed25519PrivateKey.generate()
    private = key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.OpenSSH, ser.NoEncryption())
    public = key.public_key().public_bytes(ser.Encoding.OpenSSH, ser.PublicFormat.OpenSSH).decode() + f" {comment}\n"
    fd = os.open(priv, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)     # O_EXCL: refuse to overwrite, 0600 from the first byte
    with os.fdopen(fd, "wb") as f:
        f.write(private)
    pub.write_text(public)
    os.chmod(pub, 0o644)
    return priv, pub
