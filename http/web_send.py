# Sending from the web page: the uploaded files are saved to a temporary folder and sent with sender.py

import atexit
import ipaddress
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from flask import Blueprint, abort, jsonify, request
from os.path import abspath, dirname, join as join_pths

SENDER = join_pths(dirname(dirname(abspath(__file__))), "sender.py")
ROLES = ("server", "client")

web_send = Blueprint("web_send", __name__)


def read_log(path: str) -> str:
    """The end of the sender's output, tidied up for the page."""

    with open(path, "rb") as f:
        f.seek(max(0, os.path.getsize(path) - 4000))
        text = f.read().decode("utf-8", errors="replace")

    lines = []

    for line in text.replace("\r\n", "\n").split("\n"):
        line = line.split("\r")[-1]  # The progress is redrawn with "\r", keep the newest
        line = re.sub(r"▬+|\s{2,}", " ", line).strip()  # The page doesn't need the text progress bar

        if line:
            lines.append(line)

    return "\n".join(lines)


class Transfer:
    """One run of sender.py. It is a separate process, so that it can be cancelled while waiting."""

    def __init__(self, work_dir: str, arguments: list[str]):
        self.work_dir = work_dir
        self.log_path = join_pths(work_dir, "log.txt")
        self.state = "running"
        self.final_log = ""
        self.cancelled = False

        with open(self.log_path, "wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-u", SENDER, *arguments],
                stdout=log,
                stderr=subprocess.STDOUT,
                env={**os.environ, "PYTHONIOENCODING": "utf-8", "FITR_NO_DEFAULTS": "1"}  # The page gives everything itself
            )

        self.watcher = threading.Thread(target=self._watch, daemon=True)
        self.watcher.start()

    def _watch(self):
        exit_code = self.process.wait()
        self.final_log = read_log(self.log_path)
        self.state = "cancelled" if self.cancelled else "done" if exit_code == 0 else "failed"
        shutil.rmtree(self.work_dir, ignore_errors=True)  # Don't keep the uploaded files

    def log(self) -> str:
        if self.state == "running":
            try:
                return read_log(self.log_path)
            except OSError:
                pass  # It has just finished

        return self.final_log

    def cancel(self):
        if self.state == "running":
            self.cancelled = True
            self.process.kill()
            self.watcher.join(timeout=5)


transfer: Transfer | None = None
lock = threading.Lock()  # Only one transfer at a time: they all use the same port


@atexit.register
def _stop_transfer():
    if transfer:
        transfer.cancel()


def _error(message: str, status: int = 400):
    return jsonify(error=message), status


def _require_page():
    # Other web sites can't add this header, so they can't make your browser send files
    if request.headers.get("X-Fitr") != "1":
        abort(403)


def _save_uploads(uploads, folder: str):
    """Save the uploaded files, keeping the folder structure in their names."""

    for upload in uploads:
        parts = upload.filename.replace("\\", "/").split("/")

        if any(part in ("", ".", "..") or ":" in part or "\0" in part for part in parts):
            raise ValueError(f"Invalid file name: {upload.filename!r}")

        path = join_pths(folder, *parts)
        os.makedirs(dirname(path), exist_ok=True)
        upload.save(path)


@web_send.post("/send")
def start_send():
    global transfer

    _require_page()
    request.max_form_parts = 100_000  # A folder can easily hold more than the default 1000 files

    role = request.form.get("role")
    host = request.form.get("host", "").strip()
    uploads = [upload for upload in request.files.getlist("files") if upload.filename]

    if role not in ROLES:
        return _error("Choose server or client.")

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", host):
        return _error("Enter the receiver's address.")

    if role == "server":
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return _error("In server mode, give the receiver as an IP address.")

    if not uploads:
        return _error("Choose files or a folder first.")

    with lock:
        if transfer and transfer.state == "running":
            return _error("Another transfer is still running.", 409)

        work_dir = tempfile.mkdtemp(prefix="fitr-web-")
        files_dir = join_pths(work_dir, "files")

        try:
            os.mkdir(files_dir)
            _save_uploads(uploads, files_dir)

            # One file or folder is sent as itself. Several are put straight into the receiver's folder.
            names = os.listdir(files_dir)
            target = names[0] if len(names) == 1 else "."

            transfer = Transfer(work_dir, ["--role", role, "--", files_dir, target, host])

        except (OSError, ValueError) as e:
            shutil.rmtree(work_dir, ignore_errors=True)
            return _error(f"Could not prepare the files: {e}")

    return jsonify(state="running")


@web_send.get("/send/status")
def send_status():
    if not transfer:
        return jsonify(state="idle", log="")

    state = transfer.state  # Read first, so that a finished state always comes with the whole log
    return jsonify(state=state, log=transfer.log())


@web_send.post("/send/cancel")
def cancel_send():
    _require_page()

    if transfer:
        transfer.cancel()

    return jsonify(state=transfer.state if transfer else "idle")
