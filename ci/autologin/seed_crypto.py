#!/usr/bin/env python3
"""Authenticated encryption for the TB710FU Data seed.

The seed carries the macOS account database and is passed through a public
GitHub release/artifact while it is being edited on a macOS runner.  Encrypt it
with a 256-bit key held in the repository secret SEED_KEY (base64, 32 bytes).
"""
from __future__ import annotations

import argparse
import base64
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"SEEDGCM1"
AD = b"tb710fu-seed-autologin-v1"


def key():
    raw = base64.b64decode(os.environ["SEED_KEY"], validate=True)
    if len(raw) != 32:
        raise SystemExit("SEED_KEY must decode to 32 bytes")
    return raw


def encrypt(source: Path, destination: Path) -> None:
    nonce = os.urandom(12)
    ciphertext = AESGCM(key()).encrypt(nonce, source.read_bytes(), AD)
    destination.write_bytes(MAGIC + nonce + ciphertext)
    print(f"encrypted {source} -> {destination} ({destination.stat().st_size} bytes)")


def decrypt(source: Path, destination: Path) -> None:
    blob = source.read_bytes()
    if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + 12 + 16:
        raise SystemExit("not a SEEDGCM1 seed")
    payload = blob[len(MAGIC):]
    plaintext = AESGCM(key()).decrypt(payload[:12], payload[12:], AD)
    destination.write_bytes(plaintext)
    print(f"decrypted {source} -> {destination} ({destination.stat().st_size} bytes)")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("encrypt", "decrypt"))
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.mode == "encrypt":
        encrypt(args.source, args.destination)
    else:
        decrypt(args.source, args.destination)


if __name__ == "__main__":
    main()
