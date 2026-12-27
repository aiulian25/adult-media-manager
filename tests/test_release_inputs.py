"""Release inputs are checked, and a build says what it shipped (F24).

prepare-build.sh extracted the standalone Python without checking it, quietly
packaged the build host's ffmpeg when the pinned one could not be fetched, and
nothing stopped a binary for another CPU from going into the x86_64 packages. The
support report could only say whether a tool was found, not which copy it was.
"""

import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-release-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main
from app.core.api_guard import PUBLIC_API_PATHS

REPOSITORY = Path(__file__).resolve().parent.parent


def _prepare_pin(name: str) -> str:
    prepare = (REPOSITORY / "prepare-build.sh").read_text(encoding="utf-8")
    return re.search(rf'^{name}="([^"]+)"$', prepare, re.M).group(1)


# prepare-build.sh's own pins and cache path, so this test never carries a third copy.
PYTHON_SHA256 = _prepare_pin("PY_SHA256")
FFMPEG_BUILD = _prepare_pin("FFSTATIC_BUILD")
FFMPEG_ASSET = f"{FFMPEG_BUILD}-{_prepare_pin('FFSTATIC_ARCHNAME')}-gpl-{_prepare_pin('FFSTATIC_BRANCH')}"
FFMPEG_CACHE = Path("/tmp") / f"amm-{FFMPEG_ASSET}.tar.xz"
FFMPEG_SHA256 = _prepare_pin("FFSTATIC_SHA256")
COPIED_FILES = ("prepare-build.sh", "package.json", "package-lock.json", "Dockerfile",
                "requirements.lock", "requirements.txt", "tools/build-manifest.py",
                "tools/verify-release.py", "app/__init__.py", "app/core/__init__.py", "app/core/tools.py")
ELF_X86_64 = b"\x7fELF\x02\x01\x01" + bytes(11) + (62).to_bytes(2, "little") + bytes(44)
ELF_AARCH64 = b"\x7fELF\x02\x01\x01" + bytes(11) + (183).to_bytes(2, "little") + bytes(44)


def load_verifier():
    spec = importlib.util.spec_from_file_location("verify_release", REPOSITORY / "tools" / "verify-release.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verifier = load_verifier()


def executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _copied_into_the_image() -> set[str]:
    """Every path the Dockerfile copies from the build context."""
    dockerfile = (REPOSITORY / "Dockerfile").read_text(encoding="utf-8")
    copies = re.findall(r"^COPY (?!--from)(.+)$", dockerfile, re.M)
    return {source for line in copies for source in line.split()[:-1]}


def _sent_to_the_builder() -> set[str]:
    """What .dockerignore lets through: it refuses everything, then names exceptions."""
    lines = (REPOSITORY / ".dockerignore").read_text(encoding="utf-8").splitlines()
    return {line[1:] for line in lines if line.startswith("!")}


class BuildContextTest(unittest.TestCase):
    def test_only_what_the_image_copies_is_sent_to_the_builder(self):
        rules = (REPOSITORY / ".dockerignore").read_text(encoding="utf-8").splitlines()
        self.assertIn("*", rules, "everything is refused first")
        self.assertEqual(_sent_to_the_builder(), _copied_into_the_image())

    def test_secrets_and_local_state_are_not_among_the_exceptions(self):
        for kept_out in (".env", ".git", "node_modules", "dist", "tests", "bundled-python"):
            with self.subTest(path=kept_out):
                self.assertFalse(any(allowed.rstrip("/") == kept_out or allowed.startswith(kept_out + "/")
                                     for allowed in _sent_to_the_builder()))


class VersionTest(unittest.TestCase):
    def test_the_repository_carries_one_version(self):
        self.assertEqual(verifier.version_problems(REPOSITORY), [])

    def test_a_stale_lock_or_image_version_is_named(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("package.json", "package-lock.json", "Dockerfile"):
                shutil.copy(REPOSITORY / name, root / name)
            lock = json.loads((root / "package-lock.json").read_text())
            lock["version"] = "1.0.0"
            (root / "package-lock.json").write_text(json.dumps(lock))
            docker = (root / "Dockerfile").read_text().replace("ARG AMM_VERSION=", "ARG AMM_VERSION=0.0.")
            (root / "Dockerfile").write_text(docker)
            problems = verifier.version_problems(root)
        self.assertEqual(len(problems), 2, problems)
        self.assertTrue(any("package-lock.json says 1.0.0" in problem for problem in problems))
        self.assertTrue(any("Dockerfile" in problem for problem in problems))


class ArchitectureTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        shutil.copy(REPOSITORY / "package.json", self.root / "package.json")
        self.version = json.loads((self.root / "package.json").read_text())["version"]
        for folder in verifier.STAGED_FOLDERS:
            (self.root / folder).mkdir()
        (self.root / "bundled-python" / "python3").write_bytes(ELF_X86_64)
        (self.root / "bundled-packages" / "README").write_text("not a binary")
        self.manifest(arch="x86_64")

    def tearDown(self):
        self.directory.cleanup()

    def manifest(self, **fields):
        record = {"arch": "x86_64", "app_version": self.version} | fields
        (self.root / verifier.MANIFEST).write_text(json.dumps(record))

    def test_a_matching_staging_passes(self):
        os.symlink("/usr/lib/does-not-matter.so", self.root / "bundled-packages" / "link.so")
        self.assertEqual(verifier.staging_problems(self.root), [])

    def test_a_binary_for_another_cpu_fails(self):
        (self.root / "bundled-packages" / "module.so").write_bytes(ELF_AARCH64)
        problems = verifier.staging_problems(self.root)
        self.assertEqual(problems, ["bundled-packages/module.so is built for ELF machine 183, not x86_64"])

    def test_a_staging_left_from_another_cpu_fails(self):
        self.manifest(arch="aarch64")
        self.assertEqual(verifier.staging_problems(self.root),
                         [f"{verifier.MANIFEST} records aarch64, not x86_64"])

    def test_a_missing_or_stale_manifest_fails(self):
        self.manifest(app_version="0.0.1")
        self.assertTrue(any("records version 0.0.1" in p for p in verifier.staging_problems(self.root)))
        (self.root / verifier.MANIFEST).unlink()
        self.assertTrue(any("is missing" in p for p in verifier.staging_problems(self.root)))

    def test_nothing_staged_fails(self):
        shutil.rmtree(self.root / "bundled-tools")
        self.assertEqual(verifier.staging_problems(self.root),
                         ["bundled-tools/ is missing — run prepare-build.sh"])


@unittest.skipUnless(platform.machine() == verifier.ARCH and shutil.which("bash"), "needs bash on x86_64")
class PrepareBuildTest(unittest.TestCase):
    """prepare-build.sh in a throwaway copy, with a curl that never reaches the network."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name) / "repository"
        self.cache = Path(self.directory.name) / "cache"
        self.cache.mkdir()
        for name in COPIED_FILES:
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPOSITORY / name, self.root / name)
        executable(self.root / "tests" / "run_checks.py", "")
        executable(Path(self.directory.name) / "bin" / "curl",
                   '#!/bin/sh\nwhile [ "$1" != "-o" ]; do shift; done\necho "not the real file" > "$2"\n')

    def tearDown(self):
        self.directory.cleanup()

    def run_build(self, **variables):
        environment = dict(os.environ, TMPDIR=str(self.cache),
                           PATH=f"{Path(self.directory.name) / 'bin'}:{os.environ['PATH']}", **variables)
        environment.pop("PYTHONPATH", None)
        return subprocess.run(["bash", "prepare-build.sh"], cwd=self.root, env=environment,
                              capture_output=True, text=True, timeout=600)

    def shell(self, command):
        return subprocess.run(["bash", "-c", command], cwd=self.root, capture_output=True, text=True,
                              check=True).stdout.strip()

    def stage_python_and_packages(self):
        """What an earlier verified run left behind, so the run reaches the tools."""
        script = (self.root / "prepare-build.sh").read_text()
        version = re.search(r'^PY_VERSION="([^"]+)"', script, re.MULTILINE).group(1)
        executable(self.root / "bundled-python" / "bin" / "python3", "#!/bin/sh\necho Python 3.12.13\n")
        (self.root / "bundled-python" / ".amm-py").write_text(f"{version}-{verifier.ARCH} sha256:{PYTHON_SHA256}\n")
        packages = self.root / "bundled-packages"
        packages.mkdir()
        lock_hash = self.shell("sha256sum requirements.lock requirements.txt | sha256sum | awk '{print $1}'")
        (packages / ".req-hash").write_text(f"{lock_hash}-{verifier.ARCH}\n")

    def test_another_cpu_is_refused_before_anything_is_staged(self):
        """Releases are x86_64 only, and the bundled Python has to run on the build host."""
        executable(Path(self.directory.name) / "bin" / "uname", "#!/bin/sh\necho aarch64\n")
        result = self.run_build()
        self.assertEqual(result.returncode, 1, result.stdout[-2000:])
        self.assertIn("on an x86_64 host; this one is aarch64", result.stdout)
        self.assertFalse((self.root / "bundled-python").exists())

    def test_a_python_download_that_does_not_match_is_never_extracted(self):
        result = self.run_build()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match its pinned sha256 — nothing extracted", result.stdout)
        self.assertFalse((self.root / "bundled-python" / "bin").exists())
        self.assertEqual(list(self.cache.iterdir()), [], "the bad download is not kept")

    def test_the_host_ffmpeg_is_not_packaged_without_approval(self):
        self.stage_python_and_packages()
        result = self.run_build()
        self.assertEqual(result.returncode, 1, result.stdout[-2000:])
        self.assertIn("re-run with AMM_ALLOW_HOST_FFMPEG=1", result.stdout)
        self.assertFalse((self.root / "bundled-tools" / "build-manifest.json").exists())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs a host ffmpeg")
    def test_an_approved_host_ffmpeg_is_recorded_as_such(self):
        self.stage_python_and_packages()
        result = self.run_build(AMM_ALLOW_HOST_FFMPEG="1")
        self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
        manifest = json.loads((self.root / "bundled-tools" / "build-manifest.json").read_text())
        self.assertEqual(manifest["arch"], verifier.ARCH)
        self.assertEqual(manifest["tools"]["ffmpeg"]["source"], "host-copy")
        self.assertTrue(manifest["tools"]["ffmpeg"]["version"].startswith("ffmpeg version"))
        real = self.root / "bundled-tools" / "bin" / "ffmpeg.bin"
        self.assertEqual(manifest["tools"]["ffmpeg"]["sha256"], hashlib.sha256(real.read_bytes()).hexdigest())
        self.assertIn(f"staged for {verifier.ARCH}", result.stdout)

    @unittest.skipUnless(FFMPEG_CACHE.is_file(), "needs the cached pinned ffmpeg")
    def test_the_pinned_ffmpeg_is_recorded_with_its_version(self):
        cached = self.cache / FFMPEG_CACHE.name
        shutil.copy(FFMPEG_CACHE, cached)
        if hashlib.sha256(cached.read_bytes()).hexdigest() != FFMPEG_SHA256:
            self.skipTest("the cached tarball is not the pinned one")
        self.stage_python_and_packages()
        result = self.run_build()
        self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
        manifest = json.loads((self.root / "bundled-tools" / "build-manifest.json").read_text())
        for tool in ("ffmpeg", "ffprobe"):
            self.assertEqual(manifest["tools"][tool]["source"], "pinned-static")
            self.assertIn(FFMPEG_BUILD.removeprefix("ffmpeg-"), manifest["tools"][tool]["version"])
        self.assertEqual(manifest["python"]["sha256"], PYTHON_SHA256)


class ToolReportTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tools = Path(self.directory.name) / "bundled-tools"
        self.ffmpeg = self.tools / "bin" / "ffmpeg"
        executable(self.ffmpeg, '#!/bin/sh\necho "ffmpeg version 7.0.2-static https://johnvansickle.com/ffmpeg/"\n')
        self.record = {"source": "pinned-static", "sha256": hashlib.sha256(self.ffmpeg.read_bytes()).hexdigest()}
        absent = {"source": "absent", "sha256": None}
        manifest = {"target": "native", "arch": "x86_64", "app_version": "9.9.9",
                    "tools": {"ffmpeg": self.record, "ffprobe": absent}}
        (self.tools / "build-manifest.json").write_text(json.dumps(manifest))
        self.empty = Path(self.directory.name) / "empty"
        self.empty.mkdir()

    def tearDown(self):
        self.directory.cleanup()

    def report(self, **variables):
        names = ("AMM_FFMPEG", "AMM_FFPROBE", "AMM_MKVPROPEDIT", "AMM_MKVEXTRACT", "AMM_ATOMICPARSLEY")
        environment = {name: "" for name in names} | {"PATH": str(self.empty)} | variables
        with mock.patch.dict(os.environ, environment):
            return main._tool_report()

    def test_the_shipped_copy_is_named_with_its_version(self):
        report = self.report(AMM_FFMPEG=str(self.ffmpeg))
        self.assertEqual(report["build"]["app_version"], "9.9.9")
        self.assertEqual(report["tools"]["ffmpeg"], {
            "available": True, "version": "ffmpeg version 7.0.2-static https://johnvansickle.com/ffmpeg/",
            "shipped_as": "pinned-static", "origin": main.ORIGIN_SHIPPED})
        self.assertEqual(report["tools"]["ffprobe"]["origin"], main.ORIGIN_MISSING)
        self.assertEqual(report["tools"]["ffprobe"]["shipped_as"], "absent")

    def test_a_system_fallback_is_not_reported_as_shipped(self):
        system_ffprobe = self.empty / "ffprobe"
        executable(system_ffprobe, "#!/bin/sh\necho ffprobe version 6.1\n")
        report = self.report(AMM_FFMPEG=str(self.ffmpeg), PATH=str(self.empty))
        self.assertEqual(report["tools"]["ffprobe"]["origin"], main.ORIGIN_NOT_SHIPPED)
        self.assertEqual(report["tools"]["ffprobe"]["version"], "ffprobe version 6.1")

    def test_a_replaced_binary_is_not_reported_as_shipped(self):
        self.ffmpeg.write_text('#!/bin/sh\necho "ffmpeg version 4.4 something else"\n')
        report = self.report(AMM_FFMPEG=str(self.ffmpeg))
        self.assertEqual(report["tools"]["ffmpeg"]["origin"], main.ORIGIN_NOT_SHIPPED)
        self.assertEqual(report["tools"]["ffmpeg"]["version"], "ffmpeg version 4.4 something else")

    def test_without_a_manifest_the_origin_is_unrecorded(self):
        plain = self.empty / "ffmpeg"
        executable(plain, "#!/bin/sh\necho ffmpeg version 5\n")
        report = self.report()
        self.assertIsNone(report["build"])
        self.assertEqual(report["tools"]["ffmpeg"]["origin"], main.ORIGIN_UNRECORDED)

    def test_the_report_needs_the_token(self):
        self.assertNotIn("/api/tools", PUBLIC_API_PATHS)


if __name__ == "__main__":
    unittest.main()
