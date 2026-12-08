"""CORE-116: a body too big for its route gets the 400 JSON reply every time, not a connection reset (the server reads and drops
the body before answering, then closes the connection)."""
import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from unblockd.boards import Boards
from unblockd.store import Store


class RefusedBodyTest(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.addCleanup(tmp.cleanup)
		d = Path(tmp.name) / "proj" / "tickets"
		d.mkdir(parents=True)
		(d / "unblockd.json").write_text(json.dumps({"id": "proj", "title": "P"}), encoding="utf-8")
		Store(d).create({"title": "screens"}, tid="UI-1")
		from unblockd import web
		old = web.BOARDS
		web.BOARDS = Boards([tmp.name])
		self.addCleanup(lambda: setattr(web, "BOARDS", old))
		self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()
		self.addCleanup(self.srv.server_close)
		self.addCleanup(self.srv.shutdown)

	def post(self, path, body, ctype):
		c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=30)
		try:
			c.request("POST", "/api/b/proj" + path, body=body, headers={"Content-Type": ctype})
			r = c.getresponse()
			return r.status, json.loads(r.read()), r.getheader("Connection")
		finally:
			c.close()

	def test_oversized_image_gets_the_400_text_every_time(self):
		big = b"x" * (5 * 2**20 + 1)
		for _ in range(20):
			code, body, conn = self.post("/tickets/UI-1/media", big, "image/png")
			self.assertEqual(code, 400)
			self.assertIn("the image is 5.0 MB; this board takes images up to 5 MB", body["error"])
			self.assertEqual(conn, "close")

	def test_oversized_json_body_too(self):
		code, body, _ = self.post("/tickets", b"{" + b" " * 1_100_000 + b"}", "application/json")
		self.assertEqual(code, 400)
		self.assertIn("request too large", body["error"])

	def test_the_server_still_answers_afterwards(self):
		self.post("/tickets/UI-1/media", b"x" * (5 * 2**20 + 1), "image/png")
		c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
		c.request("GET", "/api/b/proj/tickets/UI-1")
		self.assertEqual(c.getresponse().status, 200)
		c.close()


if __name__ == "__main__":
	unittest.main()
