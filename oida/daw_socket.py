"""Opt-in local socket. The path and owner are selected at daemon launch."""

import json
import os
import socket
import socketserver
import stat
import struct
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from oida.daw import MAX_FRAME, DawOwner


def _same_user(peer):
    if hasattr(socket, "SO_PEERCRED"):
        return (
            struct.unpack(
                "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )[1]
            == os.geteuid()
        )
    if hasattr(peer, "getpeereid"):
        return peer.getpeereid()[0] == os.geteuid()
    # Darwin's LOCAL_PEERCRED returns xucred (version, uid, groups).
    if hasattr(os, "uname") and os.uname().sysname == "Darwin":
        return struct.unpack_from("II", peer.getsockopt(0, 1, 128))[1] == os.geteuid()
    return False


class _Request(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            if not _same_user(self.connection):
                return
            self.connection.settimeout(12)
            wire = self.rfile.readline(MAX_FRAME + 1)
            if not wire.endswith(b"\n") or len(wire) > MAX_FRAME:
                return
            body = json.loads(wire)
            del wire
            result = self.server.owner.handle(body)
            self.wfile.write(
                json.dumps(result, allow_nan=False, ensure_ascii=False).encode() + b"\n"
            )
        except (OSError, ValueError, RecursionError):
            return


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    request_queue_size = 16
    next_cleanup = 0.0

    def service_actions(self):
        now = time.monotonic()
        if now >= self.next_cleanup:
            self.owner.expire()
            self.next_cleanup = now + 1

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, address)

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


def _identity(path: Path):
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISSOCK(entry.st_mode) and entry.st_uid == os.geteuid():
        return (
            f"oida-daw-v1 {entry.st_dev} {entry.st_ino} {entry.st_ctime_ns}\n".encode()
        )
    raise ValueError("DAW path is not an owned socket")


@contextmanager
def _endpoint(path):
    """Only recover a crashed owner's exact socket while holding its adjacent lock."""
    import fcntl

    marker = path.with_name(path.name + ".owner")
    fd = os.open(marker, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b", buffering=0) as lock:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or st.st_uid != os.geteuid()
            or st.st_mode & 0o077
        ):
            raise ValueError("Invalid DAW owner lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = lock.read(128)
        if previous and not previous.startswith(b"oida-daw-v1 "):
            raise ValueError("Unrecognized DAW owner lock")
        identity = _identity(path)
        if identity:
            if identity != previous:
                raise FileExistsError("Unrecognized DAW socket")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(0.2)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    if _identity(path) == identity:
                        path.unlink()
                else:
                    raise FileExistsError("DAW socket is already active")
        with _Server(str(path), _Request) as server:
            os.chmod(path, 0o600)
            identity = _identity(path)
            lock.seek(0)
            lock.write(identity)
            lock.truncate()
            try:
                yield server
            finally:
                if _identity(path) == identity:
                    path.unlink()
                lock.truncate(0)


@contextmanager
def serve(owner: DawOwner, path: Path | None = None):
    path = path or Path(
        os.environ.get("OIDA_DAW_SOCKET", Path.home() / ".oida" / "daw.sock")
    )
    if not path.is_absolute():
        raise ValueError("DAW socket must be absolute")
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    directory = path.parent.lstat()
    if (
        not stat.S_ISDIR(directory.st_mode)
        or directory.st_uid != os.geteuid()
        or directory.st_mode & 0o022
    ):
        raise ValueError("DAW socket requires an owner-controlled directory")
    with _endpoint(path) as server:
        server.slots = threading.BoundedSemaphore(12)
        server.owner = owner
        worker = threading.Thread(
            target=server.serve_forever, args=(0.10,), name="oida-daw", daemon=True
        )
        worker.start()
        try:
            yield path
        finally:
            owner.close()
            server.shutdown()
            worker.join()
