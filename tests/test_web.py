import importlib.util
import io
import os
import sys
import time
import unittest

from helpers import HOST, PROJECT, Case, in_thread
import receiver

FLASK = importlib.util.find_spec("flask") is not None
HEADERS = {"X-Fitr": "1"}
SILENT_HOST = "192.0.2.1"  # Reserved for documentation: connecting to it just waits


@unittest.skipUnless(FLASK, "The web server needs Flask")
class Web(Case):
    def setUp(self):
        super().setUp()
        sys.path.insert(0, os.path.join(PROJECT, "http"))
        self.addCleanup(sys.path.remove, os.path.join(PROJECT, "http"))
        import main
        import web_send
        self.web_send = web_send
        self.client = main.app.test_client()
        self.addCleanup(web_send._stop_transfers)

    def send(self, host):
        data = {"host": host, "files": (io.BytesIO(b"from the page"), "a.txt")}
        response = self.client.post("/send", data=data, headers=HEADERS, content_type="multipart/form-data")
        return response.get_json()["id"]

    def status(self, transfer_id):
        return self.client.get(f"/send/status/{transfer_id}").get_json()

    def test_project_files_are_not_served(self):
        for path in ("/get/.git/config", "/get/receiver.py", "/get/README.md", "/../receiver.py"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_the_server_connects_to_the_receiver(self):
        received = in_thread(receiver.recv, self.dst, HOST, role="server")
        transfer_id = self.send(HOST)
        self.assertIs(received(), True)
        end = time.monotonic() + 30

        while self.status(transfer_id)["state"] == "running" and time.monotonic() < end:
            time.sleep(0.1)

        self.assertEqual(self.status(transfer_id)["state"], "done")
        self.assertEqual(self.read(os.path.join(self.dst, "a.txt")), b"from the page")

    def test_transfers_run_side_by_side_and_only_their_page_sees_them(self):
        first, second = self.send(SILENT_HOST), self.send(SILENT_HOST)
        self.assertNotEqual(first, second)
        self.assertEqual(self.client.get("/send/status").status_code, 404)
        self.assertEqual(self.status("guess"), {"state": "idle", "log": ""})
        self.client.post("/send/cancel/guess", headers=HEADERS)
        self.assertEqual(self.client.post(f"/send/cancel/{first}").status_code, 403)  # Not from the page
        self.assertEqual(self.status(first)["state"], "running")

        self.client.post(f"/send/cancel/{first}", headers=HEADERS)
        self.assertEqual(self.status(first)["state"], "cancelled")
        self.assertEqual(self.status(second)["state"], "running")


if __name__ == "__main__":
    unittest.main()
