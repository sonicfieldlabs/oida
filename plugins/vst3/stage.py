"""Stage or roll back both macOS inserts in an explicitly selected directory."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid

BUNDLES = {
    "Oida": "A811CB04647A4B4BBD6577D70CCF2671",
    "OidaMulti": "C137210F212D4719B6288C919B02333F",
}


def inspect_bundle(bundle: Path, name: str):
    if bundle.is_symlink() or not bundle.is_dir():
        raise ValueError("Expected a regular Oída VST3 bundle")
    digest = hashlib.sha256()
    for child in sorted(bundle.rglob("*")):
        if child.is_symlink():
            raise ValueError("Refusing linked bundle contents")
        if child.is_file():
            digest.update(child.relative_to(bundle).as_posix().encode())
            digest.update(hashlib.sha256(child.read_bytes()).digest())
    module = (bundle / "Contents/Resources/moduleinfo.json").read_text()
    if BUNDLES[name] not in module or not (bundle / "Contents/MacOS" / name).is_file():
        raise ValueError(f"Unexpected {name} plugin")
    subprocess.run(
        ["/usr/bin/codesign", "--verify", "--strict", str(bundle)], check=True
    )
    return digest.hexdigest()


def install(source: Path, destination: Path, backup: Path):
    destination.mkdir(mode=0o755, exist_ok=True, parents=True)
    if destination.is_symlink() or destination.resolve() == source.resolve():
        raise ValueError("Use a distinct destination directory")
    if backup.resolve().is_relative_to(destination.resolve()):
        raise ValueError("Keep the rollback directory outside the host scan path")
    backup.mkdir(mode=0o700, parents=True, exist_ok=False)
    receipts = {}
    with tempfile.TemporaryDirectory(dir=destination, prefix=".oida-stage-") as tmp:
        for name in BUNDLES:
            target = destination / f"{name}.vst3"
            if target.is_symlink():
                raise ValueError("Refusing linked installation")
            staged = Path(tmp) / target.name
            original = source / target.name
            expected = inspect_bundle(original, name)
            shutil.copytree(original, staged)
            if inspect_bundle(staged, name) != expected:
                raise ValueError("Staged copy differs")
            previous = None
            if target.exists():
                previous = inspect_bundle(target, name)
                shutil.copytree(target, backup / target.name)
                if inspect_bundle(backup / target.name, name) != previous:
                    raise ValueError("Backup differs")
            receipts[name] = dict(current=expected, previous=previous)
        (backup / "receipt.json").write_text(json.dumps(receipts, indent=2) + "\n")
        replace_pair(destination, Path(tmp))


def replace_pair(destination: Path, staged: Path):
    moved, new = [], []
    try:
        for name in BUNDLES:
            target = destination / f"{name}.vst3"
            if target.exists():
                old = staged / (name + ".old")
                target.rename(old)
                moved.append((old, target))
            if (staged / target.name).exists():
                (staged / target.name).rename(target)
                new.append(target)
    except BaseException:
        for target in new:
            target.rename(staged / (target.name + ".failed-" + uuid.uuid4().hex))
        for old, target in moved:
            old.rename(target)
        raise


def rollback(destination: Path, backup: Path):
    receipts = json.loads((backup / "receipt.json").read_text())
    with tempfile.TemporaryDirectory(dir=destination, prefix=".oida-restore-") as tmp:
        for name in BUNDLES:
            target = destination / f"{name}.vst3"
            if inspect_bundle(target, name) != receipts[name]["current"]:
                raise ValueError("Installed bundle changed since this backup")
            if previous := receipts[name]["previous"]:
                saved = backup / target.name
                staged = Path(tmp) / target.name
                if inspect_bundle(saved, name) != previous:
                    raise ValueError("Backup changed")
                shutil.copytree(saved, staged)
                if inspect_bundle(staged, name) != previous:
                    raise ValueError("Restored copy differs")
        replace_pair(destination, Path(tmp))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "rollback"))
    parser.add_argument(
        "--source", type=Path, default=Path(__file__).parent / "build/VST3/Release"
    )
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    args = parser.parse_args()
    if args.action == "install":
        install(args.source, args.directory, args.backup)
    else:
        rollback(args.directory, args.backup)
