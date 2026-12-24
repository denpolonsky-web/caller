"""Настройки и скачивание. Интернет не нужен: файл отдаёт свой сервер."""

import hashlib
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from protokol import config, fetch  # noqa: E402

BODY = bytes(range(256)) * 5000
DIGEST = hashlib.sha256(BODY).hexdigest()


class Shelf(BaseHTTPRequestHandler):
    asked: list = []

    def do_GET(self):
        have = int(self.headers.get("Range", "bytes=0-")[6:-1])
        Shelf.asked.append(have)
        self.send_response(206 if have else 200)
        self.send_header("Content-Length", str(len(BODY) - have))
        self.end_headers()
        self.wfile.write(BODY[have:])

    def log_message(self, *_):
        pass


class TestFetch(unittest.TestCase):
    def setUp(self):
        Shelf.asked.clear()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Shelf)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/file"
        self.dir = tempfile.TemporaryDirectory()
        self.target = Path(self.dir.name) / "model.onnx"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.dir.cleanup()

    def test_whole_file(self):
        parts = []
        fetch.download(self.url, self.target, DIGEST, parts.append)
        self.assertEqual(self.target.read_bytes(), BODY)
        self.assertEqual(parts[-1], 1)

    def test_continues_after_break(self):
        self.target.with_suffix(".onnx.part").write_bytes(BODY[:1000])
        fetch.download(self.url, self.target, DIGEST)
        self.assertEqual((Shelf.asked, self.target.read_bytes()), ([1000], BODY))

    def test_wrong_sum_leaves_nothing(self):
        with self.assertRaises(RuntimeError):
            fetch.download(self.url, self.target, "0" * 64)
        self.assertEqual(list(Path(self.dir.name).iterdir()), [])


class TestConfig(unittest.TestCase):
    def test_saves_only_known_settings(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(config, "CONFIG_PATH", Path(folder) / "config.json"):
            config.save({"my_name": "Анна", "чужое": 1, "models": {"talk": "off:"}})
            now = config.load()
        self.assertEqual((now["my_name"], now["models"]["talk"], now["models"]["asr"]), ("Анна", "off:", "local:gigaam-v4"))
        self.assertNotIn("чужое", now)

    def test_refuses_wrong_values(self):
        for patch in ({"port": "8765"}, {"recognize": "never"}, {"models": {"asr": "ollama:x"}}, {"nope": 1}):
            self.assertTrue(config.validate(patch), patch)
        self.assertIsNone(config.validate({"recognize": "ask", "models": {"asr": "local:large-v3"}}))


if __name__ == "__main__":
    unittest.main()
