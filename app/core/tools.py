"""Resolution of external A/V tool binaries (ffmpeg / ffprobe).

One shared rule for every build target: an explicit AMM_FFMPEG / AMM_FFPROBE
environment variable wins (the Electron shell points these at the launchers in
resources/bundled-tools, assembled by prepare-build.sh — same mechanism as
AMM_MKVPROPEDIT / AMM_ATOMICPARSLEY); otherwise the bare command name resolves
on PATH exactly as before (Docker installs ffmpeg in the image; deb/rpm declare
it as a dependency). Core code never contains platform logic — the env vars are
set only by the packaging layer.
"""

import hashlib
import os
import subprocess
from typing import Optional

# How each tool reports its version. The build manifest and the support report
# both read versions this way, so the two always describe a tool alike.
VERSION_FLAGS = {
    "ffmpeg": "-version",
    "ffprobe": "-version",
    "mkvpropedit": "--version",
    "mkvextract": "--version",
    "atomicparsley": "--version",
}
_VERSION_TIMEOUT_S = 10
_HASH_CHUNK_BYTES = 1 << 20
# A bundled tool built from the host's copy is a launcher next to the real binary.
_LAUNCHED_BINARY_SUFFIX = ".bin"


# Media is opened as a local file only, so a file that is really a playlist can't
# make FFmpeg fetch URLs (A21). FFmpeg 8 refuses that by itself; this keeps it so
# if its defaults ever change. Goes right after the program, before the one input.
LOCAL_INPUT_ONLY = ("-protocol_whitelist", "file,pipe")


def ffmpeg_path() -> str:
    return os.environ.get("AMM_FFMPEG") or "ffmpeg"


def ffprobe_path() -> str:
    return os.environ.get("AMM_FFPROBE") or "ffprobe"


def real_binary(path: str) -> str:
    """The program a resolved tool path runs: the binary behind a launcher, or itself."""
    launched = path + _LAUNCHED_BINARY_SUFFIX
    return launched if os.path.isfile(launched) else os.path.realpath(path)


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tool_version(path: str, tool: str) -> Optional[str]:
    """The first line a tool prints about its version, or None if it cannot run."""
    try:
        result = subprocess.run([path, VERSION_FLAGS[tool]], capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=_VERSION_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = (result.stdout or result.stderr).strip().splitlines()
    return lines[0].strip() if lines else None
