"""Private, pinned installations and disposable macOS process homes."""

from __future__ import annotations

import hashlib
import json
import os
import select
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from pydantic import Field

from .contracts import (
    HOSTS,
    REVISION,
    TRANSPORTS,
    VERSIONS,
    Contract,
    Digest,
    Identifier,
    Refusal,
    decode,
    digest,
    require,
)

AUTH = {"codex": "auth.json", "antigravity": "antigravity-oauth-token"}


def private(path: Path, directory=False) -> os.stat_result:
    info = path.lstat()
    require(
        path == path.resolve()
        and info.st_uid == os.getuid()
        and info.st_mode & 0o077 == 0
        and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)),
        "private_storage_required",
    )
    return info


def private_json(path: Path) -> dict:
    require(private(path).st_size <= 512_000, "oversize_configuration")
    return decode(path.read_bytes())


class Settings(Contract):
    enabled: bool = False
    executable: str
    sha256: Digest
    auth_file: str
    calls: int = Field(ge=1, le=100_000)
    audio_ms: int = Field(ge=1, le=10**10)
    tokens: int = Field(ge=1, le=10**10)
    tokens_per_turn: int = Field(ge=1, le=10**7)
    deadline_seconds: int = Field(ge=1, le=900)
    approved_probes: list[Identifier] = Field(default_factory=list, max_length=64)

    @classmethod
    def read(cls, root: Path, harness: str) -> Settings:
        require(harness in AUTH, "unknown_harness")
        try:
            private(root, directory=True)
            settings = cls.model_validate(private_json(root / (harness + ".json")))
        except FileNotFoundError:
            raise Refusal("disabled") from None
        require(settings.enabled, "disabled")
        return settings

    def revision(self, harness):
        auth = Path(self.auth_file)
        require(auth.name == AUTH[harness], "wrong_login")
        info = private(auth)
        return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns

    def deployment(self, harness, revision, *identity):
        data = [
            REVISION,
            TRANSPORTS[harness],
            VERSIONS[harness],
            HOSTS[harness],
            self.sha256,
            revision,
            *identity,
        ]
        return digest(json.dumps(data, sort_keys=True).encode())

    def binary(self):
        path = Path(self.executable)
        require(
            sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file(),
            "sandbox_unavailable",
        )
        require(
            path.is_absolute()
            and path.resolve() == path
            and path.is_file()
            and os.access(path, os.X_OK),
            "invalid_binary",
        )
        with path.open("rb") as stream:
            require(
                hashlib.file_digest(stream, "sha256").hexdigest() == self.sha256, "binary_changed"
            )
        return path


class Tunnel(socketserver.StreamRequestHandler):
    """Accept only exact CONNECT destinations. TLS terminates outside this relay."""

    timeout = 3
    rbufsize = 0

    def handle(self):
        remote_host = self.server.routes.get(self.rfile.readline(256))
        if remote_host is None:
            return
        # Limit headers without inspecting or logging their values.
        for _ in range(32):
            header = self.rfile.readline(1024)
            if not header.endswith(b"\r\n"):
                return
            if header == b"\r\n":
                break
        else:
            return
        if self.server.stop.is_set():
            return
        with socket.create_connection((remote_host, 443), timeout=4) as upstream:
            self.wfile.write(b"HTTP/1.1 200 OK\r\n\r\n")
            peers = {self.connection: upstream, upstream: self.connection}
            while not self.server.stop.is_set():
                for source in select.select(list(peers), [], [], 0.1)[0]:
                    chunk = source.recv(32768)
                    if not chunk:
                        return
                    peers[source].sendall(chunk)


class Proxy(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # Never log a provider connection.


@contextmanager
def relay(harness):
    with Proxy(("127.0.0.1", 0), Tunnel) as proxy:
        proxy.routes = {
            f"CONNECT {host}:443 HTTP/1.1\r\n".encode(): host for host in HOSTS[harness]
        }
        proxy.stop = threading.Event()
        thread = threading.Thread(target=proxy.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield proxy.server_address[1]
        finally:
            proxy.stop.set()
            proxy.shutdown()
            thread.join()


# Use sandbox parameters for every path. No fork, workspace access, inherited
# command search path, direct provider socket or writable real login.
_BASE = r"""
(version 1)
(deny default)
(allow sysctl-read)
(allow process-exec (literal (param "CLI")))
(allow file-read* file-write* (subpath (param "HOME")) (literal "/dev/null"))
(allow file-read* (literal (param "CLI")) (literal (param "LOGIN"))
    (literal "/") (literal "/dev/urandom") (subpath "/System/Library") (subpath "/usr/lib"))
(allow file-read-metadata (literal "/private") (literal "/private/tmp")
    (literal "/private/etc") (literal "/etc"))
(allow mach-lookup (global-name "com.apple.trustd.agent") (global-name "com.apple.SecurityServer"))
(allow network-outbound (remote tcp (param "PROXY")))
"""
_EXTRA = {
    "codex": r"""
(allow file-read-metadata (subpath "/private/etc/codex"))
(allow user-preference-read (preference-domain "com.openai.codex"))
(allow mach-lookup (global-name "com.apple.cfprefsd.agent") (global-name "com.apple.cfprefsd.daemon")
    (global-name "com.apple.system.notification_center"))
(allow ipc-posix-shm-read-data (ipc-posix-name-regex #"^apple\.cfprefs\."))
""",
    "antigravity": """
(allow network-bind network-inbound (local tcp "localhost:*"))
(allow file-read* (literal "/private/etc/hosts"))
""",
}


def prepare(home, harness, auth, effort, port):
    env = {
        key: str(home)
        for key in ("HOME", "TMPDIR", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME")
    }
    env.update(PATH="", LANG="C", GIT_CONFIG_NOSYSTEM="1", HTTPS_PROXY=f"http://127.0.0.1:{port}")
    if harness == "codex":
        env["CODEX_HOME"] = str(home)
        (home / auth.name).symlink_to(auth)
        config = {
            "model_provider": "openai",
            "forced_login_method": "chatgpt",
            "cli_auth_credentials_store": "file",
            "check_for_update_on_startup": False,
            "approval_policy": "never",
            "sandbox_mode": "read-only",
            "project_doc_max_bytes": 0,
            "web_search": "disabled",
            "analytics.enabled": False,
            "agents.enabled": False,
        }
        if effort:
            config["model_reasoning_effort"] = effort
        features = (
            "apps",
            "plugins",
            "hooks",
            "multi_agent_v2",
            "memories",
            "browser_use",
            "computer_use",
            "image_generation",
            "remote_plugin",
            "unified_exec",
            "code_mode_host",
            "shell_snapshot",
            "shell_tool",
        )
        config.update({f"features.{name}": False for name in features})
        (home / "config.toml").write_text(
            "".join(f"{k} = {json.dumps(v)}\n" for k, v in config.items())
        )
        return home, env, ["app-server", "--stdio"]
    cwd = home / "empty"
    cwd.mkdir(mode=0o700)
    config_dir = home / ".gemini" / "antigravity-cli"
    config_dir.mkdir(mode=0o700, parents=True)
    (config_dir / auth.name).symlink_to(auth)
    env["GODEBUG"] = "netdns=go"
    tools = ("command", "mcp", "read_file", "write_file", "read_url", "execute_url")
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "toolPermission": "strict",
                "historySize": 0,
                "permissions": {"deny": [f"{tool}(*)" for tool in tools]},
            }
        )
    )
    return (
        cwd,
        env,
        [
            "acp",
            "--stdio",
            "--disable-telemetry",
            "--include-default-customizations=false",
            "--sandbox",
            "--log-file",
            str(home / "session.log"),
        ],
    )


@contextmanager
def isolated(harness, settings, effort, check):
    cli = settings.binary()
    revision = settings.revision(harness)
    check()
    with (
        tempfile.TemporaryDirectory(dir="/private/tmp", prefix="oida-listen-") as temp,
        relay(harness) as port,
    ):
        home = Path(temp)
        cwd, env, args = prepare(home, harness, Path(settings.auth_file), effort, port)
        profile = _BASE + _EXTRA[harness]
        bindings = {
            "CLI": cli,
            "LOGIN": settings.auth_file,
            "HOME": home,
            "PROXY": f"localhost:{port}",
        }
        for number, parent in enumerate(cli.parents):
            name = f"DIR{number}"
            bindings[name] = parent
            profile += f'(allow file-read-metadata (literal (param "{name}")))\n'
        flags = [item for k, v in bindings.items() for item in ("-D", f"{k}={v}")]
        check()
        with subprocess.Popen(
            ["/usr/bin/sandbox-exec", *flags, "-p", profile, str(cli), *args],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        ) as process:
            try:
                yield process, cwd, revision
            finally:
                # No subprocess creation is permitted under this profile.
                process.kill()
                process.wait(timeout=2)
