#!/usr/bin/env python3
"""Smoke test of a compose profile: fresh start, a transcript, restart, cleanup.

    python3 scripts/compose_smoke.py local      [--data-dir] [--keep] [--fail-at STEP]
    python3 scripts/compose_smoke.py cpu-server [--data-dir] [--keep] [--image-tag TAG]

The script copies the profile's compose files and writes a .env into a scratch directory,
then, with its own compose project name and its own network names (no host port is published:
every call goes through `compose exec`):

1. builds the images (local only, from this checkout: targets api and cpu);
2. downloads the two smallest models (whisper-base, silero-vad-v6) into the scratch models directory;
3. starts the stack and waits until every service is healthy;
4. creates a tenant key (`keys create`; the key lives in this process's memory only);
5. uploads a synthetic recording, waits for its job and checks the transcript for the words it says;
6. runs `doctor` in every process of the profile;
7. stops the stack (its volumes stay), starts it again and checks that the containers are new
   and that the same transcript is still readable.

Isolation from a real stack on the same machine: the run uses its own compose project, its own
external and metrics network names (a network created for the run is removed by the run), and a
copy of the caller's environment that keeps only what Docker needs, so a DATABASE_URL or a
COMPOSE_* variable exported in the shell reaches nothing.

Cleanup runs on every way out (success, a failed step, an exception, SIGTERM, Ctrl-C): the stack
goes down with its volumes and the images it built, the run's networks are removed, and the
scratch directory is emptied through a container (its files belong to uid 10005 on Linux) and
removed. Signals are ignored while the cleanup runs, so a second Ctrl-C does not abort it. Every
removal is checked: containers, volumes, networks and images carrying the run's project are
listed afterwards, and anything left, or a listing that fails, is reported and makes the run fail.
A network that is already gone is not a problem. A failed step prints the last log lines of each
service that is not healthy, with the run's secrets redacted. Without Docker on PATH the script
exits with status 2 before it creates anything.
--keep leaves everything for inspection. --data-dir sets SPEECH_DATA_DIR (blobs and models as
directories of the run) instead of the named volumes.

Prerequisites: cpu-server takes its image from SPECIVO_SPEECH_IMAGE:IMAGE_TAG, which must exist:
    docker build --target cpu -t specivo/specivo-speech:smoke-cpu .

The recording is scripts/smoke/quick-brown-fox.wav: synthetic, made with the macOS `say` command
(voice Samantha) from "The quick brown fox jumps over the lazy dog.", converted with
`afconvert -f WAVE -d LEI16@16000 -c 1`. It contains no real speaker.

Standard library only. Exit status: 0 when every step and the cleanup passed, 1 when a step or
the cleanup failed, 2 when the prerequisites are missing, 130 when interrupted (Ctrl-C or SIGTERM).
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FIXTURE = REPO / "scripts" / "smoke" / "quick-brown-fox.wav"
EXPECTED_WORDS = ("quick", "brown", "fox")
MODELS = ("whisper-base", "silero-vad-v6")
HEALTHY_TIMEOUT = "900"  # seconds: docker compose --wait-timeout takes a plain number
JOB_TIMEOUT_SECS = 900
# The API inside its own container (every container listens on 8000); the call is made with
# `compose exec`, and no port of the stack is published on the host.
API_URL = "http://127.0.0.1:8000"
# The image of the throwaway containers that give the run's directories to uid 10005 and empty
# them again. Pinned by tag and digest, so a run does not follow a moving alpine tag.
ALPINE = "alpine:3.25.0@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc"
ROLES = ("API", "REALTIME", "WORKER", "MEDIA", "HOUSEKEEPER")
COMPOSE_FILES = ("compose.yml", "compose.postgres.yml")
LOCAL_BUILT = ("migrate", "api", "realtime", "daemon", "models", "housekeeper", "media")
LOG_LINES = 40
# What the Docker CLI needs from the caller's environment. Everything else is dropped, so a
# variable exported in the shell (DATABASE_URL, COMPOSE_FILE, SPEECH_*, ...) never reaches
# compose or a container; the run's own values come from its .env file.
PASS_ENV_EXACT = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "TERM",
        "TMPDIR",
        "SHELL",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NO_PROXY",
        "no_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
    }
)
PASS_ENV_PREFIX = ("DOCKER_", "LC_")


@dataclass(frozen=True)
class Profile:
    name: str
    api: str  # the service the API calls go to
    owner: str  # the schema owner's service: keys create --create-tenant needs its rights
    processes: dict[str, str]  # doctor's --process -> compose service
    builds: bool  # the local profile builds its images from this checkout
    # Networks the profile declares as external and that the run must create under its own name.
    external_networks: tuple[str, ...]
    # Compose profiles `up` starts. The one-off models service has profile tools: it is run only.
    profiles: tuple[str, ...]
    # Services whose host ports the run drops (`ports: !override []`): every call goes through exec.
    unpublished: tuple[str, ...]


PROFILE_TABLE = {
    "local": Profile(
        name="local",
        api="api",
        owner="migrate",
        processes={
            "api": "api",
            "realtime": "realtime",
            "daemon": "daemon",
            "media": "media",
            "housekeeper": "housekeeper",
        },
        builds=True,
        # compose.postgres.yml turns db_net, daemon_db and media_db into project networks,
        # so the profile has no external network left once the bundled database is used.
        external_networks=(),
        profiles=("realtime", "daemon"),
        unpublished=("api", "realtime", "postgres"),
    ),
    "cpu-server": Profile(
        name="cpu-server",
        api="speech-api",
        owner="speech-migrate",
        processes={
            "api": "speech-api",
            "realtime": "speech-realtime",
            "daemon": "speech-daemon",
            "media": "speech-media",
            "housekeeper": "speech-housekeeper",
        },
        builds=False,
        # speech_net is the one external network that stays external with the bundled database.
        external_networks=("speech_net",),
        profiles=(),
        unpublished=(),
    ),
}


class SmokeError(RuntimeError):
    pass


def clean_environment() -> dict[str, str]:
    """The caller's environment without the variables that configure a stack."""
    return {key: value for key, value in os.environ.items() if key in PASS_ENV_EXACT or key.startswith(PASS_ENV_PREFIX)}


def redact(text: str, secrets_seen: list[str]) -> str:
    for value in secrets_seen:
        if value:
            text = text.replace(value, "***")
    return text


@dataclass
class Stack:
    """One run: its scratch directory, its compose project, its networks and the key it created."""

    profile: Profile
    dir: Path
    image_tag: str
    use_data_dir: bool
    project: str = field(default_factory=lambda: f"speech-smoke-{uuid.uuid4().hex[:8]}")
    key: str = ""
    secrets_seen: list[str] = field(default_factory=list)
    networks_created: list[str] = field(default_factory=list)
    files_written: bool = False

    def __post_init__(self) -> None:
        self.data_dir = self.dir / "data"
        self.models_dir = self.dir / "models"

    def network_name(self, key: str) -> str:
        return f"{self.project}_{key}"

    def _base(self, every_profile: bool = False) -> list[str]:
        """The compose command of the run. Services of an inactive profile are ignored by down,
        so teardown asks for every profile (the one-off models service has profile tools)."""
        command = ["docker", "compose", "-p", self.project, "--project-directory", str(self.dir)]
        for name in (*COMPOSE_FILES, "smoke.yml"):
            command += ["-f", name]
        profiles = (*self.profile.profiles, *(("tools",) if every_profile else ()))
        for profile in profiles:
            command += ["--profile", profile]
        return command

    def compose(
        self,
        *args: str,
        stdin: bytes | None = None,
        env: dict[str, str] | None = None,
        check: bool = True,
        every_profile: bool = False,
    ) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [*self._base(every_profile), *args],
            cwd=self.dir,
            input=stdin,
            env={**clean_environment(), **(env or {})},
            capture_output=True,
            check=False,
        )
        if check and result.returncode != 0:
            tail = redact(result.stderr.decode(errors="replace")[-1500:], self.secrets_seen)
            raise SmokeError(f"docker compose {' '.join(args[:2])} failed ({result.returncode}): {tail}")
        return result

    def write_files(self) -> None:
        profile_dir = REPO / "deploy" / self.profile.name
        for name in COMPOSE_FILES:
            shutil.copy(profile_dir / name, self.dir / name)
        db_password = secrets.token_urlsafe(24)
        values = {
            "IMAGE_TAG": self.image_tag,
            "SPECIVO_SPEECH_IMAGE": "specivo/specivo-speech",
            "DATABASE_PASSWORD": db_password,
            "SPEECH_SECRET_KEY": secrets.token_urlsafe(48),
            "MODELS_HOST_DIR": str(self.models_dir),
            "REALTIME_MODELS": MODELS[0],
            # At the catalogue's batch of 16, whisper-base's decode (5000 MB on the CPU) does not fit
            # the 3.9 GB Docker VM's budget, so the worker would not register it. The cpu-server
            # example sets the same batch.
            "WHISPER_BATCH_SIZE": "4",
            # Every fixed network name of the examples, moved under the run's project name.
            "SPEECH_DB_NETWORK": self.network_name("db"),
            "SPEECH_DAEMON_DB_NETWORK": self.network_name("daemon_db"),
            "SPEECH_MEDIA_DB_NETWORK": self.network_name("media_db"),
            "MEDIA_DB_NETWORK": self.network_name("media_db"),
            "SPEECH_METRICS_NETWORKS": self.network_name("metrics"),
        }
        self.secrets_seen += [db_password, values["SPEECH_SECRET_KEY"]]
        for role in ROLES:
            password = secrets.token_urlsafe(24)
            self.secrets_seen.append(password)
            values[f"SPEECH_DB_PASSWORD_{role}"] = password
        if self.use_data_dir:
            values["SPEECH_DATA_DIR"] = str(self.data_dir)
        overrides = []
        # Per service: the build context (local: the copied files would build from the scratch
        # directory, so the context is this checkout) and the dropped host ports.
        parts: dict[str, list[str]] = {}
        if self.profile.builds:
            for svc in LOCAL_BUILT:
                parts.setdefault(svc, []).append(f"    build:\n      context: {REPO}\n")
        for svc in self.profile.unpublished:
            parts.setdefault(svc, []).append("    ports: !override []\n")
        if parts:
            overrides.append("services:\n" + "".join(f"  {svc}:\n{''.join(lines)}" for svc, lines in parts.items()))
        networks = [
            f"  {net}:\n    external: true\n    name: {self.network_name(net)}\n"
            for net in self.profile.external_networks
        ]
        if networks:
            overrides.append("networks:\n" + "".join(networks))
        (self.dir / "smoke.yml").write_text("".join(overrides) if overrides else "{}\n")
        (self.dir / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
        self.files_written = True

    def prepare_directories(self) -> None:
        self.models_dir.mkdir(parents=True)
        owned = [self.models_dir]
        if self.use_data_dir:
            (self.data_dir / "blobs").mkdir(parents=True)
            owned.append(self.data_dir)
        # The processes run as uid 10005: a throwaway container gives them their directories,
        # so the host needs no sudo.
        for path in owned:
            subprocess.run(
                ["docker", "run", "--rm", "-v", f"{path}:/d", ALPINE, "chown", "-R", "10005:10005", "/d"],
                check=True,
                capture_output=True,
                env=clean_environment(),
            )

    def create_networks(self) -> None:
        for net in self.profile.external_networks:
            name = self.network_name(net)
            # Recorded before the create: a create that fails part way still gets removed.
            self.networks_created.append(name)
            subprocess.run(
                ["docker", "network", "create", name], check=True, capture_output=True, env=clean_environment()
            )

    def build(self) -> None:
        if self.profile.builds:
            self.compose("build")

    def install_models(self) -> None:
        self.compose("run", "--rm", "--no-deps", "models", "install", *MODELS, "--device", "cpu")

    def start(self) -> None:
        self.compose("up", "-d", "--wait", "--wait-timeout", HEALTHY_TIMEOUT)

    def service_rows(self) -> list[dict]:
        result = self.compose("ps", "-a", "--format", "json", check=False)
        text = result.stdout.decode().strip()
        if not text:
            return []
        # Compose prints a JSON array in some versions and one object per line in others.
        if text.startswith("["):
            return json.loads(text)
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def running_services(self) -> list[str]:
        return sorted({row["Service"] for row in self.service_rows() if row.get("State") == "running"})

    def create_key(self) -> None:
        result = self.compose(
            "run",
            "--rm",
            "--no-deps",
            "--entrypoint",
            "specivo-speech",
            self.profile.owner,
            "keys",
            "create",
            "--tenant",
            "smoke",
            "--create-tenant",
            "--name",
            "smoke",
            "--scopes",
            "batch,read",
        )
        lines = result.stdout.decode().strip().splitlines()
        if not lines:
            raise SmokeError("keys create printed no key")
        self.key = lines[-1]
        self.secrets_seen.append(self.key)

    def call(self, method: str, path: str, *, stdin: bytes | None = None, form: tuple[str, ...] = ()) -> str:
        """One API call made inside the API container (its port is not published).

        The key reaches the container through `compose exec -e SMOKE_KEY`, which takes the value
        from this process's environment: it is never on a command line.
        """
        script = f'curl -sS --fail-with-body -X {method} -H "Authorization: Bearer $SMOKE_KEY"'
        for item in form:
            script += f" -F {shlex.quote(item)}"
        script += f" {shlex.quote(API_URL + path)}"
        result = self.compose(
            "exec",
            "-T",
            "-e",
            "SMOKE_KEY",
            self.profile.api,
            "sh",
            "-c",
            script,
            stdin=stdin,
            env={"SMOKE_KEY": self.key},
            check=False,
        )
        if result.returncode != 0:
            # --fail-with-body: the error document (an ErrorBody, no secrets) is on stdout.
            body = redact(result.stdout.decode(errors="replace")[-600:], self.secrets_seen)
            raise SmokeError(f"API call {method} {path} failed ({result.returncode}): {body}")
        return result.stdout.decode()

    def transcribe(self) -> str:
        created = json.loads(
            self.call(
                "POST",
                "/v1/transcriptions",
                stdin=FIXTURE.read_bytes(),
                form=("file=@-;filename=quick-brown-fox.wav", 'options={"language": "en"};type=application/json'),
            )
        )
        job_id = created["id"]
        deadline = time.monotonic() + JOB_TIMEOUT_SECS
        while True:
            job = json.loads(self.call("GET", f"/v1/jobs/{job_id}"))
            if job["status"] == "succeeded":
                return job_id
            if job["status"] in ("failed", "cancelled"):
                raise SmokeError(f"job {job['status']}: {job.get('error')}")
            if time.monotonic() > deadline:
                raise SmokeError(f"job still {job['status']} after {JOB_TIMEOUT_SECS} s")
            time.sleep(5)

    def check_transcript(self, job_id: str) -> None:
        document = json.loads(self.call("GET", f"/v1/jobs/{job_id}/transcript"))
        text = " ".join(segment["text"] for segment in document["segments"]).lower()
        missing = [word for word in EXPECTED_WORDS if word not in text]
        if missing:
            raise SmokeError(f"transcript lacks {missing}: {text[:300]!r}")

    def doctor(self) -> None:
        for process, service in self.profile.processes.items():
            result = self.compose("exec", "-T", service, "specivo-speech", "doctor", "--process", process, check=False)
            if result.returncode != 0:
                raise SmokeError(
                    f"doctor --process {process} exited {result.returncode}: "
                    f"{result.stdout.decode(errors='replace')[-800:]}"
                )

    def container_ids(self) -> set[str]:
        """The ids of the run's containers, stopped ones included."""
        result = self.compose("ps", "-a", "-q", check=False)
        return set(result.stdout.decode().split())

    def restart(self) -> None:
        """Stop and remove the containers, keep the volumes, start again: the transcript read
        afterwards comes from the same volumes, through new containers."""
        before = self.container_ids()
        self.compose("down", "-t", "60", every_profile=True)
        self.start()
        if before & self.container_ids():
            raise SmokeError("a container survived the restart: the restart did not recreate it")

    def report_failed_services(self) -> None:
        """Print the state and the last log lines of every service of the run (after a failed step)."""
        if not self.files_written:
            return
        try:
            rows = self.service_rows()
        except (subprocess.CalledProcessError, OSError, ValueError) as exc:
            print(f"could not list the services: {type(exc).__name__}", file=sys.stderr)
            return
        for row in rows:
            service = row.get("Service", "?")
            logs = self.compose("logs", "--no-color", "--tail", str(LOG_LINES), service, check=False)
            text = redact((logs.stdout + logs.stderr).decode(errors="replace"), self.secrets_seen)
            print(
                f"--- {service}: state {row.get('State')}, health {row.get('Health') or '-'}; last {LOG_LINES} lines",
                file=sys.stderr,
            )
            print(text.rstrip(), file=sys.stderr)

    def tear_down(self) -> list[str]:
        """Stop the stack with its volumes and images, remove the run's networks, then list what
        still carries the run's project. Returns the problems (an empty list: all gone)."""
        problems: list[str] = []
        if self.files_written:
            result = self.compose(
                "down", "-v", "--remove-orphans", "--rmi", "local", "-t", "60", check=False, every_profile=True
            )
            if result.returncode != 0:
                tail = redact(result.stderr.decode(errors="replace")[-600:], self.secrets_seen)
                problems.append(f"docker compose down failed ({result.returncode}): {tail}")
        for name in self.networks_created:
            problems += remove_network(name)
        problems += self.leftovers()
        return problems

    def leftovers(self) -> list[str]:
        """Containers, volumes, networks and images of the run's project that still exist. A
        listing that fails is a problem too: nothing is taken as gone on its failure."""
        problems: list[str] = []
        label = f"label=com.docker.compose.project={self.project}"
        listings = {
            "containers": ["docker", "ps", "-aq", "--filter", label],
            "volumes": ["docker", "volume", "ls", "-q", "--filter", label],
            "networks": ["docker", "network", "ls", "--format", "{{.Name}}"],
            "images": ["docker", "image", "ls", "--format", "{{.Repository}}"],
        }
        for kind, command in listings.items():
            result = subprocess.run(command, capture_output=True, check=False, env=clean_environment())
            if result.returncode != 0:
                problems.append(f"listing the {kind} failed ({result.returncode})")
                continue
            names = result.stdout.decode(errors="replace").split()
            if kind == "networks":
                names = [name for name in names if name.startswith(f"{self.project}_")]
            elif kind == "images":
                names = [name for name in names if name.startswith(f"{self.project}-")]
            if names:
                problems.append(f"{kind} of project {self.project} still exist: {names[:5]}")
        return problems


def remove_network(name: str) -> list[str]:
    """Remove one network of the run. A network that is already gone is not a problem."""
    result = subprocess.run(
        ["docker", "network", "rm", name], capture_output=True, check=False, env=clean_environment()
    )
    if result.returncode == 0:
        return []
    text = result.stderr.decode(errors="replace").lower()
    if "not found" in text or "no such network" in text:
        return []
    return [f"network {name} not removed: {result.stderr.decode(errors='replace').strip()[-300:]}"]


def remove_directory(path: Path) -> list[str]:
    """Empty the scratch directory through a container (its files belong to uid 10005), then remove it."""
    if not path.exists():
        return []
    if shutil.which("docker") is None:
        # Nothing ran in a container without Docker, so nothing in the directory is owned by uid 10005.
        shutil.rmtree(path, ignore_errors=True)
        return [] if not path.exists() else [f"{path} still exists"]
    problems: list[str] = []
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{path}:/w",
            ALPINE,
            "sh",
            "-c",
            "rm -rf /w/* /w/.[!.]* /w/..?* 2>/dev/null; ls -A /w",
        ],
        capture_output=True,
        check=False,
        env=clean_environment(),
    )
    if result.returncode != 0:
        problems.append(f"emptying {path} through a container failed ({result.returncode})")
    elif result.stdout.strip():
        problems.append(f"{path} still holds {result.stdout.decode().split()[:5]}")
    else:
        try:
            path.rmdir()
        except OSError as exc:
            problems.append(f"{path} not removed: {exc}")
    if path.exists():
        problems.append(f"{path} still exists")
    return problems


STEPS = ("build", "models", "start", "key", "transcript", "doctor", "restart", "transcript_again")


def _forced(step: str, fail_at: str | None) -> None:
    """--fail-at STEP: raise at that step, to check that the cleanup runs (a test of the script)."""
    if step == fail_at:
        raise SmokeError(f"forced failure at {step} (--fail-at)")


def _describe(exc: BaseException) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        stderr = (exc.stderr or b"").decode(errors="replace")[-600:] if isinstance(exc.stderr, bytes) else ""
        return f"{exc.cmd[0]} {' '.join(str(c) for c in exc.cmd[1:3])} exited {exc.returncode}: {stderr}"
    if isinstance(exc, KeyError):
        return f"missing key {exc}"
    return str(exc) or type(exc).__name__


def steps(stack: Stack, profile: Profile, fail_at: str | None) -> None:
    """The run's steps, in order; a step that fails raises, and the caller cleans up."""
    stack.prepare_directories()
    stack.write_files()
    stack.create_networks()
    _forced("build", fail_at)
    stack.build()
    _forced("models", fail_at)
    stack.install_models()
    _forced("start", fail_at)
    stack.start()
    print(f"healthy: {', '.join(stack.running_services())}", flush=True)
    _forced("key", fail_at)
    stack.create_key()
    _forced("transcript", fail_at)
    job_id = stack.transcribe()
    stack.check_transcript(job_id)
    print(f"transcript ok: {' '.join(EXPECTED_WORDS)}", flush=True)
    _forced("doctor", fail_at)
    stack.doctor()
    print(f"doctor ok: {', '.join(profile.processes)}", flush=True)
    _forced("restart", fail_at)
    stack.restart()
    _forced("transcript_again", fail_at)
    stack.check_transcript(job_id)
    print("restart ok, transcript still readable", flush=True)


def image_missing(profile: Profile, image_tag: str) -> bool:
    """cpu-server runs an image that must exist already (the local profile builds its own)."""
    if profile.builds:
        return False
    found = subprocess.run(
        ["docker", "image", "inspect", f"specivo/specivo-speech:{image_tag}"],
        capture_output=True,
        env=clean_environment(),
    )
    return found.returncode != 0


def run(profile: Profile, *, data_dir: bool, image_tag: str, keep: bool, fail_at: str | None = None) -> int:
    workdir = Path(tempfile.mkdtemp(prefix=f"speech-smoke-{profile.name}-"))
    stack = Stack(profile, workdir, image_tag, data_dir)
    print(f"project {stack.project} ({profile.name}), directory {workdir}", flush=True)
    status = 1
    try:
        if image_missing(profile, image_tag):
            print(f"image specivo/specivo-speech:{image_tag} is missing; build it first", file=sys.stderr)
            return 2
        steps(stack, profile, fail_at)
        status = 0
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        status = 130
    except (SmokeError, subprocess.CalledProcessError, KeyError, ValueError, OSError) as exc:
        print(f"FAILED: {redact(_describe(exc), stack.secrets_seen)}", file=sys.stderr)
        stack.report_failed_services()
    finally:
        status = _clean_up(stack, workdir, keep, status)
    return status


def _interrupt(signum: int, frame: object) -> None:
    """SIGTERM takes the path of Ctrl-C: the run stops and its cleanup runs."""
    raise KeyboardInterrupt


@contextmanager
def _shielded() -> Iterator[None]:
    """Ignore SIGINT and SIGTERM while the cleanup runs: a second signal does not abort it."""
    previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _clean_up(stack: Stack, workdir: Path, keep: bool, status: int) -> int:
    """Remove everything the run made (or keep it); a failed removal makes the run fail."""
    if keep:
        print(f"kept: project {stack.project}, networks {stack.networks_created}, directory {workdir}")
        return status
    with _shielded():
        problems: list[str] = []
        try:
            problems += stack.tear_down()
        except (OSError, subprocess.SubprocessError) as exc:
            problems.append(f"teardown: {type(exc).__name__}: {exc}")
        problems += remove_directory(workdir)
    if problems:
        for problem in problems:
            print(f"CLEANUP FAILED: {redact(problem, stack.secrets_seen)}", file=sys.stderr)
        return 1
    print(f"removed: project {stack.project}, networks, directory {workdir}", flush=True)
    return status


def main() -> int:
    signal.signal(signal.SIGTERM, _interrupt)
    parser = argparse.ArgumentParser(description="Smoke test of a compose profile.")
    parser.add_argument("profile", choices=sorted(PROFILE_TABLE))
    parser.add_argument("--data-dir", action="store_true", help="set SPEECH_DATA_DIR (a directory of the run)")
    parser.add_argument("--image-tag", default="smoke-cpu", help="cpu-server: the image tag to run")
    parser.add_argument("--keep", action="store_true", help="leave the stack and its directory for inspection")
    parser.add_argument(
        "--fail-at",
        choices=STEPS,
        default=None,
        help="test of the cleanup: fail at this step, after the stack is up if it is later",
    )
    args = parser.parse_args()
    if not FIXTURE.exists():
        print(f"missing test recording: {FIXTURE}", file=sys.stderr)
        return 2
    if shutil.which("docker") is None:
        print("docker is not on PATH: install Docker with Compose v2 and start its daemon", file=sys.stderr)
        return 2
    try:
        return run(
            PROFILE_TABLE[args.profile],
            data_dir=args.data_dir,
            image_tag=args.image_tag,
            keep=args.keep,
            fail_at=args.fail_at,
        )
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
