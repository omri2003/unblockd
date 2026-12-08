"""Images on tickets (CORE-101): screenshots a worker uploads as review evidence (AI-72 pairs them as before / after).

Not attachments: attachments are text a worker reads (knowledge.attach, committed in tickets/files/<ID>/); images are evidence
a person looks at, ~6 per UI ticket, so they stay OUT of git by default:
- board setting `media`: "runtime" (default) = a folder board's <tickets>/.unblockd/media/<ID>/ (the runtime folder ignores
  itself in git); a database board's database, or its attachments bucket (CORE-35). "repo" (folder boards only) =
  tickets/media/<ID>/, committed with the tickets (small boards that want the evidence in history).
- The connector stores bytes (media_list / media_put / media_get / media_delete); every rule is here.

Rules:
- Type by magic bytes, never by name or a client's content type: PNG, JPEG, WebP, GIF. SVG is refused (it can carry script),
  and so is anything else.
- Caps: board settings image_max_mb (one upload, default 5) and ticket_media_mb (all images of one ticket, default 60).
- Name = <label>.<first 16 hex of the sha256 of the bytes UPLOADED>.<stored type> (`drawer-light-1400.3f2a5c0e9b1d7a64.webp`).
  The label is the upload's file name (owner, 2026-11-23: it says what the picture shows, <view>-<theme>-<width>, never
  before / after or the ticket id: those get a warning); the hash makes it unique, so the same BYTES under the same label again
  return the image already there (`deduped`), while different bytes under that label are a second image (the before and after
  of one view share a label: AI-74; the reply warns that the label is now shared, use the full names). Whatever takes an image (read, delete, AI-72 evidence pairs) takes the full name,
  or the label alone while only one image has it (`resolve`).
- Smaller files (owner, 2026-11-23): when Pillow is installed (extra `[images]`, in the Docker image) PNG and JPEG become WebP
  (quality 85) and anything wider than MAX_WIDTH px is scaled down; the original is kept when WebP would be bigger and nothing
  was scaled. Without Pillow files are kept exactly as uploaded. Re-encoding also drops EXIF (a phone photo's location).
- Served by web.py with its own content type, nosniff, a sandbox CSP and Content-Disposition inline (see Handler._image).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import re

from .errors import NotFound, TicketError

TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
LABEL_MAX = 60
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,59}\.[0-9a-f]{16}\.(png|jpg|webp|gif)$")  # <label>.<sha16>.<type>: path-safe by construction
REF_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,99}$")  # a reference: a stored name or a label (never a path: matched against stored names only)
MAX_WIDTH = 2000  # px: wider images are scaled down (Pillow only)
QUALITY = 85  # WebP quality: text in screenshots stays sharp
MAX_PIXELS = 50_000_000  # Pillow refuses to decode more (a "decompression bomb": a tiny file that unpacks to gigabytes)


def sniff(data: bytes) -> str | None:
	"""The image type from the file's first bytes: png | jpg | webp | gif, else None."""
	if data.startswith(b"\x89PNG\r\n\x1a\n"):
		return "png"
	if data.startswith(b"\xff\xd8\xff"):
		return "jpg"
	if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
		return "webp"
	if data[:6] in (b"GIF87a", b"GIF89a"):
		return "gif"
	return None


def _looks_svg(data: bytes) -> bool:
	head = data[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
	return head.startswith(b"<") and b"<svg" in head


def limits(store) -> tuple[int, int]:
	"""(largest upload, all images of one ticket) in bytes, from the board settings."""
	c = store.config
	return int(c["image_max_mb"] * 2**20), int(c["ticket_media_mb"] * 2**20)


def _repo(store) -> bool:
	return store.config.get("media") == "repo"


def where(store) -> str:
	"""Where NEW images go (board setting media): "runtime" | "repo" | "s3:<connector>" (CORE-104: a bucket, any board)."""
	m = store.config.get("media")
	return f"s3:{m['s3']}" if isinstance(m, dict) else m


def _board_key(store) -> str:
	"""The board's name in bucket keys: a database board's key, else the config id, else its project folder's name."""
	return getattr(store.backend, "board", None) or store.config.get("id") or store.dir.parent.name


def _key(store, w: str, tid: str, name: str):
	"""(bucket, object key) of an image in connector w's bucket: <prefix><board>/<ID>/media/<name>."""
	from . import s3  # noqa: PLC0415 (only boards that use a bucket load it)
	b = s3.bucket(w[3:])
	return b, b.key(_board_key(store), tid, f"media/{name}")  # the same keys a database board's attachments bucket uses


def where_text(store, tid: str, w: str) -> str:
	"""Where an image lives, in words, for "stored on <where>, not here"."""
	if w.startswith("s3:"):
		return f"the bucket of connector {w[3:]}"
	if w == "repo":
		return f"tickets/media/{tid}/ in a checkout that has not been pulled here"
	return "the server that took the upload"


def pillow():
	"""PIL.Image when Pillow is installed (extra [images]), else None."""
	try:
		from PIL import Image  # noqa: PLC0415 - optional
	except ImportError:
		return None
	return Image


def shrink(data: bytes, kind: str) -> tuple[bytes, str, bool]:
	"""(bytes, type, converted) to store. PNG / JPEG -> WebP, wider than MAX_WIDTH -> scaled down (a static WebP too); GIF and
	animated images as they are. Without Pillow: as uploaded. A file Pillow can't read is refused (it would not display)."""
	Image = pillow()
	if Image is None or kind == "gif":
		return data, kind, False
	Image.MAX_IMAGE_PIXELS = MAX_PIXELS
	try:
		with Image.open(io.BytesIO(data)) as im:
			if getattr(im, "is_animated", False):
				return data, kind, False
			wide = im.width > MAX_WIDTH
			if kind == "webp" and not wide:
				return data, kind, False
			im.load()
			out = im
			if out.mode not in ("RGB", "RGBA"):
				out = out.convert("RGBA" if "A" in out.mode or "transparency" in out.info else "RGB")
			if wide:
				out = out.resize((MAX_WIDTH, max(1, round(im.height * MAX_WIDTH / im.width))), Image.LANCZOS)
			buf = io.BytesIO()
			out.save(buf, "WEBP", quality=QUALITY, method=4)
	except Image.DecompressionBombError:
		raise TicketError(f"the image has more than {MAX_PIXELS // 1_000_000} million pixels: crop or scale it down first") from None
	except (OSError, ValueError, SyntaxError) as e:  # what Pillow raises for a broken file
		raise TicketError(f"the file starts like a {kind.upper()} but can't be read as one ({e}): upload the image again") from None
	webp = buf.getvalue()
	if not wide and len(webp) >= len(data):
		return data, kind, False  # a tiny PNG can come out bigger as WebP
	return webp, "webp", True


def decode(b64) -> bytes:
	"""Base64 text (MCP, REST JSON) to bytes; a data: URL prefix is allowed."""
	if not isinstance(b64, str) or not b64.strip():
		raise TicketError("data must be the image as base64 text")
	b64 = b64.strip()
	if b64.startswith("data:"):
		b64 = b64.partition(",")[2]
	try:
		return base64.b64decode(b64, validate=True)
	except (binascii.Error, ValueError):
		raise TicketError("data is not valid base64: send the file's bytes base64-encoded (no line breaks)") from None


def label_of(filename: str | None) -> str:
	"""The label an upload keeps: its file name without the extension, lowercased, runs of other characters as "-", at most
	LABEL_MAX ("Drawer light 1400.PNG" -> drawer-light-1400). No name = "image"."""
	stem = re.sub(r"\.(png|jpe?g|webp|gif|svg)$", "", str(filename or "").replace("\\", "/").rsplit("/", 1)[-1], flags=re.I)
	lab = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")[:LABEL_MAX].strip("-")
	return lab or "image"


def _label_warnings(tid: str, lab: str) -> list[str]:
	"""Owner convention 2026-11-23: a name says what the picture shows (<view>-<theme>-<width>), never before / after or the
	ticket id (the evidence pair says which is which; the ticket is already known)."""
	bad = sorted(set(lab.split("-")) & {"before", "after"}) + ([tid] if tid.lower() in lab else [])
	if not bad:
		return []
	return [f"name the image by what it shows, like drawer-light-1400.png (<view>-<theme>-<width>), not by {', '.join(bad)}: "
	        "the evidence pair says which is before and which is after"]


def label(name: str) -> str:
	return name.split(".", 1)[0]


def _stored(store, tid: str, raw: dict | None = None) -> list[dict]:
	"""Every image of tid: [{name, bytes, where, here}]. The ticket's `images` record (committed with it, CORE-104) names each
	upload and where it went; images on this server's own storage that the record lacks (uploaded before the record existed) are
	added. here = this server can read it (a bucket counts as here; a runtime / repo file only when it is on this machine)."""
	rec = [i for i in ((raw if raw is not None else store._fresh(tid)).get("images") or []) if NAME_RE.match(i.get("name", ""))]
	ws = ("runtime", "repo") if store.dir is not None else ("runtime",)
	local = {w: {m["name"]: m["bytes"] for m in store.backend.media_list(tid, repo=w == "repo")} for w in ws}
	out, seen = [], set()
	for i in rec:
		w = i.get("where") or "runtime"
		here = w.startswith("s3:") or i["name"] in local.get(w, {})
		out.append({"name": i["name"], "bytes": i.get("bytes", 0), "where": w, "here": here})
		seen.add(i["name"])
	for w, ms in local.items():
		for n, size in ms.items():
			if n not in seen and NAME_RE.match(n):
				out.append({"name": n, "bytes": size, "where": w, "here": True})
				seen.add(n)
	return out


def resolve(store, tid: str, ref, have: list[dict] | None = None) -> str:
	"""The stored name an image reference means: the stored name itself (drawer-light-1400.3f2a5c0e9b1d7a64.webp) or its label,
	with or without an extension (drawer-light-1400, drawer-light-1400.png). A label two images share is refused (say which)."""
	if not isinstance(ref, str) or not REF_RE.match(ref.strip().lower()):
		raise TicketError(f"bad image name {ref!r}: use the name list_images shows (like drawer-light-1400.3f2a5c0e9b1d7a64.webp) or its label (drawer-light-1400)")
	ref = ref.strip().lower()
	names = [m["name"] for m in (have if have is not None else _stored(store, tid))]
	if ref in names:
		return ref
	lab = re.sub(r"\.(png|jpe?g|webp|gif)$", "", ref)
	hits = [n for n in names if label(n) == lab]
	if len(hits) == 1:
		return hits[0]
	if hits:
		raise TicketError(f"{tid} has {len(hits)} images labelled {lab}: {', '.join(hits)}. Name one by its full name")
	raise NotFound(f"{tid} has no image {ref}" + (f"; its images: {', '.join(sorted({label(n) for n in names}))}" if names else " (it has none: attach_image first)"))


def add(store, tid: str, data: bytes, by: str | None = None, filename: str | None = None) -> dict:
	"""Store an image on a ticket. Returns {name, label, type, bytes, path, sha256, uploaded: {type, bytes}, converted, deduped?,
	warnings?}. name = <label>.<sha256[:16] of the uploaded bytes>.<stored type>; the same bytes under the same label again = the
	image already there; other bytes under a label another image has = a second image plus a warning to use full names (AI-74)."""
	tid = store._valid(tid)
	if not isinstance(data, (bytes, bytearray)) or not data:
		raise TicketError("no image: send the file's bytes")
	data = bytes(data)
	one, per_ticket = limits(store)
	shown = filename or "the image"
	if len(data) > one:
		raise TicketError(f"{shown} is {len(data) / 2**20:.1f} MB; this board takes images up to {store.config['image_max_mb']:g} MB "
		                  "(board setting image_max_mb): scale it down, crop it, or save it as WebP / JPEG")
	kind = sniff(data)
	if kind is None:
		if _looks_svg(data):
			raise TicketError(f"{shown} is an SVG, which can carry script: export it as PNG or WebP")
		raise TicketError(f"{shown} is not a PNG, JPEG, WebP or GIF (checked by its first bytes, not its name): save it as one of those")
	store.get(tid)  # must exist (NotFound)
	sha = hashlib.sha256(data).hexdigest()
	lab = label_of(filename)
	warn = _label_warnings(tid, lab)
	repo = _repo(store)
	key = f"{lab}.{sha[:16]}."
	same = next((m for m in _stored(store, tid) if m["name"].startswith(key) and m["here"]), None)
	if same:
		return _info(tid, same["name"], same["bytes"], sha, kind, len(data), converted=False, deduped=True, warnings=warn)
	stored, skind, converted = shrink(data, kind)
	name = key + skind
	w = where(store)

	def run():
		raw = store._fresh(tid)
		now = _stored(store, tid, raw)  # again under the lock: two uploads at once count each other
		hit = next((m for m in now if m["name"] == name and m["here"]), None)
		if hit:
			return _info(tid, name, hit["bytes"], sha, kind, len(data), converted=converted, deduped=True, warnings=warn)
		used = sum(m["bytes"] for m in now if m["name"] != name)
		if used + len(stored) > per_ticket:
			raise TicketError(f"{tid} already has {used / 2**20:.1f} MB of images and this one is {len(stored) / 2**20:.1f} MB; a ticket holds "
			                  f"{store.config['ticket_media_mb']:g} MB (board setting ticket_media_mb): delete old ones (detach_image) first")
		if w.startswith("s3:"):
			b, k = _key(store, w, tid, name)
			b.put(k, stored)  # first: a failed upload records nothing
		else:
			store.backend.media_put(tid, name, stored, repo=repo)
		raw["images"] = [i for i in raw.get("images") or [] if i.get("name") != name] + [{"name": name, "bytes": len(stored), "sha256": sha, "where": w}]
		store._write(raw)  # the record travels with the ticket (git, migrate): another checkout knows the image and where it is (CORE-104)
		store._log("image", tid, by or None, f"add {name}")
		if twins := [m["name"] for m in now if label(m["name"]) == lab and m["name"] != name]:  # AI-74: expected for a before / after pair
			warn.append(f"{len(twins) + 1} images are labelled {lab} now ({', '.join(twins + [name])}): that is fine for the before and after of one "
			            "view; name each by its full name (the `name` each attach returns) in evidence, since the label alone no longer says which")
		if by:
			store._keepalive(tid, by)  # an upload is work on the claim, like a note
		return _info(tid, name, len(stored), sha, kind, len(data), converted=converted, warnings=warn)
	return store._locked(run)


def _info(tid, name, size, sha, kind, uploaded, converted, deduped=False, warnings=()) -> dict:
	out = {"name": name, "label": label(name), "type": TYPES[name.rsplit(".", 1)[1]], "bytes": size, "path": path(tid, name),
	       "sha256": sha, "uploaded": {"type": TYPES[kind], "bytes": uploaded}, "converted": converted}
	if deduped:
		out["deduped"] = True
	if warnings:
		out["warnings"] = list(warnings)
	return out


def path(tid: str, name: str) -> str:
	"""Where the board serves it: GET /api/b/<board>/<path> (the default board: /api/<path>)."""
	return f"tickets/{tid}/media/{name}"


def listing(store, tid: str) -> dict:
	"""{ticket, images: [{name, label, type, bytes, path, where, missing?}], bytes, limit_bytes}. missing = where it is, in words,
	for an image the ticket records but this server can't read (another machine's runtime folder, a checkout not pulled yet)."""
	store.get(tid)
	ms = _stored(store, store._valid(tid))
	return {"ticket": tid, "images": [{"name": m["name"], "label": label(m["name"]), "type": TYPES[m["name"].rsplit(".", 1)[1]],
	                                   "bytes": m["bytes"], "path": path(tid, m["name"]), "where": m["where"],
	                                   **({} if m["here"] else {"missing": where_text(store, tid, m["where"])})} for m in ms],
	        "bytes": sum(m["bytes"] for m in ms), "limit_bytes": limits(store)[1]}


def read(store, tid: str, ref: str) -> tuple[bytes, str]:
	"""(bytes, content type) of an image by name or label. The type comes from the bytes again, so a file swapped on disk is
	never served as something else."""
	tid = store._valid(tid)
	have = _stored(store, tid)
	name = resolve(store, tid, ref, have=have)
	m = next(x for x in have if x["name"] == name)
	if m["where"].startswith("s3:"):
		b, k = _key(store, m["where"], tid, name)
		data = b.get(k)
	else:
		data = store.backend.media_get(tid, name, repo=m["where"] == "repo") if m["here"] else None
	if data is None:
		raise NotFound(f"{tid}/{name} is stored on {where_text(store, tid, m['where'])}, not here"
		               + (' (its runtime folder: board setting media: {"s3": "<connector>"} shares images between machines)' if m["where"] == "runtime" else ""))
	kind = sniff(data)
	if kind is None:
		raise TicketError(f"{tid}/{name} is not an image any more (changed on disk?): delete it and upload it again")
	return data, TYPES[kind]


def remove(store, tid: str, ref: str, by: str | None = None) -> dict:
	tid = store._valid(tid)

	def run():
		raw = store._fresh(tid)
		have = _stored(store, tid, raw)
		name = resolve(store, tid, ref, have=have)
		pairs = (raw.get("result") or {}).get("evidence") or []
		if any(name in (p.get("before"), p.get("after")) for p in pairs):  # AI-72: the reviewer would see a broken pair
			raise TicketError(f"{name} is evidence in {tid}'s result (a before / after pair): it stays while the result does")
		m = next(x for x in have if x["name"] == name)
		if m["where"].startswith("s3:"):
			b, k = _key(store, m["where"], tid, name)
			b.delete(k)
		elif m["here"]:
			store.backend.media_delete(tid, name, repo=m["where"] == "repo")
		if any(i.get("name") == name for i in raw.get("images") or []):
			raw["images"] = [i for i in raw["images"] if i.get("name") != name]
			store._write(raw)
		store._log("image", tid, by or None, f"delete {name}")
		return {"name": name, "removed": True}
	return store._locked(run)


def forget(store, tid: str, t: dict) -> None:
	"""A ticket was deleted: drop the images it recorded in a bucket (best effort, like a database board's attachments: a bucket
	that refuses leaves the object and says so)."""
	from . import s3  # noqa: PLC0415
	for i in t.get("images") or []:
		w = str(i.get("where") or "")
		if w.startswith("s3:") and NAME_RE.match(str(i.get("name", ""))):
			try:
				b, k = _key(store, w, tid, i["name"])
			except TicketError as e:
				print(f"unblockd: left {tid}/{i['name']} in connector {w[3:]}'s bucket: {e}", file=s3.sys.stderr, flush=True)
				continue
			s3.discard(f"{w[3:]}:{k}")
