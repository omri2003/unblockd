"""Attachments in an S3-compatible bucket, and the attachment size limit (CORE-35).

Signing is checked against AWS's own published Signature Version 4 examples; the bucket path runs against a small fake S3
server (stdlib, below) that checks every request's signature and payload hash, on a SQLite board (and MongoDB when
UNBLOCKD_TEST_MONGO is set). UNBLOCKD_TEST_S3 = a real S3-compatible endpoint (CI: SeaweedFS) as
s3+http://ACCESS:SECRET@host:port/bucket runs the same round trip against it."""
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from unblockd import connectors as cn
from unblockd import knowledge as kn
from unblockd import s3, sql
from unblockd import system as sy
from unblockd.errors import TicketError
from unblockd.store import Store

try:
	import cryptography  # noqa: F401 - stored secrets need it (secret.py)
	CRYPTO = True
except ImportError:
	CRYPTO = False
REAL = os.environ.get("UNBLOCKD_TEST_S3")
MONGO = os.environ.get("UNBLOCKD_TEST_MONGO")
ACCESS, SECRET = "AKTEST", "test-secret/with+chars"


class SignatureTest(unittest.TestCase):
	def test_aws_iam_example(self):
		"""docs.aws.amazon.com, 'Examples of the complete Signature Version 4 signing process' (GET ListUsers, 2015-08-30)."""
		auth = s3.sign("GET", "/", {"Action": "ListUsers", "Version": "2010-05-08"},
		               {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8", "Host": "iam.amazonaws.com", "X-Amz-Date": "20150830T123600Z"},
		               s3.EMPTY_SHA, "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "us-east-1", "iam")
		self.assertEqual(auth, "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/iam/aws4_request, "
		                       "SignedHeaders=content-type;host;x-amz-date, Signature=5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7")

	def test_aws_s3_get_object_example(self):
		"""docs.aws.amazon.com S3 API, 'Signature Calculations for the Authorization Header', example GET Object."""
		auth = s3.sign("GET", "/test.txt", {}, {"Host": "examplebucket.s3.amazonaws.com", "Range": "bytes=0-9",
		                                         "x-amz-content-sha256": s3.EMPTY_SHA, "x-amz-date": "20130524T000000Z"},
		               s3.EMPTY_SHA, "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "us-east-1")
		self.assertTrue(auth.endswith("SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
		                              "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"), auth)

	def test_urls(self):
		b = s3.Bucket("s3+http://AK:S%2Fx@127.0.0.1:9000/files/team/a/?region=eu-west-1")
		self.assertEqual((b.scheme, b.host, b.bucket, b.prefix, b.region, b.access, b.secret), ("http", "127.0.0.1:9000", "files", "team/a/", "eu-west-1", "AK", "S/x"))
		self.assertEqual(b.key("pay", "PAY-1", "log.txt"), "team/a/pay/PAY-1/log.txt")
		self.assertEqual(s3.Bucket("s3://AK@r2.example.com/b1").scheme, "https")
		for bad, msg in (("s3://AK@host", "give the host and the bucket"), ("s3://host/bucket", "access key id"), ("s3://AK@h/B_x", "bad bucket name")):
			with self.assertRaisesRegex(TicketError, msg):
				s3.Bucket(bad)
		self.assertNotIn("S%2Fx", s3.redact("s3+http://AK:S%2Fx@h/b"))


class FakeS3(BaseHTTPRequestHandler):
	"""Path-style S3: PUT / GET / HEAD / DELETE objects and buckets. Every request must carry a valid SigV4 signature for
	(ACCESS, SECRET) and a payload hash equal to the body's, or it is refused like S3 refuses it."""
	objects: dict = {}
	buckets: set = set()
	seen: list = []

	def log_message(self, *a):
		pass

	def _reply(self, code: int, body: bytes = b"", ctype: str = "application/xml"):
		self.send_response(code)
		self.send_header("Content-Type", ctype)
		self.send_header("Content-Length", str(len(body)))
		self.end_headers()
		if self.command != "HEAD":
			self.wfile.write(body)

	def _error(self, code: int, name: str):
		self._reply(code, f"<?xml version=\"1.0\"?><Error><Code>{name}</Code><Message>{name} (fake)</Message></Error>".encode())

	def _go(self):
		n = int(self.headers.get("Content-Length") or 0)
		body = self.rfile.read(n) if n else b""
		auth = self.headers.get("Authorization", "")
		m = re.match(r"AWS4-HMAC-SHA256 Credential=([^/]+)/(\d{8})/([^/]+)/s3/aws4_request, SignedHeaders=([^,]+), Signature=([0-9a-f]{64})$", auth)
		sha = self.headers.get("x-amz-content-sha256", "")
		if not m or sha != hashlib.sha256(body).hexdigest():
			return self._error(400, "XAmzContentSHA256Mismatch" if m else "AuthorizationHeaderMalformed")
		if m[1] != ACCESS:
			return self._error(403, "InvalidAccessKeyId")
		signed = {h: self.headers.get(h, "") for h in m[4].split(";")}
		if s3.sign(self.command, self.path, {}, signed, sha, ACCESS, SECRET, m[3]) != auth:
			return self._error(403, "SignatureDoesNotMatch")
		FakeS3.seen.append((self.command, self.path))
		bucket, _, key = self.path.lstrip("/").partition("/")
		if not key:
			if self.command == "PUT":
				FakeS3.buckets.add(bucket)
				return self._reply(200)
			return self._reply(200) if bucket in FakeS3.buckets else self._error(404, "NoSuchBucket")
		if bucket not in FakeS3.buckets:
			return self._error(404, "NoSuchBucket")
		if self.command == "PUT":
			FakeS3.objects[(bucket, key)] = body
			return self._reply(200)
		if self.command == "DELETE":
			FakeS3.objects.pop((bucket, key), None)
			return self._reply(204)
		if (bucket, key) not in FakeS3.objects:
			return self._error(404, "NoSuchKey")
		return self._reply(200, FakeS3.objects[(bucket, key)], "application/octet-stream")

	do_PUT = do_GET = do_HEAD = do_DELETE = _go


def fake_server(test) -> int:
	FakeS3.objects, FakeS3.buckets, FakeS3.seen = {}, {"files"}, []
	srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeS3)
	threading.Thread(target=srv.serve_forever, daemon=True).start()
	test.addCleanup(srv.server_close)
	test.addCleanup(srv.shutdown)
	return srv.server_address[1]


class _Board:
	"""A system database with an s3 connector, and a database board of the subclass's kind."""
	def setUp(self):
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.addCleanup(tmp.cleanup)
		self.addCleanup(sql.disconnect)
		self.tmp = Path(tmp.name)
		env = mock.patch.dict(os.environ, {"UNBLOCKD_SYSTEM_DB": str(self.tmp / "system.db"), "UNBLOCKD_SYSTEM_DB_FILE": "",
		                                   "UNBLOCKD_SECRET_KEY": "k" * 40, "UNBLOCKD_SECRET_KEY_FILE": ""})
		env.start()
		self.addCleanup(env.stop)
		self.sys = sy.from_env()
		self.addCleanup(self.sys.close)
		self.bucket_url = self.url_for_bucket()
		self.sys.add_connector("files", self.bucket_url)
		self.loc = self.board_location()
		self.s = Store(self.loc)
		self.s.create({"title": "pay"}, prefix="PAY")
		self.pre = f"ub/{self.s.backend.board}/"  # object keys: <prefix>/<board>/...; MongoBucketTest's board id is random (CORE-112)

	def url_for_bucket(self) -> str:
		return f"s3+http://{ACCESS}:{SECRET.replace('/', '%2F').replace('+', '%2B')}@127.0.0.1:{fake_server(self)}/files/ub"

	def board_location(self) -> str:
		return "sqlite:///" + (self.tmp / "b.db").as_posix() + "#pay"

	def objects(self) -> dict:
		return {k: v for (b, k), v in FakeS3.objects.items() if b == "files"}

	def test_round_trip_in_the_bucket(self):
		self.assertEqual(self.s.update_board({"attachments": {"s3": "files"}})["changed"], ["attachments"])
		kn.attach(self.s, "PAY-1", "log.txt", "line one\nline two é")
		self.assertEqual(self.objects(), {self.pre + "PAY-1/log.txt": "line one\nline two é".encode()})
		self.assertEqual(kn.read_file(self.s, "PAY-1", "log.txt"), "line one\nline two é")
		self.assertEqual(kn.list_files(self.s, "PAY-1"), [{"name": "log.txt", "bytes": len("line one\nline two é".encode())}])
		self.assertEqual(self.s.get("PAY-1")["files"], ["log.txt"])
		self.assertIn("line two", json.dumps(kn.context(self.s, "PAY-1")))  # workers get it like any attachment
		self.assertEqual(self.stored_bytes("PAY-1", "log.txt"), b"")  # the database holds only the pointer
		kn.attach(self.s, "PAY-1", "log.txt", "rewritten")  # same key: replaced in place
		self.assertEqual(self.objects(), {self.pre + "PAY-1/log.txt": b"rewritten"})
		kn.detach(self.s, "PAY-1", "log.txt")
		self.assertEqual(self.objects(), {})
		self.assertEqual(kn.list_files(self.s, "PAY-1"), [])

	def test_images_go_to_the_bucket_too(self):  # CORE-101: a ticket's images follow the attachments setting
		from unblockd import media
		self.s.update_board({"attachments": {"s3": "files"}})
		gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAICRAEAOw==")
		out = media.add(self.s, "PAY-1", gif)
		self.assertEqual(self.objects(), {f"{self.pre}PAY-1/media/{out['name']}": gif})
		self.assertEqual(media.read(self.s, "PAY-1", out["name"]), (gif, "image/gif"))
		self.assertEqual(self.s.get("PAY-1")["files"], [])
		self.s.delete("PAY-1")
		self.assertEqual(self.objects(), {})

	def test_switching_back_keeps_old_files_readable(self):
		self.s.update_board({"attachments": {"s3": "files"}})
		kn.attach(self.s, "PAY-1", "old.md", "in the bucket")
		self.s.update_board({"attachments": None})
		kn.attach(self.s, "PAY-1", "new.md", "in the database")
		self.assertEqual(set(self.objects()), {self.pre + "PAY-1/old.md"})
		self.assertEqual(kn.read_file(self.s, "PAY-1", "old.md"), "in the bucket")
		self.assertEqual(kn.read_file(self.s, "PAY-1", "new.md"), "in the database")
		kn.attach(self.s, "PAY-1", "old.md", "moved home")  # rewritten while the setting is off: into the database, bucket copy gone
		self.assertEqual(self.objects(), {})
		self.assertEqual(kn.read_file(self.s, "PAY-1", "old.md"), "moved home")

	def test_deleting_the_ticket_deletes_its_objects(self):
		self.s.update_board({"attachments": {"s3": "files"}})
		kn.attach(self.s, "PAY-1", "a.md", "a")
		kn.attach(self.s, "PAY-1", "b.md", "b")
		self.s.delete("PAY-1")
		self.assertEqual(self.objects(), {})

	def test_a_bucket_that_refuses_writes_nothing(self):
		self.s.update_board({"attachments": {"s3": "files"}})
		self.sys.set_password("files", "wrong")
		s3._BUCKETS.clear()
		with self.assertRaisesRegex(TicketError, r"bucket files at 127\.0\.0\.1:\d+: storing " + re.escape(self.pre) + r"PAY-1/x\.md failed: SignatureDoesNotMatch.*set-password"):
			kn.attach(self.s, "PAY-1", "x.md", "x")
		self.assertEqual(kn.list_files(self.s, "PAY-1"), [])
		self.assertNotIn("wrong", json.dumps(self.sys.connectors()))

	def test_settings_are_checked(self):
		with self.assertRaisesRegex(TicketError, "no bucket connector 'nope' in the system database \\(files\\)"):
			self.s.update_board({"attachments": {"s3": "nope"}})
		with self.assertRaisesRegex(TicketError, "attachments must be null"):
			self.s.update_board({"attachments": {"bucket": "files"}})
		self.sys.add_connector("db2", "sqlite:///" + (self.tmp / "other.db").as_posix())
		with self.assertRaisesRegex(TicketError, "connector db2 is a sqlite database, not a bucket"):
			self.s.update_board({"attachments": {"s3": "db2"}})
		with self.assertRaisesRegex(TicketError, "connector files is a bucket: boards live in a database connector"):
			self.sys.add_board("x", connector="files")

	def test_a_move_to_a_folder_copies_the_bytes(self):
		self.s.update_board({"attachments": {"s3": "files"}})
		kn.attach(self.s, "PAY-1", "log.txt", "from the bucket")
		self.s.update_board({"attachments": None})  # a folder board keeps tickets/files/<ID>/: the setting can't move with it
		dst = self.tmp / "folder" / "tickets"
		dst.mkdir(parents=True)
		self.assertEqual(cn.migrate(self.loc, str(dst))["attachments"], 1)
		self.assertEqual((dst / "files" / "PAY-1" / "log.txt").read_bytes(), b"from the bucket")


@unittest.skipUnless(CRYPTO, "the cryptography package stores the bucket's secret (pip install cryptography)")
class SqliteBucketTest(_Board, unittest.TestCase):
	def stored_bytes(self, tid, name):
		db = sqlite3.connect(self.loc[len("sqlite:///"):].rpartition("#")[0])
		try:
			return db.execute("SELECT data FROM ub_files WHERE id = ? AND name = ?", (tid, name)).fetchone()[0]
		finally:
			db.close()


@unittest.skipUnless(CRYPTO and MONGO, "set UNBLOCKD_TEST_MONGO (and install cryptography)")
class MongoBucketTest(_Board, unittest.TestCase):
	def board_location(self):
		import uuid  # noqa: PLC0415
		loc = f"{MONGO.rstrip('/')}/ub_s3_test#b{uuid.uuid4().hex[:8]}"
		self.addCleanup(lambda: cn.open_backend(loc).drop())
		return loc

	def stored_bytes(self, tid, name):
		return bytes(self.s.backend.db.ub_files.find_one({"board": self.s.backend.board, "id": tid, "name": name})["data"])


@unittest.skipUnless(CRYPTO and REAL, "set UNBLOCKD_TEST_S3 to s3+http://ACCESS:SECRET@host:port/bucket (CI: SeaweedFS)")
class RealBucketTest(unittest.TestCase):
	def test_round_trip(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, mock.patch.dict(
				os.environ, {"UNBLOCKD_SYSTEM_DB": str(Path(d) / "system.db"), "UNBLOCKD_SYSTEM_DB_FILE": "",
				             "UNBLOCKD_SECRET_KEY": "k" * 40, "UNBLOCKD_SECRET_KEY_FILE": ""}):
			sysdb = sy.from_env()
			self.addCleanup(sysdb.close)
			self.addCleanup(sql.disconnect)
			b = s3.Bucket(REAL)
			b._request("PUT")  # create the bucket (already there: refused, which is fine)
			b.check()
			wrong = re.sub(r"^([^:]+://[^:@/]+:)[^@]*@", r"\1not-the-secret@", REAL)  # the server checks keys (CI configures one identity)
			with self.assertRaisesRegex(TicketError, r"checking the bucket failed: .*set-password"):
				s3.Bucket(wrong).check()
			sysdb.add_connector("files", REAL)
			s = Store("sqlite:///" + (Path(d) / "b.db").as_posix() + "#pay")
			s.create({"title": "pay"}, prefix="PAY")
			s.update_board({"attachments": {"s3": "files"}})
			kn.attach(s, "PAY-1", "log.txt", "via a real bucket")
			self.assertEqual(b.get(b.key("pay", "PAY-1", "log.txt")), b"via a real bucket")
			self.assertEqual(kn.read_file(s, "PAY-1", "log.txt"), "via a real bucket")
			kn.detach(s, "PAY-1", "log.txt")
			self.assertIsNone(b.get(b.key("pay", "PAY-1", "log.txt")))


class LimitTest(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.addCleanup(tmp.cleanup)
		self.addCleanup(sql.disconnect)
		self.tmp = Path(tmp.name)

	def test_ten_mb_by_default_then_the_board_setting(self):
		d = self.tmp / "tickets"
		d.mkdir()
		s = Store(d)
		s.create({"title": "x"}, prefix="T")
		self.assertEqual(s.config["attachment_max_mb"], 10)
		kn.attach(s, "T-1", "big.txt", "a" * (10 * 2**20))  # exactly the limit: taken
		with self.assertRaisesRegex(TicketError, r"^big\.txt is 10\.0 MB; this board takes files up to 10 MB \(board setting attachment_max_mb\)"):
			kn.attach(s, "T-1", "big.txt", "a" * (10 * 2**20 + 1))
		s.update_board({"attachment_max_mb": 0.5})
		with self.assertRaisesRegex(TicketError, r"is 0\.6 MB; this board takes files up to 0\.5 MB"):
			kn.attach(s, "T-1", "mid.txt", "a" * 600_000)
		for bad in (0, -1, 101, "10", True):
			with self.assertRaisesRegex(TicketError, "attachment_max_mb must be a number of MB above 0, at most 100"):
				s.update_board({"attachment_max_mb": bad})

	def test_a_database_board_too(self):
		s = Store("sqlite:///" + (self.tmp / "b.db").as_posix() + "#pay")
		s.create({"title": "x"}, prefix="PAY")
		s.update_board({"attachment_max_mb": 1})
		with self.assertRaisesRegex(TicketError, "this board takes files up to 1 MB"):
			kn.attach(s, "PAY-1", "big.txt", "a" * (2**20 + 1))
		self.assertEqual(kn.list_files(s, "PAY-1"), [])

	def test_a_folder_board_refuses_a_bucket(self):
		d = self.tmp / "tickets"
		d.mkdir()
		(d / "unblockd.json").write_text(json.dumps({"attachments": {"s3": "files"}}), encoding="utf-8")
		with self.assertRaisesRegex(TicketError, "a folder board keeps its files in tickets/files/<ID>/"):
			Store(d)

	def test_rest_takes_a_file_bigger_than_the_old_request_cap(self):
		from unblockd import web  # noqa: PLC0415
		d = self.tmp / "p" / "tickets"
		d.mkdir(parents=True)
		(d / "unblockd.json").write_text("{}", encoding="utf-8")
		Store(d).create({"title": "x"}, prefix="T")
		import urllib.request  # noqa: PLC0415
		from unblockd.boards import Boards  # noqa: PLC0415
		srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		with mock.patch.object(web, "BOARDS", Boards([str(self.tmp)])):
			threading.Thread(target=srv.serve_forever, daemon=True).start()
			try:
				body = json.dumps({"name": "big.txt", "content": "b" * 2_000_000}).encode()
				req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/tickets/T-1/files", data=body, method="POST",
				                             headers={"Content-Type": "application/json"})
				with urllib.request.urlopen(req, timeout=10) as r:
					self.assertEqual(json.loads(r.read()), {"name": "big.txt", "bytes": 2_000_000})
			finally:
				srv.shutdown()
				srv.server_close()


class UpgradeTest(unittest.TestCase):
	def test_a_schema_1_database_gains_the_loc_column(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			url = "sqlite:///" + (Path(d) / "b.db").as_posix()
			with mock.patch.object(sql, "STEPS", sql.STEPS[:1]):  # a database an unblockd before CORE-35 made
				sql.SqlBackend(url, "pay").write({"id": "PAY-1", "title": "x", "status": "todo"})
			sql.disconnect()
			with contextlib.redirect_stderr(io.StringIO()):
				s = Store(url + "#pay")  # upgraded on connect
			kn.attach(s, "PAY-1", "a.md", "kept")  # the insert names loc: works only once the column exists
			self.assertEqual(kn.read_file(s, "PAY-1", "a.md"), "kept")
			sql.disconnect()


if __name__ == "__main__":
	unittest.main()
