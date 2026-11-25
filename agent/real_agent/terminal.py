"""Runtime-owned interactive terminals. Clients only send input and cursors."""
from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import os
import pty
import selectors
import struct
import subprocess
import termios
import threading
import tty
from pathlib import Path

from .local_runtime import _write_json
from .storage import MIN_FREE_BYTES, available_storage


class Terminal:
    def __init__(self, directory, command, env, interactive, *, min_free_bytes=MIN_FREE_BYTES):
        self.directory = Path(directory)
        self.lock = threading.Lock()
        self.exit_code = None
        self.failed = False
        self.truncated = False
        self.min_free_bytes = min_free_bytes
        self.master = None
        self.process = None
        self.thread = None
        slave = None
        self.directory.mkdir(mode=0o700)
        _write_json(self.directory / "state.json", {"status": "starting", "tty": interactive})
        try:
            if interactive:
                self.master, slave = pty.openpty()
                tty.setraw(slave)
                os.set_blocking(self.master, False)
                self.resize(24, 80)
                self.process = subprocess.Popen(command, env=env, stdin=slave, stdout=slave,
                                                stderr=subprocess.PIPE, start_new_session=True)
            else:
                self.process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                start_new_session=True)
        except Exception:
            if self.master is not None:
                os.close(self.master)
                self.master = None
            raise
        finally:
            if slave is not None:
                os.close(slave)
        self.thread = threading.Thread(target=self.record, daemon=True)
        self.thread.start()

    def resize(self, rows, cols):
        if self.master is None or any(type(n) is not int or not 1 <= n <= 500 for n in (rows, cols)):
            raise ValueError("terminal resize refused")
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        if self.process is not None and self.process.poll() is None:
            import signal
            self.process.send_signal(signal.SIGWINCH)

    def write(self, data):
        raw = base64.b64decode(data, validate=True)
        if len(raw) > 4096:
            raise ValueError("terminal input too large")
        with self.lock:
            if self.master is None or self.process.poll() is not None:
                raise ValueError("terminal is closed")
            return os.write(self.master, raw)

    def record(self):
        try:
            with (self.directory / "stdout").open("xb") as stdout, (self.directory / "stderr").open("xb") as stderr:
                hashes = {stdout: hashlib.sha256(), stderr: hashlib.sha256()}
                with selectors.DefaultSelector() as selector:
                    sources = ((self.master if self.master is not None else self.process.stdout, stdout),
                               (self.process.stderr, stderr))
                    for source, target in sources:
                        os.set_blocking(source.fileno() if hasattr(source, "fileno") else source, False)
                        selector.register(source, selectors.EVENT_READ, target)
                    while selector.get_map():
                        for key, _ in selector.select(0.2):
                            try:
                                data = os.read(key.fd, 65536)
                            except OSError as exc:
                                if exc.errno == errno.EAGAIN:
                                    continue
                                if exc.errno != errno.EIO or key.fd != self.master:
                                    raise
                                data = b""
                            if not data:
                                selector.unregister(key.fileobj)
                                continue
                            with self.lock:
                                remaining = available_storage(key.data.fileno(), self.min_free_bytes)
                                key.data.write(data[:remaining])
                                hashes[key.data].update(data[:remaining])
                                key.data.flush()
                                if len(data) > remaining:
                                    self.truncated = True
                for output in (stdout, stderr):
                    os.fsync(output.fileno())
            self.exit_code = self.process.wait(timeout=5)
            _write_json(self.directory / "state.json", {"status": "exited", "exit_code": self.exit_code,
                                                       "truncated": self.truncated,
                                                       "log_sha256": {"stdout": hashes[stdout].hexdigest(),
                                                                      "stderr": hashes[stderr].hexdigest()}})
        except Exception:
            self.failed = True
        finally:
            with self.lock:
                if self.master is not None:
                    os.close(self.master)
                    self.master = None
                for stream in (self.process.stdout, self.process.stderr):
                    if stream is not None:
                        stream.close()

    def finish(self):
        """Call only after stopping the container and confirming its exit."""
        if self.thread is not None:
            self.thread.join(5)
        if self.thread is None or self.thread.is_alive() or self.failed:
            raise ValueError("terminal cleanup or evidence unconfirmed")

    def read(self, stream, offset):
        return read_terminal(self.directory, stream, offset, active=self.thread.is_alive(),
                             failed=self.failed, exit_code=self.exit_code, truncated=self.truncated)


def read_terminal(directory, stream, offset, *, active=False, failed=False, exit_code=None, truncated=False):
    if stream not in ("stdout", "stderr") or type(offset) is not int or offset < 0:
        raise ValueError("bad terminal cursor")
    path = directory / stream
    if path.exists():
        with path.open("rb") as source:
            source.seek(offset)
            data = source.read(65536)
    else:
        data = b""
    return {"data": base64.b64encode(data).decode(), "offset": offset + len(data), "active": active,
            "failed": failed, "exit_code": exit_code, "truncated": truncated}
