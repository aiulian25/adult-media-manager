#!/usr/bin/env python3
"""Release smoke check: one version everywhere, and native assets for the right CPU (F24).

    tools/verify-release.py            # versions only (the check gate runs this)
    tools/verify-release.py --staged   # also the staged bundled-* folders

Releases are x86_64 only. Nothing else stopped `npm run build` from packing a
binary for another CPU, such as a wrong-platform wheel or a staging left from an
older arm64 build. Every ELF file in bundled-python/, bundled-packages/ and
bundled-tools/ must be built for x86_64, and the build manifest must say the same.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
STAGED_FOLDERS = ("bundled-python", "bundled-packages", "bundled-tools")
MANIFEST = Path("bundled-tools") / "build-manifest.json"
ELF_MAGIC = b"\x7fELF"
ELF_HEADER_BYTES = 20
ELF_DATA_OFFSET = 5
ELF_LITTLE_ENDIAN = 1
ELF_MACHINE_OFFSET = 18
ARCH = "x86_64"
ARCH_ELF_MACHINE = 62   # EM_X86_64
DOCKER_VERSION = re.compile(r"^ARG AMM_VERSION=(\S+)$", re.MULTILINE)


def version_problems(root: Path) -> list[str]:
    package = json.loads((root / "package.json").read_text(encoding="utf-8"))["version"]
    lock = json.loads((root / "package-lock.json").read_text(encoding="utf-8"))
    docker = DOCKER_VERSION.search((root / "Dockerfile").read_text(encoding="utf-8"))
    found = {
        "package-lock.json": lock.get("version"),
        "package-lock.json packages[\"\"]": lock.get("packages", {}).get("", {}).get("version"),
        "Dockerfile AMM_VERSION": docker.group(1) if docker else None,
    }
    return [f"{where} says {value}, package.json says {package}"
            for where, value in found.items() if value != package]


def elf_machine(path: Path):
    with open(path, "rb") as stream:
        header = stream.read(ELF_HEADER_BYTES)
    if len(header) < ELF_HEADER_BYTES or not header.startswith(ELF_MAGIC):
        return None
    order = "little" if header[ELF_DATA_OFFSET] == ELF_LITTLE_ENDIAN else "big"
    return int.from_bytes(header[ELF_MACHINE_OFFSET:ELF_MACHINE_OFFSET + 2], order)


def staging_problems(root: Path) -> list[str]:
    problems = [f"{folder}/ is missing — run prepare-build.sh"
                for folder in STAGED_FOLDERS if not (root / folder).is_dir()]
    if problems:
        return problems
    for folder in STAGED_FOLDERS:
        for directory, _subfolders, files in os.walk(root / folder):
            for name in files:
                path = Path(directory) / name
                machine = None if path.is_symlink() else elf_machine(path)
                if machine is not None and machine != ARCH_ELF_MACHINE:
                    problems.append(f"{path.relative_to(root)} is built for ELF machine {machine}, not {ARCH}")
    manifest_path = root / MANIFEST
    if not manifest_path.is_file():
        return problems + [f"{MANIFEST} is missing — run prepare-build.sh"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    package = json.loads((root / "package.json").read_text(encoding="utf-8"))["version"]
    if manifest.get("arch") != ARCH:
        problems.append(f"{MANIFEST} records {manifest.get('arch')}, not {ARCH}")
    if manifest.get("app_version") != package:
        problems.append(f"{MANIFEST} records version {manifest.get('app_version')}, package.json says {package}")
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--staged", action="store_true", help="also check the staged bundled-* folders")
    parser.add_argument("--root", type=Path, default=REPOSITORY)
    arguments = parser.parse_args()
    problems = version_problems(arguments.root)
    if arguments.staged:
        problems += staging_problems(arguments.root)
    for problem in problems:
        print(f"✗ {problem}")
    if problems:
        sys.exit(1)
    staged = f", staged for {ARCH}" if arguments.staged else ""
    print(f"✓ release metadata consistent{staged}")


if __name__ == "__main__":
    main()
