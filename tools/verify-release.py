#!/usr/bin/env python3
"""Release smoke check: one version everywhere, and native assets for the right CPU (F24).

    tools/verify-release.py                  # versions only (the check gate runs this)
    tools/verify-release.py --arch aarch64   # also the staged bundled-* folders

prepare-build.sh overwrites bundled-python/, bundled-packages/ and bundled-tools/
for one architecture at a time, and nothing stopped `npm run build` from packing
an arm64 staging into the x64 packages. Every ELF file there must now be built
for the requested CPU, and the build manifest must say the same.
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
MACHINES = {"x86_64": 62, "aarch64": 183}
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


def staging_problems(root: Path, arch: str) -> list[str]:
    problems = [f"{folder}/ is missing — run prepare-build.sh"
                for folder in STAGED_FOLDERS if not (root / folder).is_dir()]
    if problems:
        return problems
    wanted = MACHINES[arch]
    names = {number: name for name, number in MACHINES.items()}
    for folder in STAGED_FOLDERS:
        for directory, _subfolders, files in os.walk(root / folder):
            for name in files:
                path = Path(directory) / name
                machine = None if path.is_symlink() else elf_machine(path)
                if machine is not None and machine != wanted:
                    problems.append(f"{path.relative_to(root)} is built for "
                                    f"{names.get(machine, f'machine {machine}')}, not {arch}")
    manifest_path = root / MANIFEST
    if not manifest_path.is_file():
        return problems + [f"{MANIFEST} is missing — run prepare-build.sh"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    package = json.loads((root / "package.json").read_text(encoding="utf-8"))["version"]
    if manifest.get("arch") != arch:
        problems.append(f"{MANIFEST} records {manifest.get('arch')}, not {arch}")
    if manifest.get("app_version") != package:
        problems.append(f"{MANIFEST} records version {manifest.get('app_version')}, package.json says {package}")
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--arch", choices=sorted(MACHINES))
    parser.add_argument("--root", type=Path, default=REPOSITORY)
    arguments = parser.parse_args()
    problems = version_problems(arguments.root)
    if arguments.arch:
        problems += staging_problems(arguments.root, arguments.arch)
    for problem in problems:
        print(f"✗ {problem}")
    if problems:
        sys.exit(1)
    staged = f", staged for {arguments.arch}" if arguments.arch else ""
    print(f"✓ release metadata consistent{staged}")


if __name__ == "__main__":
    main()
