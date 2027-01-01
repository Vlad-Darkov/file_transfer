# Sending from the web page: the uploaded files are saved to a temporary folder and sent with sender.py
#
# The sender always works as the client, which takes no port here, so any number of transfers can run
# at once. Each has a random id that only the page that started it knows: without it, a transfer
# can't be watched or cancelled.

import atexit
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from flask import Blueprint, abort, jsonify, request
from os.path import abspath, dirname, join as join_pths

SENDER = join_pths(dirname(dirname(abspath(__file__))), "sender.py")
KEEP_FINISHED = 100  # How many finished transfers can still be asked about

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


transfers: dict[str, Transfer] = {}  # By their ids, oldest first
lock = threading.Lock()  # For changing transfers


@atexit.register
def _stop_transfers():
    for transfer in list(transfers.values()):
        transfer.cancel()


def _add(transfer: Transfer) -> str:
    """Remember a transfer, forget old finished ones and return the id of the new one."""

    transfer_id = secrets.token_urlsafe(24)

    with lock:
        finished = [key for key, old in transfers.items() if old.state != "running"]

        for key in finished[:max(len(finished) - KEEP_FINISHED, 0)]:
            del transfers[key]

        transfers[transfer_id] = transfer

    return transfer_id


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
    _require_page()
    request.max_form_parts = 100_000  # A folder can easily hold more than the default 1000 files

    host = request.form.get("host", "").strip()
    uploads = [upload for upload in request.files.getlist("files") if upload.filename]

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", host):
        return _error("Enter the receiver's address.")

    if not uploads:
        return _error("Choose files or a folder first.")

    work_dir = tempfile.mkdtemp(prefix="fitr-web-")
    files_dir = join_pths(work_dir, "files")

    try:
        os.mkdir(files_dir)
        _save_uploads(uploads, files_dir)

        # One file or folder is sent as itself. Several are put straight into the receiver's folder.
        names = os.listdir(files_dir)
        target = names[0] if len(names) == 1 else "."

        transfer = Transfer(work_dir, ["--role", "client", "--", files_dir, host, target])

    except (OSError, ValueError) as e:
        shutil.rmtree(work_dir, ignore_errors=True)
        return _error(f"Could not prepare the files: {e}")

    return jsonify(id=_add(transfer), state="running")


@web_send.get("/send/status/<transfer_id>")
def send_status(transfer_id: str):
    transfer = transfers.get(transfer_id)

    if not transfer:
        return jsonify(state="idle", log="")

    state = transfer.state  # Read first, so that a finished state always comes with the whole log
    return jsonify(state=state, log=transfer.log())


@web_send.post("/send/cancel/<transfer_id>")
def cancel_send(transfer_id: str):
    _require_page()
    transfer = transfers.get(transfer_id)

    if transfer:
        transfer.cancel()

    return jsonify(state=transfer.state if transfer else "idle")
