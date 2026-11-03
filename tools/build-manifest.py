#!/usr/bin/env python3
"""Record what a build actually shipped, so a release can be traced (F24).

    tools/build-manifest.py native --arch x86_64 --tools-dir bundled-tools \\
        --python-version 3.12.13+20260602 --python-sha256 <sha> \\
        --tool ffmpeg=pinned-static ... [--run-tools] --output bundled-tools/build-manifest.json
    tools/build-manifest.py docker --output /app/build-manifest.json

Each tool is recorded with how it got into the build (``pinned-static``,
``host-copy``, ``system-package`` or ``absent``), the sha256 of the program it
runs and, where the build host can run it, its version line. Docker builds also
list every installed Debian package, since the base image and apt float.
"""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPOSITORY))

from app.core.tools import VERSION_FLAGS, file_sha256, real_binary, tool_version  # noqa: E402

SOURCES = ("pinned-static", "host-copy", "system-package", "absent")
BUNDLED_NAMES = {"atomicparsley": "AtomicParsley"}
DOCKER_SOURCES = {"ffmpeg": "pinned-static", "ffprobe": "pinned-static"}
DOCKER_COMMANDS = {"atomicparsley": "AtomicParsley"}


def describe(path, tool, source, run):
    if source == "absent" or not path or not os.path.exists(path):
        return {"source": "absent", "version": None, "sha256": None}
    return {"source": source,
            "version": tool_version(path, tool) if run else None,
            "sha256": file_sha256(real_binary(path))}


def native(arguments):
    sources = dict(entry.split("=", 1) for entry in arguments.tool)
    unknown = {tool for tool in sources if tool not in VERSION_FLAGS} | {
        source for source in sources.values() if source not in SOURCES}
    if unknown:
        sys.exit(f"build-manifest: unknown tool or source: {', '.join(sorted(unknown))}")
    binaries = Path(arguments.tools_dir) / "bin"
    tools = {tool: describe(str(binaries / BUNDLED_NAMES.get(tool, tool)), tool,
                            sources.get(tool, "absent"), arguments.run_tools)
             for tool in VERSION_FLAGS}
    package = json.loads((REPOSITORY / "package.json").read_text(encoding="utf-8"))
    return {
        "target": "native",
        "arch": arguments.arch,
        "app_version": package["version"],
        "python": {"version": arguments.python_version, "sha256": arguments.python_sha256},
        "requirements_lock_sha256": file_sha256(str(REPOSITORY / "requirements.lock")),
        "tools": tools,
    }


def installed_packages():
    listing = subprocess.run(["dpkg-query", "-W", "-f", "${Package}=${Version}\\n"],
                             capture_output=True, text=True, check=True).stdout
    return dict(line.split("=", 1) for line in sorted(listing.splitlines()) if "=" in line)


def docker(_arguments):
    tools = {tool: describe(shutil.which(DOCKER_COMMANDS.get(tool, tool)), tool,
                            DOCKER_SOURCES.get(tool, "system-package"), True)
             for tool in VERSION_FLAGS}
    return {
        "target": "docker",
        "arch": platform.machine(),
        "app_version": os.environ.get("AMM_VERSION", ""),
        "python": {"version": platform.python_version(), "sha256": None},
        "requirements_lock_sha256": file_sha256(str(REPOSITORY / "requirements.lock")),
        "tools": tools,
        "debian_packages": installed_packages(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    modes = parser.add_subparsers(dest="mode", required=True)
    native_mode = modes.add_parser("native")
    native_mode.add_argument("--arch", required=True)
    native_mode.add_argument("--tools-dir", required=True)
    native_mode.add_argument("--python-version", required=True)
    native_mode.add_argument("--python-sha256", required=True)
    native_mode.add_argument("--tool", action="append", default=[], help="name=source")
    native_mode.add_argument("--run-tools", action="store_true", help="the host can run the bundled tools")
    native_mode.add_argument("--output", required=True)
    docker_mode = modes.add_parser("docker")
    docker_mode.add_argument("--output", required=True)
    arguments = parser.parse_args()
    manifest = native(arguments) if arguments.mode == "native" else docker(arguments)
    Path(arguments.output).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
