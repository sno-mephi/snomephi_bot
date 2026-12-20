#!/usr/bin/python3 -I
"""Root-owned server entry point for one restricted SSH key. Never run checkout scripts on the host."""

import json
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = "https://github.com/sno-mephi/snomephi_bot.git"
ROOT = Path("/opt/sno-test")
SERVICE = "sno-test"
PREVIOUS = "sno-test-previous"
ENTRY = "/usr/local/sbin/sno-test-deploy"
POLL = """import sqlite3,time
db=sqlite3.connect('file:/data/sno.sqlite?mode=ro',uri=True)
last=int(db.execute("SELECT value FROM meta WHERE key='poll'").fetchone()[0])
assert time.time()-last < 120
"""


def run(*args, data=None, timeout=120):
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE, check=True, timeout=timeout)
    return result.stdout.decode().strip()


def docker(*args):
    return run("docker", *args)


def inspect_service(name):
    info = json.loads(docker("container", "inspect", name))[0]
    mounts = {m["Destination"]: m["Source"] for m in info["Mounts"]}
    if mounts != {"/data": str(ROOT / "data"), "/run/token": str(ROOT / "token")}:
        raise RuntimeError("Unexpected container mounts")
    if info["Config"]["User"] != "10001:10001":
        raise RuntimeError("Unexpected service user")
    return info


def check_head(revision):
    head = run("git", "ls-remote", "--exit-code", REPO, "refs/heads/dev").split()[0]
    if head != revision:
        raise RuntimeError("Only the current dev commit may be deployed")


def build(revision):
    with tempfile.TemporaryDirectory() as work:
        git = ("git", "-C", work)
        run(*git, "init", "--bare", "--quiet")
        run(*git, "fetch", "--quiet", "--depth=1", "--no-tags", REPO, "refs/heads/dev")
        if run(*git, "rev-parse", "FETCH_HEAD") != revision:
            raise RuntimeError("Branch moved during fetch")
        # No checkout, Docker socket, data, token or server configuration in the build context.
        source = subprocess.check_output(
            [
                *git,
                "archive",
                revision,
                "Dockerfile",
                ".dockerignore",
                "pyproject.toml",
                "uv.lock",
                "main.py",
                "sno",
            ],
            timeout=30,
        )
        iid = Path(work) / "image"
        run(
            "docker",
            "build",
            "--iidfile",
            str(iid),
            "--label",
            f"org.opencontainers.image.revision={revision}",
            "-",
            data=source,
            timeout=480,
        )
        image = iid.read_text().strip()
        tests = Path(work) / "test_bot.py"
        tests.write_bytes(subprocess.check_output([*git, "show", f"{revision}:test_bot.py"], timeout=30))
        docker(
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            "384m",
            "--pids-limit",
            "64",
            "--mount",
            f"type=bind,src={tests},dst=/app/test_bot.py,readonly",
            image,
            "python",
            "-B",
            "-m",
            "unittest",
            "-q",
            "test_bot",
        )
        return image


def candidate(image, revision):
    return docker(
        "create",
        "--user",
        "10001:10001",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory",
        "384m",
        "--pids-limit",
        "64",
        "--stop-timeout",
        "75",
        "--log-opt",
        "max-size=5m",
        "--log-opt",
        "max-file=3",
        "--env-file",
        str(ROOT / ".env"),
        "--env",
        "TOKEN_FILE=/run/token",
        "--env",
        "DATA_DIR=/data",
        "--env",
        f"SNO_VERSION={revision}",
        "--mount",
        f"type=bind,src={ROOT}/data,dst=/data",
        "--mount",
        f"type=bind,src={ROOT}/token,dst=/run/token,readonly",
        "--health-cmd",
        "python -B -c " + shlex.quote(POLL),
        "--health-interval=20s",
        "--health-timeout=8s",
        "--health-start-period=50s",
        image,
    )


def wait_ready(container, started):
    # A recent heartbeat left in SQLite by the old process must not count.
    probe = POLL + "assert last > " + str(started)
    for _ in range(35):
        time.sleep(2)
        if docker("inspect", "-f", "{{.State.Running}}", container) != "true":
            break
        result = subprocess.run(
            ["docker", "exec", container, "python", "-B", "-c", probe],
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        if result.returncode == 0:
            return
    raise RuntimeError("No fresh Telegram poll")


def deploy(revision):
    check_head(revision)
    current = inspect_service(SERVICE)
    old = current["Id"]
    labels = current["Config"]["Labels"] or {}
    if labels.get("org.opencontainers.image.revision") == revision and current["State"]["Running"]:
        wait_ready(old, int(time.time()))
        return
    image = build(revision)
    check_head(revision)
    if docker("ps", "-aq", "--filter", f"name=^/{PREVIOUS}$"):
        previous = inspect_service(PREVIOUS)
        if previous["State"]["Running"]:
            raise RuntimeError("Unexpected active rollback container")
        docker("rm", previous["Id"])
    new = candidate(image, revision)
    try:
        docker("stop", old)
        # Snapshot the stopped database with the existing, known-good application.
        docker(
            "run",
            "--rm",
            "--network",
            "none",
            "--user",
            "10001:10001",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--mount",
            f"type=bind,src={ROOT}/data,dst=/data",
            inspect_service(old)["Image"],
            "python",
            "-B",
            "-m",
            "sno.sqlite.database",
            "backup",
            "--data",
            "/data",
        )
        docker("rename", old, PREVIOUS)
        docker("rename", new, SERVICE)
        started = int(time.time())
        docker("start", new)
        wait_ready(new, started)
        docker("update", "--restart", "unless-stopped", new)
    except Exception:
        if docker("inspect", "-f", "{{.State.Running}}", new) == "true":
            docker("stop", new)
        if docker("inspect", "-f", "{{.Name}}", old) != "/" + SERVICE:
            docker("rename", new, "sno-test-failed-" + new[:12])
            docker("rename", old, SERVICE)
        docker("start", old)
        docker("rm", new)
        raise


def main():
    if len(sys.argv) == 2 and re.fullmatch("[0-9a-f]{40}", sys.argv[1]):
        deploy(sys.argv[1])
        return
    signal.alarm(10)
    revision = sys.stdin.buffer.readline(42)
    signal.alarm(0)
    if not re.fullmatch(rb"[0-9a-f]{40}\n", revision):
        raise SystemExit("Expected one dev commit")
    sha = revision.strip().decode("ascii")
    # Keep the transaction alive on disconnect. The fixed unit also prevents overlapping switches.
    result = subprocess.run(
        ["systemd-run", "--unit=sno-test-deploy", "--collect", "--quiet", "--wait", ENTRY, sha], check=False
    )
    if result.returncode:
        raise SystemExit("Deployment failed. See the sno-test-deploy journal.")
    print("Verified sno-test at", sha)


if __name__ == "__main__":
    main()
