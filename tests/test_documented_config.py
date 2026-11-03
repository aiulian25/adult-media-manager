"""The deployment guide's examples match the runtime, and its backup restores (F23).

DEPLOYMENT.md published port 8889 while the app listens on 8887, said the image
runs as `USER amm`, dropped every capability the entrypoint needs, backed up a
`./data` folder the shipped Compose file does not have, and "repaired" history as
`{"entries": [...]}` although it is a JSON array. The examples marked
`<!-- tested: NAME -->` in the guide are run here as written.
"""

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from app.core.history import RenameHistory

REPOSITORY = Path(__file__).resolve().parent.parent
GUIDE = REPOSITORY / "DEPLOYMENT.md"
README = REPOSITORY / "README.md"
COMPOSE = REPOSITORY / "docker-compose.yml"
IMAGE = "aiulian25/adult-media-manager:1.12.16"
PUBLISHED_IMAGE = "aiulian25/adult-media-manager:latest"
CANONICAL_REPOSITORY = "https://github.com/aiulian25/adult-media-manager"
HEALTH_TIMEOUT_S = 90


def tested_block(name: str) -> str:
    text = GUIDE.read_text(encoding="utf-8")
    marker = text.index(f"<!-- tested: {name} ")
    opening = text.index("```", marker)
    body_start = text.index("\n", opening) + 1
    return text[body_start:text.index("```", body_start)]


def default_port() -> str:
    return re.search(r"\$\{AMM_PORT:-(\d+)\}", COMPOSE.read_text(encoding="utf-8")).group(1)


def docker_ready() -> bool:
    if not shutil.which("docker"):
        return False
    probe = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True)
    return probe.returncode == 0


def run(*command, **settings):
    return subprocess.run(command, capture_output=True, text=True, check=True, **settings)


class GuideTest(unittest.TestCase):
    def test_every_example_uses_the_port_the_app_listens_on(self):
        guide = GUIDE.read_text(encoding="utf-8")
        port = default_port()
        self.assertNotIn("8889", guide + README.read_text(encoding="utf-8"))
        for example in (f"proxy_pass http://127.0.0.1:{port}", f"reverse_proxy localhost:{port}",
                        f"server.port={port}", f"curl http://localhost:{port}/api/health"):
            self.assertIn(example, guide)

    def test_state_lives_in_the_shipped_named_volume(self):
        volume = re.search(r"^\s+- ([\w-]+):/data$", COMPOSE.read_text(encoding="utf-8"), re.MULTILINE).group(1)
        for document in (GUIDE, README):
            text = document.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"\./data\b", f"{document.name} names a ./data folder")
            self.assertIn(f"{volume}:/data", text)

    def test_the_guide_does_not_rewrite_history(self):
        guide = GUIDE.read_text(encoding="utf-8")
        self.assertNotRegex(guide, r"""["']entries["']""")
        with tempfile.TemporaryDirectory() as directory:
            history = RenameHistory(Path(directory) / "history.json")
            history.add_entry(Path("/m/a.mp4"), Path("/m/b.mp4"), "rename", True)
            self.assertIsInstance(json.loads((Path(directory) / "history.json").read_text()), list,
                                  "the guide calls history a JSON array")

    def test_privileges_are_described_as_they_are(self):
        guide = GUIDE.read_text(encoding="utf-8")
        self.assertNotIn("USER amm", guide)
        self.assertNotRegex(REPOSITORY.joinpath("Dockerfile").read_text(), r"(?m)^USER ")
        for capability in ("CHOWN", "SETUID", "SETGID"):
            self.assertIn(f"- {capability}", tested_block("production-compose"))

    def test_links_point_at_the_real_repository(self):
        for document in (GUIDE, README):
            text = document.read_text(encoding="utf-8")
            self.assertNotIn("yourusername", text)
            self.assertIn(CANONICAL_REPOSITORY, text)


@unittest.skipUnless(docker_ready(), f"needs docker and the {IMAGE} image")
class DockerExamplesTest(unittest.TestCase):
    """Disposable containers and volumes, with this checkout's entrypoint."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="amm-guide-"))
        self.name = f"amm-guide-{uuid.uuid4().hex[:8]}"
        self.entrypoint = self.directory / "entrypoint.sh"
        shutil.copy(REPOSITORY / "docker-entrypoint.sh", self.entrypoint)
        self.entrypoint.chmod(0o755)
        self.cleanups = []

    def tearDown(self):
        for cleanup in reversed(self.cleanups):
            subprocess.run(cleanup, capture_output=True)
        subprocess.run(["docker", "run", "--rm", "-v", f"{self.directory}:/work", "--entrypoint", "chown",
                        IMAGE, "-R", f"{os.getuid()}:{os.getgid()}", "/work"], capture_output=True)
        shutil.rmtree(self.directory, ignore_errors=True)

    def free_port(self) -> int:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]

    def wait_healthy(self, container: str) -> dict:
        deadline = time.monotonic() + HEALTH_TIMEOUT_S
        while time.monotonic() < deadline:
            probe = subprocess.run(["docker", "exec", container, "sh", "-c",
                                    'curl -fsS "http://localhost:${AMM_PORT:-8887}/api/health"'],
                                   capture_output=True, text=True)
            if probe.returncode == 0:
                return json.loads(probe.stdout)
            time.sleep(1)
        logs = subprocess.run(["docker", "logs", container], capture_output=True, text=True)
        self.fail(f"{container} never answered /api/health:\n{logs.stdout[-1500:]}{logs.stderr[-1500:]}")

    def test_the_production_compose_example_starts_healthy(self):
        media = self.directory / "media"
        media.mkdir()
        compose = tested_block("production-compose").replace(PUBLISHED_IMAGE, IMAGE)
        compose = compose.replace("/mnt/media:/mnt/media", f"{media}:/mnt/media")
        (self.directory / "docker-compose.yml").write_text(compose)
        (self.directory / "override.yml").write_text(
            "services:\n  adult-media-manager:\n    container_name: " + self.name + "\n"
            "    environment:\n      - AMM_UPDATE_CHECK=0\n"
            f"    volumes:\n      - {self.entrypoint}:/usr/local/bin/docker-entrypoint.sh:ro\n")
        port = self.free_port()
        environment = dict(os.environ, AMM_PORT=str(port), PUID=str(os.getuid()), PGID=str(os.getgid()))
        compose_command = ["docker", "compose", "-p", self.name, "-f", str(self.directory / "docker-compose.yml"),
                           "-f", str(self.directory / "override.yml")]
        self.cleanups.append(compose_command + ["down", "-v"])
        run(*compose_command, "config", "--quiet", cwd=self.directory, env=environment)
        run(*compose_command, "up", "-d", "--wait", "--wait-timeout", str(HEALTH_TIMEOUT_S),
            cwd=self.directory, env=environment)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
            connection.sendall(b"GET /api/health HTTP/1.0\r\nHost: localhost\r\n\r\n")
            reply = b"".join(iter(lambda: connection.recv(4096), b"")).decode()
        self.assertIn("200 OK", reply.splitlines()[0])
        self.assertIn('"status":"healthy"', reply)
        inspected = json.loads(run("docker", "inspect", self.name).stdout)[0]
        self.assertEqual(inspected["HostConfig"]["CapDrop"], ["ALL"])

    def test_a_backup_restores_every_store(self):
        volume = f"{self.name}-data"
        backups = self.directory / "backups"
        run("docker", "volume", "create", volume)
        self.cleanups.append(["docker", "volume", "rm", "-f", volume])
        python = ["docker", "run", "--rm", "-v", f"{volume}:/data", "-v", f"{REPOSITORY}:/src:ro",
                  "-e", "PYTHONPATH=/src", "-e", "PYTHONDONTWRITEBYTECODE=1", "--entrypoint", "python", IMAGE, "-c"]
        run(*python, STATE_WRITER, "original")

        self.cleanups.append(["docker", "rm", "-f", self.name])
        run("docker", "run", "-d", "--name", self.name, "-v", f"{volume}:/data",
            "-v", f"{REPOSITORY}:/src:ro", "-v", f"{self.entrypoint}:/usr/local/bin/docker-entrypoint.sh:ro",
            "-e", "AMM_UPDATE_CHECK=0", "-e", f"PUID={os.getuid()}", "-e", f"PGID={os.getgid()}", IMAGE)
        self.wait_healthy(self.name)

        workspace = self.directory / "compose-folder"
        workspace.mkdir()
        (workspace / ".env").write_text("TPDB_API_KEY=not-a-real-key\n")
        for name in ("backup", "restore"):
            executable = workspace / f"{name}-amm.sh"
            executable.write_text(tested_block(f"{name}-script"))
            executable.chmod(0o755)
        environment = dict(os.environ, CONTAINER=self.name, IMAGE=IMAGE, BACKUP_DIR=str(backups))

        run("./backup-amm.sh", cwd=workspace, env=environment)
        archives = sorted(backups.glob("amm-data-*.tar.gz"))
        self.assertEqual(len(archives), 1)
        self.assertEqual(stat.S_IMODE(archives[0].stat().st_mode), 0o600)
        self.assertEqual(archives[0].stat().st_uid, os.getuid())
        self.assertEqual(len(list(backups.glob("env-*"))), 1)
        self.wait_healthy(self.name)

        run("docker", "exec", "-e", "PYTHONPATH=/src", self.name, "python", "-c", STATE_WRITER, "changed")
        time.sleep(1)   # a new archive name needs a new second
        run("./restore-amm.sh", str(archives[0]), cwd=workspace, env=environment)
        self.wait_healthy(self.name)

        restored = json.loads(run("docker", "exec", "-e", "PYTHONPATH=/src", self.name, "python", "-c", STATE_READER).stdout)
        self.assertEqual(restored, EXPECTED_ORIGINAL)
        before = sorted(backups.glob("amm-data-before-restore-*.tar.gz"))
        self.assertEqual(len(before), 1, "the state that was replaced is kept")
        settings = run("tar", "-xzOf", str(before[0]), "./settings.json").stdout
        self.assertEqual(json.loads(settings)["marker"], "changed")


# Writes one value into every store the guide lists, through the app's own classes.
STATE_WRITER = r"""
import json, sys
from pathlib import Path
from app.core.catalog import Catalog
from app.core.history import RenameHistory
from app.core.jobs import JobStore
marker = sys.argv[1]
data = Path("/data")
(data / "settings.json").write_text(json.dumps({"marker": marker}))
(data / "performer_aliases.json").write_text(json.dumps({"alias-" + marker: "Someone"}))
(data / "site_aliases.json").write_text(json.dumps({"site-" + marker: "Site"}))
(data / "history.json").unlink(missing_ok=True)
RenameHistory(data / "history.json").add_entry(Path("/m/" + marker), Path("/m/" + marker + ".new"), "rename", True)
catalog = Catalog(data / "catalog.db")
catalog.upsert_scanned([{"path": "/m/" + marker, "oshash": marker, "size": 1}])
catalog.close()
jobs = JobStore(data / "jobs.db")
jobs.create("job-" + marker, "embed", 3)
jobs.close()
"""

STATE_READER = r"""
import json
from pathlib import Path
from app.core.catalog import Catalog
from app.core.jobs import JobStore
data = Path("/data")
catalog = Catalog(data / "catalog.db")
paths = sorted(row[0] for row in catalog._conn.execute("SELECT path FROM files"))
catalog.close()
jobs = JobStore(data / "jobs.db")
print(json.dumps({
    "settings": json.loads((data / "settings.json").read_text())["marker"],
    # The app adds its built-in aliases at startup, so only ours are compared.
    "performer_aliases": sorted(k for k in json.loads((data / "performer_aliases.json").read_text()) if k.startswith("alias-")),
    "site_aliases": sorted(k for k in json.loads((data / "site_aliases.json").read_text()) if k.startswith("site-")),
    "history": [entry["old_path"] for entry in json.loads((data / "history.json").read_text())],
    "catalog": paths,
    "job": jobs.get("job-original") is not None and jobs.get("job-changed") is None,
}))
"""

EXPECTED_ORIGINAL = {
    "settings": "original",
    "performer_aliases": ["alias-original"],
    "site_aliases": ["site-original"],
    "history": ["/m/original"],
    "catalog": ["/m/original"],
    "job": True,
}


if __name__ == "__main__":
    unittest.main()
