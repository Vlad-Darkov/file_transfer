import io
import os
import subprocess
import zipfile
from flask import Flask, abort, request, send_file, send_from_directory
from os.path import abspath, dirname, isfile, join as join_pths
from web_send import web_send

HTTP_DIR = dirname(__file__)
BASE_DIR = dirname(HTTP_DIR)
STATIC_DIR = join_pths(HTTP_DIR, "static")

app = Flask(__file__)
app.register_blueprint(web_send)  # Sending files from the web page

@app.route("/")
def serve_default():
    return serve_static("index.html")

@app.route("/get/dist/<name>")
def serve_fitr(name: str):
    path = abspath(join_pths(BASE_DIR, "dist", name))

    if name not in ("fitr", "fitr.cmd") or not isfile(path):
        abort(404)

    with open(path, "rb") as f:
        program = io.BytesIO(f.read())

    # Write the address used to reach this server into the download, for fitr's updates
    with zipfile.ZipFile(program, "a") as archive:
        archive.comment = request.host.encode()

    return send_file(io.BytesIO(program.getvalue()), as_attachment=True, download_name=name)

@app.route("/get/<path:path>")
def serve_get_app(path):
    return send_from_directory(BASE_DIR, path)

@app.route("/<path:path>")
def serve_static(path: str):
    return send_from_directory(STATIC_DIR, path)

if __name__ == "__main__":
    if os.name == "nt":  # Rebuild first, so that clients always get the current code
        subprocess.run(["cmd", "/c", abspath(join_pths(BASE_DIR, "build.cmd")), "--no-install"], check=True)

    app.run("0.0.0.0", 8021)