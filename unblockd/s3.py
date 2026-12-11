"""Attachments in an S3-compatible bucket (CORE-35): AWS S3, Cloudflare R2, MinIO, Supabase Storage. Stdlib only.

Owner decision 2026-11-08: a database board keeps attachment bytes in its own database by default (no setup); the board
setting `attachments: {"s3": "<connector>"}` sends NEW files to a bucket instead. Folder boards keep tickets/files/<ID>/.

The bucket is a connector in the system database (system.py), like a database address:
    python -m unblockd.cli system add-connector files "s3://ACCESS_KEY_ID@host[:port]/bucket[/prefix]?region=us-east-1" --password-stdin
with the secret access key as the password, so it is stored encrypted with the secret key (CORE-41) and never shown.
`s3://` talks HTTPS, `s3+http://` plain HTTP (a local MinIO). Path-style addressing (host/bucket/key): every S3-compatible
server takes it. region defaults to us-east-1 (R2: auto).

Where the bytes are is recorded per file (the database row's `loc` = "<connector>:<object key>", NULL = in the database), so
turning the setting on or off only changes where new files go: old ones are read from where they were written.
Requests are signed with AWS Signature Version 4 (`sign`), checked against AWS's published examples in tests/test_s3.py.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .errors import TicketError

SCHEMES = ("s3://", "s3+http://")
REGION = "us-east-1"
TIMEOUT = 30  # seconds per request
EMPTY_SHA = hashlib.sha256(b"").hexdigest()
_BUCKETS: dict[str, "Bucket"] = {}  # connector URL (with its secret) -> Bucket, per process


def is_s3(url) -> bool:
	return isinstance(url, str) and url.startswith(SCHEMES)


def redact(url: str) -> str:
	"""An s3 URL with its secret access key hidden (the access key id stays: it says which key is used)."""
	from .sql import redact as r  # noqa: PLC0415 - one rule for every URL
	return r(url)


def _hmac(key: bytes, msg: str) -> bytes:
	return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sign(method: str, path: str, query: dict, headers: dict, payload_sha: str, access: str, secret: str, region: str,
         service: str = "s3") -> str:
	"""The Authorization header of a Signature Version 4 request. headers must hold host and x-amz-date (YYYYMMDDTHHMMSSZ);
	every header given is signed. path is already URI-encoded (S3: each segment once)."""
	h = {k.lower(): " ".join(str(v).strip().split()) for k, v in headers.items()}
	amz_date = h["x-amz-date"]
	day = amz_date[:8]
	cq = "&".join(f"{quote(k, safe='-_.~')}={quote(str(v), safe='-_.~')}" for k, v in sorted(query.items()))
	names = sorted(h)
	creq = "\n".join([method, path, cq, "".join(f"{k}:{h[k]}\n" for k in names), ";".join(names), payload_sha])
	scope = f"{day}/{region}/{service}/aws4_request"
	sts = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(creq.encode("utf-8")).hexdigest()])
	k = _hmac(("AWS4" + secret).encode("utf-8"), day)
	for part in (region, service, "aws4_request"):
		k = _hmac(k, part)
	sig = hmac.new(k, sts.encode("utf-8"), hashlib.sha256).hexdigest()
	return f"AWS4-HMAC-SHA256 Credential={access}/{scope}, SignedHeaders={';'.join(names)}, Signature={sig}"


class Bucket:
	"""One bucket (and optional key prefix) at an S3-compatible endpoint. url = s3[+http]://ACCESS:SECRET@host[:port]/bucket[/prefix][?region=r]."""

	def __init__(self, url: str):
		if not is_s3(url):
			raise TicketError(f"not a bucket address: {redact(url)!r} (s3://ACCESS_KEY_ID@host/bucket, or s3+http:// for plain HTTP)")
		scheme, _, rest = url.partition("://")
		u = urlsplit("x://" + rest)
		self.scheme = "http" if scheme == "s3+http" else "https"
		self.host = u.netloc.rpartition("@")[2]
		self.access, self.secret = unquote(u.username or ""), unquote(u.password or "")
		self.bucket, _, prefix = u.path.strip("/").partition("/")
		self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
		self.region = (parse_qs(u.query).get("region") or [REGION])[0]
		self.where = f"bucket {self.bucket} at {self.host}"
		if not self.host or not self.bucket:
			raise TicketError(f"{redact(url)!r}: give the host and the bucket, e.g. s3://ACCESS_KEY_ID@s3.us-east-1.amazonaws.com/my-bucket")
		if not re.match(r"^[a-z0-9][a-z0-9.-]{1,62}$", self.bucket):
			raise TicketError(f"bad bucket name {self.bucket!r}: 3-63 characters, lowercase a-z, 0-9, . -")
		if not self.access:
			raise TicketError(f"{redact(url)!r}: put the access key id before the host: s3://ACCESS_KEY_ID@{self.host}/{self.bucket}")

	def key(self, board: str, tid: str, name: str) -> str:
		return f"{self.prefix}{board}/{tid}/{name}"

	def _request(self, method: str, key: str = "", data: bytes = b"") -> tuple[int, bytes]:
		if not self.secret:
			raise TicketError(f"{self.where}: the connector has no secret access key: "
			                  "python -m unblockd.cli system set-password NAME --password-stdin")
		path = "/" + quote(self.bucket, safe="") + ("/" + quote(key, safe="/~") if key else "")
		sha = hashlib.sha256(data).hexdigest()
		headers = {"host": self.host, "x-amz-date": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"), "x-amz-content-sha256": sha}
		headers["authorization"] = sign(method, path, {}, headers, sha, self.access, self.secret, self.region)
		req = urllib.request.Request(f"{self.scheme}://{self.host}{path}", data=data if method == "PUT" else None, method=method, headers=headers)
		try:
			with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
				return r.status, r.read()
		except urllib.error.HTTPError as e:
			body = e.read() if method != "HEAD" else b""
			return e.code, body
		except (urllib.error.URLError, OSError) as e:
			raise TicketError(f"can't reach {self.where}: {getattr(e, 'reason', e)}") from None

	def _fail(self, what: str, status: int, body: bytes) -> TicketError:
		code = re.search(rb"<Code>([^<]*)</Code>", body or b"")
		msg = re.search(rb"<Message>([^<]*)</Message>", body or b"")
		detail = (code[1].decode("utf-8", "replace") if code else f"HTTP {status}") + (f": {msg[1].decode('utf-8', 'replace')}" if msg else "")
		hint = {403: " (check the connector's access key and secret: system set-password)", 404: " (does the bucket exist?)"}.get(status, "")
		return TicketError(f"{self.where}: {what} failed: {detail}{hint}")

	def put(self, key: str, data: bytes) -> None:
		status, body = self._request("PUT", key, data)
		if status // 100 != 2:
			raise self._fail(f"storing {key}", status, body)

	def get(self, key: str) -> bytes | None:
		status, body = self._request("GET", key)
		if status == 404 and b"NoSuchKey" in body:
			return None
		if status // 100 != 2:
			raise self._fail(f"reading {key}", status, body)
		return body

	def delete(self, key: str) -> None:
		status, body = self._request("DELETE", key)
		if status // 100 != 2 and status != 404:  # already gone is fine
			raise self._fail(f"deleting {key}", status, body)

	def check(self) -> None:
		"""The bucket exists and these keys may use it (HEAD bucket)."""
		status, body = self._request("HEAD")
		if status // 100 != 2:
			raise self._fail("checking the bucket", status, body)


def bucket(connector: str) -> Bucket:
	"""The bucket a connector of the system database names (its secret decrypted). A connector that is a database is refused."""
	from . import system as sy  # noqa: PLC0415
	sysdb = sy.from_env()
	kind = next((c["kind"] for c in sysdb.connectors() if c["name"] == connector), None)
	if kind is None:
		names = [c["name"] for c in sysdb.connectors() if c["kind"] == "s3"]
		raise TicketError(f"no bucket connector {connector!r} in the system database ({', '.join(names) or 'none yet'}): "
		                  "python -m unblockd.cli system add-connector NAME \"s3://ACCESS_KEY_ID@host/bucket\" --password-stdin")
	if kind != "s3":
		raise TicketError(f"connector {connector} is a {kind} database, not a bucket: attachments go to an s3:// connector")
	url = sysdb.connector_url(connector)
	b = _BUCKETS.get(url)
	if b is None:
		b = _BUCKETS[url] = Bucket(url)
	return b


# ---------- what the database connectors call ----------
def target(backend) -> tuple[str, Bucket] | None:
	"""(connector name, bucket) new attachments of this database board go to, None = the board's own database."""
	raw, _ = backend.read_config()
	name = ((raw or {}).get("attachments") or {}).get("s3")
	return (name, bucket(name)) if name else None


def stash(backend, tid: str, name: str, data: bytes) -> tuple[bytes, str | None]:
	"""Store a new attachment's bytes where the board says: (bytes for the database row, loc). In a bucket: (b"", "<connector>:<key>")."""
	t = target(backend)
	if t is None:
		return data, None
	cname, b = t
	key = b.key(backend.board, tid, name)
	b.put(key, data)
	return b"", f"{cname}:{key}"


def fetch(loc: str, what: str) -> bytes:
	cname, _, key = loc.partition(":")
	data = bucket(cname).get(key)
	if data is None:
		raise TicketError(f"{what} is listed, but its bytes are missing from connector {cname}'s bucket ({key})")
	return data


def discard(loc: str | None, strict: bool = False) -> None:
	"""Delete a bucket object a row pointed at. Not strict (a whole ticket or board going): a failure is reported, not raised."""
	if not loc:
		return
	cname, _, key = loc.partition(":")
	try:
		bucket(cname).delete(key)
	except TicketError as e:
		if strict:
			raise
		print(f"unblockd: left {key} in connector {cname}'s bucket: {e}", file=sys.stderr, flush=True)
