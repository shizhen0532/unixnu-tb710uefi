#!/usr/bin/env python3
"""Enable macOS automatic login inside an existing DBRDISK1 Data seed.

Run on a macOS host as root.  The packed seed is rebuilt without changing its
logical size or APFS volume UUID; the only edits are:
  * Library/Preferences/com.apple.loginwindow.plist -> autoLoginUser
  * private/etc/kcpassword -> loginwindow's XOR-obfuscated password
The account password itself is left untouched (the caller has verified that it
matches DATA_PASSWORD).
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import packed_ramdisk  # noqa: E402

LOGINWINDOW_PREFS = "Library/Preferences/com.apple.loginwindow.plist"
KCPASSWORD = "private/etc/kcpassword"
KCPASSWORD_KEY = bytes.fromhex("7d895223d2bcddeaa3b91f")


def run(cmd: list[str], check: bool = True, timeout: int = 600) -> subprocess.CompletedProcess:
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout)
    if check and result.returncode:
        raise SystemExit(f"command failed ({result.returncode}): {cmd}\n{result.stdout[-6000:]}")
    return result


def hdiutil_info() -> dict:
    return plistlib.loads(run(["hdiutil", "info", "-plist"]).stdout)


def image_entities(raw: Path) -> dict:
    wanted = raw.resolve()
    for image in hdiutil_info().get("images", []):
        candidate = image.get("image-path")
        if candidate and Path(candidate).resolve() == wanted:
            return image
    raise SystemExit(f"hdiutil does not report image {raw}")


def mount_points(image: dict) -> list[Path]:
    return [Path(e["mount-point"]) for e in image.get("system-entities", []) if e.get("mount-point")]


def disk_devices(image: dict) -> list[str]:
    return [e["dev-entry"] for e in image.get("system-entities", []) if e.get("dev-entry")]


def store_device(image: dict) -> str:
    devices = disk_devices(image)
    for device in devices:
        if re.fullmatch(r"/dev/disk\d+", device):
            return device
    if devices:
        match = re.match(r"(/dev/disk\d+)", devices[0])
        if match:
            return match.group(1)
    raise SystemExit("no disk device reported for seed image")


def choose_mount(raw: Path) -> tuple[Path, str, list[str]]:
    image = image_entities(raw)
    store = store_device(image)
    mounts = mount_points(image)
    if not mounts:
        run(["diskutil", "mountDisk", store], check=False)
        image = image_entities(raw)
        mounts = mount_points(image)
    if not mounts:
        print("system entities:", json.dumps(image.get("system-entities", []), indent=2), flush=True)
        raise SystemExit("APFS seed did not mount")
    candidates = [m for m in mounts if (m / "private").exists() or (m / "Library").exists()]
    mount = (candidates or mounts)[0]
    mounted_devices = [e["dev-entry"] for e in image.get("system-entities", []) if e.get("mount-point")]
    print(f"mounted {raw} at {mount} (store {store})", flush=True)
    return mount, store, mounted_devices


def detach(store: str, mounted_devices: list[str]) -> None:
    run(["sync"], check=False)
    for device in mounted_devices:
        for _ in range(5):
            result = run(["hdiutil", "detach", device], check=False, timeout=120)
            if result.returncode == 0:
                break
            time.sleep(2)
    for _ in range(10):
        result = run(["hdiutil", "detach", store], check=False, timeout=120)
        if result.returncode == 0:
            print(f"detached {store}", flush=True)
            return
        time.sleep(2)
    print(f"normal detach failed for {store}; forcing after sync", flush=True)
    run(["hdiutil", "detach", store, "-force"], check=False, timeout=120)


def kcpassword(password: str) -> bytes:
    data = password.encode() + b"\0"
    data += bytes(-len(data) % 12)
    return bytes(b ^ KCPASSWORD_KEY[i % len(KCPASSWORD_KEY)] for i, b in enumerate(data))


def write_root(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.chown(path, 0, 0)
    path.chmod(mode)


def remove_volume_logs(mount: Path) -> None:
    for name in (".fseventsd", ".Spotlight-V100"):
        path = mount / name
        if name == ".fseventsd" and path.is_dir():
            (path / "no_log").touch()
        for _ in range(10):
            if run(["rm", "-rf", str(path)], check=False, timeout=120).returncode == 0 and not path.exists():
                break
            time.sleep(1)
        else:
            print(f"warning: could not remove {path}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    if os.geteuid() != 0:
        raise SystemExit("edit_seed.py must run as root")
    user = os.environ.get("DATA_USER", "tb710fu")
    password = os.environ.get("DATA_PASSWORD", "")
    if not password:
        raise SystemExit("DATA_PASSWORD is required")

    blob = args.input.read_bytes()
    logical, extents = packed_ramdisk.regions(blob)
    print(f"seed logical {logical} bytes, extents {len(extents)}", flush=True)

    scratch = Path(tempfile.mkdtemp(prefix="tb710fu-seed-"))
    raw = scratch / "seed.raw"
    try:
        with raw.open("wb") as handle:
            handle.truncate(logical)
            for offset, data in extents:
                handle.seek(offset)
                handle.write(data)
        os.chmod(raw, 0o600)
        run(["hdiutil", "attach", "-imagekey", "diskimage-class=CRawDiskImage",
             "-nobrowse", "-readwrite", "-owners", "on", str(raw)])
        mount, store, mounted_devices = choose_mount(raw)
        try:
            prefs_path = mount / LOGINWINDOW_PREFS
            prefs = plistlib.loads(prefs_path.read_bytes()) if prefs_path.is_file() else {}
            prefs["autoLoginUser"] = user
            write_root(prefs_path, plistlib.dumps(prefs, fmt=plistlib.FMT_BINARY), 0o644)

            secret = kcpassword(password)
            write_root(mount / KCPASSWORD, secret, 0o600)

            check = plistlib.loads(prefs_path.read_bytes())
            if check.get("autoLoginUser") != user:
                raise SystemExit("autoLoginUser verification failed")
            if not (mount / KCPASSWORD).is_file() or (mount / KCPASSWORD).read_bytes() != secret:
                raise SystemExit("kcpassword verification failed")
            print(f"autoLoginUser={user} and kcpassword installed", flush=True)
            remove_volume_logs(mount)
        finally:
            detach(store, mounted_devices)

        args.output.parent.mkdir(parents=True, exist_ok=True)
        metadata = packed_ramdisk.pack(raw, args.output)
        os.chmod(args.output, 0o644)
        if metadata["bytes"] != logical:
            raise SystemExit("repacked seed changed logical size")
        print(json.dumps({"metadata": metadata, "autoLoginUser": user}, indent=2), flush=True)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    main()
