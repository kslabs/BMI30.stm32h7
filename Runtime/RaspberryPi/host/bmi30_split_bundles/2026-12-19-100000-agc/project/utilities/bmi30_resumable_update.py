"""Portal download job; activation and rollback stay with the installed updater."""
import contextlib
import errno
import fcntl
import http.client
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import time
import uuid

if __name__ == "__main__":
    sys.path.insert(0, str(Path(sys.argv[1]).resolve() / "utilities"))

from bmi30_server_files import Client, FirmwareError, HTTPError, read_json, write_json

BLOCK = 64 * 1024
BUSY = {"starting", "running"}


class Cancelled(Exception):
    pass


class Operation:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory / "portal_operation.json"

    @contextlib.contextmanager
    def locked(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / "download-control.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def save(self, data, **changes):
        data.update(changes, updated_at=int(time.time()))
        write_json(self.path, data)

    def view(self, data):
        if not re.fullmatch(r"[a-f0-9]{32}", str(data.get("job", ""))) or data.get("status") not in BUSY:
            return data
        if time.time() - data.get("updated_at", 0) < 40:
            return data
        state = subprocess.run(["systemctl", "show", "bmi30-download-" + data["job"],
                                "-p", "ActiveState", "--value"], capture_output=True, text=True, timeout=5)
        if state.stdout.strip() in ("active", "activating", "reloading"):
            return data
        return dict(data, status="failed", can_cancel=False, message="Update worker stopped.",
                    error="Retry to resume the saved download.")

    def begin(self, cloud, request_id=None):
        if not re.fullmatch(r"[a-f0-9]{64}", str(cloud.get("archive_sha256", ""))):
            raise FirmwareError("Check for updates again to verify the selected archive.")
        with self.locked():
            if self.view(read_json(self.path, {})).get("status") in BUSY:
                raise FirmwareError("Another firmware operation is running.")
            job = request_id or uuid.uuid4().hex
            if not re.fullmatch(r"[a-f0-9]{32}", job):
                raise FirmwareError("Invalid update request.")
            self.save({}, job=job, action="update", status="starting", progress=1,
                      can_cancel=True, cancel_requested=False, error="", message="Update queued.",
                      target=cloud["version"], digest=cloud["archive_sha256"], downloaded=0,
                      size=int(cloud["archive_size"]))
            return job

    def cancel(self, job):
        with self.locked():
            data = read_json(self.path, {})
            if not job or data.get("job") != job or not data.get("can_cancel") or data.get("status") not in BUSY:
                raise FirmwareError("This download can no longer be cancelled.")
            self.save(data, cancel_requested=True, can_cancel=False, message="Cancelling download…")

    def change(self, job, **changes):
        with self.locked():
            data = read_json(self.path, {})
            if data.get("job") != job:
                raise Cancelled()
            if data.get("cancel_requested") and changes.get("status") != "cancelled":
                raise Cancelled()
            if changes:
                self.save(data, **changes)
            return data


def transient(error):
    if isinstance(error, HTTPError):
        return error.status in (408, 425, 429, 500, 502, 503, 504)
    if isinstance(error, ssl.SSLCertVerificationError):
        return False
    if isinstance(error, (TimeoutError, ConnectionError, socket.gaierror, ssl.SSLEOFError,
                          http.client.IncompleteRead, http.client.RemoteDisconnected)):
        return True
    return isinstance(error, OSError) and error.errno in (
        errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ETIMEDOUT)


class SmallReads:
    """Keep the original client's header, free-space and SHA checks."""
    def __init__(self, response, offset, checkpoint):
        self.response = response
        self.status = response.status
        self.getheader = response.getheader
        self.position = offset if self.status == 206 else 0
        self.remaining = int(response.getheader("Content-Length") or 0)
        self.checkpoint = checkpoint
        self.started = time.monotonic()

    def read(self, amount):
        self.checkpoint(self.position)
        if not self.remaining:
            return b""
        # Re-open very long transfers before the legacy client's per-request time limit.
        if time.monotonic() - self.started > 1500:
            raise TimeoutError("Renewing the download connection")
        chunk = self.response.read1(min(BLOCK, amount, self.remaining))
        if not chunk:
            raise http.client.IncompleteRead(b"", self.remaining)
        self.remaining -= len(chunk)
        self.position += len(chunk)
        return chunk


class DownloadClient(Client):
    def __init__(self, operation, job, **kwargs):
        super().__init__(timeout=12, **kwargs)
        self.op, self.job = operation, job
        self.selected = operation.change(job)
        self.reported_at = 0

    def report(self, position):
        now = time.monotonic()
        if now - self.reported_at >= 0.5:
            size = max(1, self.selected["size"])
            self.op.change(self.job, status="running", downloaded=position, progress=min(49, 5 + position * 44 // size),
                           message=f"Downloading firmware: {position:,} / {size:,} bytes")
            self.reported_at = now

    def retry(self, action):
        delay = 2
        while True:
            self.op.change(self.job)
            try:
                return action()
            except Exception as error:
                if not transient(error):
                    raise
                retry_after = getattr(error, "retry_after", "")
                wait = max(delay, min(300, int(retry_after))) if str(retry_after).isdigit() else delay
                self.op.change(self.job, status="running", message=f"Waiting for connection. Retrying in {wait} s.")
                for _ in range(wait):
                    time.sleep(1)
                    self.op.change(self.job)
                self.reported_at = 0
                delay = min(60, delay * 2)

    def latest(self):
        info, raw = self.retry(super().latest)
        if (info["FIRMWARE_VERSION"], info["ARCHIVE_SHA256"]) != (self.selected["target"], self.selected["digest"]):
            raise FirmwareError("Server release changed. Check for updates again.")
        return info, raw

    @contextlib.contextmanager
    def request(self, method, path, headers=None, body=None):
        with super().request(method, path, headers, body) as response:
            if method == "GET" and path.endswith(".tar.gz"):
                offset = int((headers or {}).get("Range", "bytes=0-")[6:-1])
                yield SmallReads(response, offset, self.report)
            else:
                yield response

    def download(self, info, directory):
        parent = super().download
        def attempt():
            try:
                return parent(info, directory)
            except Exception as error:
                partial = Path(directory) / (info["ARCHIVE_NAME"] + ".part")
                if transient(error) and partial.is_file():
                    self.reported_at = 0
                    self.report(partial.stat().st_size)
                raise
        return self.retry(attempt)


def run(workspace, job):
    from bmi30_server_update import Updater
    op = Operation(workspace / ".bmi30_cloud_sync")

    class PortalUpdater(Updater):
        def progress(self, action, value, message, status="running", error=""):
            # The native updater announces 55 before snapshotting or installing.
            op.change(job, status=status, progress=value, message=message, error=error,
                      can_cancel=status in BUSY and value < 55)

    try:
        updater = PortalUpdater(workspace, client=DownloadClient(op, job))
        with updater.lock():
            # Native validation, transaction, activation and recovery.
            result = updater.update()
            if updater.current()["version"] != updater.client.selected["target"]:
                raise FirmwareError("The selected firmware was not installed.")
            op.change(job, status="succeeded", progress=100, can_cancel=False, message="Firmware operation completed.")
            return result
    except Cancelled:
        if read_json(op.path, {}).get("job") == job:
            op.change(job, status="cancelled", can_cancel=False, message="Download cancelled. Saved bytes retained.")
    except Exception as error:
        try:
            op.change(job, status="failed", can_cancel=False, error=str(error)[:350], message="Update failed.")
        except Cancelled:
            if read_json(op.path, {}).get("job") == job:
                op.change(job, status="cancelled", can_cancel=False, message="Download cancelled. Saved bytes retained.")
        raise


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    run(root, sys.argv[2])
