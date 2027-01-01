"""CORE-116, CORE-176: a refused write gets its JSON reply every time, not a connection reset, whether its body is too big or it was
refused before anyone read the body (the server reads and drops what is unread before answering, then closes the connection)."""
import http.client
import json
import os
import socket
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tests.test_access import Env
from unblockd import web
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


class RefusedBeforeReadTest(unittest.TestCase):
	"""CORE-176: refused by a check that runs before the body is read."""

	def refusals(self):
		"""(name, env, status, path, headers) for every such refusal with sign-in on."""
		e = Env(self)
		js = {"Content-Type": "application/json"}
		view = {**js, "Authorization": "Bearer " + e.person("vic", {"alpha": "viewer"})}
		cookie = {**js, "Cookie": f"{web.us.COOKIE}={e.users.new_session('vic')}"}
		t = "/api/b/alpha/tickets"
		return [("role", e, 403, t, view), ("no sign-in", e, 401, t, js), ("not a member", e, 404, "/api/b/beta/tickets", view),
		        ("cookie csrf", e, 403, t, cookie), ("sign-in page", e, 403, "/api/session", js), ("origin", e, 403, t, {**view, "Origin": "http://evil.example"}),
		        ("content type", e, 415, t, {**view, "Content-Type": "text/plain"}), ("no route", e, 404, "/nope", js),
		        ("wrong method", e, 405, "/api/needs", view)]

	def head(self, e, path, headers, length):
		s = socket.create_connection(("127.0.0.1", e.srv.server_port), timeout=30)
		self.addCleanup(s.close)
		h = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
		s.sendall(f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{e.srv.server_port}\r\n{h}Content-Length: {length}\r\n\r\n".encode())
		return s

	def reply(self, s):
		data = b""
		while chunk := s.recv(65536):
			data += chunk
		top, _, body = data.partition(b"\r\n\r\n")
		return int(top.split()[1]), json.loads(body), top.decode().lower()

	def waits_for_the_body(self, name, e, code, path, headers):
		s = self.head(e, path, headers, 2000)
		s.sendall(b"x" * 1000)
		s.settimeout(0.3)
		with self.assertRaises(TimeoutError, msg=f"{name}: answered with the body still unread"):
			s.recv(1)
		s.settimeout(30)
		s.sendall(b"x" * 1000)
		got, body, top = self.reply(s)
		self.assertEqual(got, code, f"{name}: {body}")
		self.assertIn("error", body)
		self.assertIn("connection: close", top)

	def test_the_reply_waits_until_the_body_is_read(self):
		for name, *case in self.refusals():
			with self.subTest(name):
				self.waits_for_the_body(name, *case)

	def test_the_shared_token_401_waits_too(self):
		e = Env(self, users=False)
		with mock.patch.dict(os.environ, {"UNBLOCKD_TOKEN": "secret"}):
			self.waits_for_the_body("shared token", e, 401, "/api/b/alpha/tickets", {"Content-Type": "application/json"})

	def test_a_large_refused_body_gets_the_message(self):
		big = b"x" * (3 * 2**20)
		for name, e, code, path, headers in self.refusals():
			with self.subTest(name):
				s = self.head(e, path, headers, len(big))
				s.sendall(big)
				self.assertEqual(self.reply(s)[0], code)

	def test_a_client_that_stops_sending_still_gets_the_reply(self):
		e = Env(self)
		with mock.patch.object(web, "DRAIN_IDLE_S", 0.2):
			s = self.head(e, "/api/b/alpha/tickets", {"Content-Type": "application/json"}, 2000)
			s.sendall(b"x" * 1000)
			s.settimeout(10)
			self.assertEqual(self.reply(s)[0], 401)

	def test_past_drain_max_nothing_is_read(self):
		e = Env(self)
		s = self.head(e, "/api/b/alpha/tickets", {"Content-Type": "application/json"}, web.DRAIN_MAX + 1)
		s.settimeout(5)  # under DRAIN_IDLE_S: the answer must not wait for a body
		self.assertEqual(self.reply(s)[0], 401)

	def test_a_bad_length_is_a_400(self):
		e = Env(self, users=False)
		for bad in ("abc", "-1", "9" * 5000):  # int() refuses 5000 digits
			with self.subTest(bad[:5]):
				got, body, _ = self.reply(self.head(e, "/api/b/alpha/tickets", {"Content-Type": "application/json"}, bad))
				self.assertEqual((got, body["error"]), (400, "bad Content-Length"))


if __name__ == "__main__":
	unittest.main()
