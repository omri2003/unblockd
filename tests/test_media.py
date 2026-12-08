"""Images on tickets (CORE-101): type by magic bytes, SVG and over-cap uploads refused, out of git by default, content-addressed
names, WebP conversion when Pillow is installed (kept as uploaded without it), served with safe headers, every front door."""
import base64
import contextlib
import http.client
import io
import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.request
import zlib
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from unblockd import cli, media
from unblockd.boards import Boards
from unblockd.store import NotFound, Store, TicketError

try:
	from PIL import Image
except ImportError:  # the [images] extra is optional
	Image = None


def png(w=4, h=3, rgb=(200, 30, 30)) -> bytes:
	"""A real PNG, stdlib only (no Pillow needed to make test images)."""
	raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
	def chunk(kind, data):
		return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
	return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
SVG = b'<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
NO_PIL = mock.patch.object(media, "pillow", lambda: None)


def board(root: Path, cfg: dict | None = None) -> Path:
	d = root / "proj" / "tickets"
	d.mkdir(parents=True)
	(d / "unblockd.json").write_text(json.dumps({"title": "P", **(cfg or {})}), encoding="utf-8")
	return d


class MediaStoreTest(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.addCleanup(tmp.cleanup)
		self.d = board(Path(tmp.name))
		self.s = Store(self.d)
		self.s.create({"title": "screens"}, prefix="UI")

	def test_types_come_from_the_bytes(self):
		self.assertEqual(media.sniff(png()), "png")
		self.assertEqual(media.sniff(b"\xff\xd8\xff\xe0rest"), "jpg")
		self.assertEqual(media.sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 "), "webp")
		self.assertEqual(media.sniff(GIF), "gif")
		self.assertIsNone(media.sniff(b"<html>"))
		self.assertIsNone(media.sniff(b"RIFF\x00\x00\x00\x00WAVE"))

	def test_svg_and_other_files_are_refused_with_how_to_fix(self):
		with self.assertRaisesRegex(TicketError, r"^logo\.svg is an SVG, which can carry script: export it as PNG or WebP$"):
			media.add(self.s, "UI-1", SVG, filename="logo.svg")
		with self.assertRaisesRegex(TicketError, r"shot\.png is not a PNG, JPEG, WebP or GIF \(checked by its first bytes, not its name\)"):
			media.add(self.s, "UI-1", b"<html><script>x</script></html>", filename="shot.png")  # the name lies
		with self.assertRaisesRegex(TicketError, "no image"):
			media.add(self.s, "UI-1", b"")
		self.assertEqual(media.listing(self.s, "UI-1")["images"], [])

	def test_caps_are_board_settings(self):
		self.s.update_board({"image_max_mb": 0.0001})  # ~104 bytes
		big = png() + bytes(200)
		with self.assertRaisesRegex(TicketError, r"this board takes images up to 0\.0001 MB \(board setting image_max_mb\): scale it down"):
			media.add(self.s, "UI-1", big)
		self.s.update_board({"image_max_mb": 5, "ticket_media_mb": 0.0002})  # ~209 bytes for the whole ticket
		with NO_PIL:
			media.add(self.s, "UI-1", png(2, 2))
			with self.assertRaisesRegex(TicketError, r"UI-1 already has 0\.0 MB of images .* a ticket holds 0\.0002 MB \(board setting ticket_media_mb\): delete old ones"):
				media.add(self.s, "UI-1", png(3, 3, (1, 2, 3)) + bytes(200))
		for bad in ({"image_max_mb": 0}, {"image_max_mb": 16}, {"ticket_media_mb": "60"}, {"media": "git"}):
			with self.assertRaises(TicketError):
				self.s.update_board(bad)

	def test_without_pillow_files_are_kept_as_uploaded_and_out_of_git(self):
		data = png()
		with NO_PIL:
			out = media.add(self.s, "UI-1", data, by="frontend-1", filename="drawer-light-1400.png")
		sha = __import__("hashlib").sha256(data).hexdigest()
		self.assertEqual((out["name"], out["type"], out["bytes"], out["converted"]), ("drawer-light-1400." + sha[:16] + ".png", "image/png", len(data), False))
		self.assertEqual((out["label"], out.get("warnings")), ("drawer-light-1400", None))
		self.assertEqual(out["path"], f"tickets/UI-1/media/{out['name']}")
		where = self.d / ".unblockd" / "media" / "UI-1" / out["name"]
		self.assertEqual(where.read_bytes(), data)
		self.assertEqual((self.d / ".unblockd" / ".gitignore").read_text().strip(), "*")  # the runtime folder ignores itself
		self.assertFalse((self.d / "media").exists())
		self.assertEqual(self.s.get("UI-1")["files"], [])  # not an attachment: never inlined into a worker's context
		again = media.add(self.s, "UI-1", data, filename="drawer-light-1400.png")  # same bytes, same label: the image already there (before any conversion)
		self.assertEqual((again["name"], again.get("deduped")), (out["name"], True))
		self.assertEqual(media.read(self.s, "UI-1", out["name"]), (data, "image/png"))
		self.assertEqual([e["note"] for e in self.s.activity("UI-1") if e["event"] == "image"], [f"add {out['name']}"])

	def test_media_repo_keeps_them_in_the_tickets_folder(self):
		self.s.update_board({"media": "repo"})
		with NO_PIL:
			out = media.add(self.s, "UI-1", GIF)
		self.assertEqual((self.d / "media" / "UI-1" / out["name"]).read_bytes(), GIF)
		self.assertEqual(media.listing(self.s, "UI-1")["images"][0]["type"], "image/gif")

	@unittest.skipUnless(Image, "Pillow not installed (extra [images])")
	def test_pillow_stores_webp_and_scales_wide_images_down(self):
		buf = io.BytesIO()
		Image.new("RGB", (2400, 600), (10, 120, 200)).save(buf, "PNG")
		data = buf.getvalue()
		out = media.add(self.s, "UI-1", data)
		sha = __import__("hashlib").sha256(data).hexdigest()
		self.assertEqual((out["name"], out["type"], out["converted"], out["uploaded"]["type"]), ("image." + sha[:16] + ".webp", "image/webp", True, "image/png"))
		stored, ctype = media.read(self.s, "UI-1", out["name"])
		self.assertEqual(ctype, "image/webp")
		with Image.open(io.BytesIO(stored)) as im:
			self.assertEqual(im.size, (2000, 500))
		self.assertEqual(media.add(self.s, "UI-1", data)["deduped"], True)  # the ORIGINAL's hash names it: no second conversion
		self.assertEqual(len(media.listing(self.s, "UI-1")["images"]), 1)

	@unittest.skipUnless(Image, "Pillow not installed (extra [images])")
	def test_pillow_refuses_a_broken_file_and_leaves_gif_alone(self):
		self.assertEqual(media.add(self.s, "UI-1", GIF)["converted"], False)
		broken = png()[:40]  # a PNG header with its data cut off
		with self.assertRaisesRegex(TicketError, "starts like a PNG but can't be read as one"):
			media.add(self.s, "UI-1", broken)

	def test_names_are_checked_and_delete_goes_with_the_ticket(self):
		with NO_PIL:
			out = media.add(self.s, "UI-1", png())
		for bad in ("../unblockd.json", "a/b.png", "..", "", None, "x" * 101):
			with self.assertRaisesRegex(TicketError, "bad image name"):
				media.read(self.s, "UI-1", bad)
		with self.assertRaisesRegex(NotFound, "UI-1 has no image x.svg; its images: image"):
			media.read(self.s, "UI-1", "x.svg")
		self.assertEqual(media.read(self.s, "UI-1", out["name"].upper())[1], "image/png")  # names are lowercase: a shouted one still means it
		with self.assertRaisesRegex(TicketError, "bad ticket id"):
			media.listing(self.s, "../x")
		with self.assertRaises(NotFound):
			media.add(self.s, "UI-9", png())
		self.s.delete("UI-1")
		self.assertFalse((self.d / ".unblockd" / "media" / "UI-1").exists())

	def test_labels_name_what_the_picture_shows(self):
		self.assertEqual(media.label_of("shots/Drawer Light 1400.PNG"), "drawer-light-1400")
		self.assertEqual(media.label_of(r"C:\x\board_dark_390.webp"), "board-dark-390")
		self.assertEqual((media.label_of(None), media.label_of("...png")), ("image", "image"))
		with NO_PIL:
			a = media.add(self.s, "UI-1", png(), filename="drawer-light-1400.png")
			b = media.add(self.s, "UI-1", png(2, 2), filename="drawer-light-1400.png")  # the same view after the change: same label
			c = media.add(self.s, "UI-1", png(3, 3), filename="board-dark-390.png")
			warned = media.add(self.s, "UI-1", png(5, 5), filename="UI-1-after.png")
		self.assertNotEqual(a["name"], b["name"])
		self.assertEqual(media.resolve(self.s, "UI-1", "board-dark-390"), c["name"])
		self.assertEqual(media.resolve(self.s, "UI-1", "board-dark-390.png"), c["name"])  # the upload's own name works too
		self.assertEqual(media.resolve(self.s, "UI-1", b["name"]), b["name"])
		with self.assertRaisesRegex(TicketError, r"UI-1 has 2 images labelled drawer-light-1400: .*\. Name one by its full name"):
			media.resolve(self.s, "UI-1", "drawer-light-1400")
		self.assertIn("not by after, UI-1", warned["warnings"][0])
		self.assertEqual(sorted(i["label"] for i in media.listing(self.s, "UI-1")["images"]), ["board-dark-390", "drawer-light-1400", "drawer-light-1400", "ui-1-after"])

	def test_remove(self):
		with NO_PIL:
			out = media.add(self.s, "UI-1", png())
		self.assertEqual(media.remove(self.s, "UI-1", out["name"], by="Omri"), {"name": out["name"], "removed": True})
		with self.assertRaises(NotFound):
			media.remove(self.s, "UI-1", out["name"])
		self.assertEqual(media.listing(self.s, "UI-1")["bytes"], 0)

	def test_a_file_swapped_on_disk_is_not_served(self):
		with NO_PIL:
			out = media.add(self.s, "UI-1", png())
		(self.d / ".unblockd" / "media" / "UI-1" / out["name"]).write_bytes(b"<script>alert(1)</script>")
		with self.assertRaisesRegex(TicketError, "is not an image any more"):
			media.read(self.s, "UI-1", out["name"])

	def test_sqlite_board_keeps_images_in_the_database_apart_from_attachments(self):
		from unblockd import knowledge as kn, sql
		self.addCleanup(sql.disconnect)
		s = Store("sqlite:///" + (self.d.parent / "b.db").as_posix() + "#pay")
		s.create({"title": "t"}, prefix="PAY")
		kn.attach(s, "PAY-1", "log.txt", "text")
		with NO_PIL:
			out = media.add(s, "PAY-1", png())
		self.assertEqual(s.get("PAY-1")["files"], ["log.txt"])  # images never show as attachments
		self.assertEqual(kn.list_files(s, "PAY-1"), [{"name": "log.txt", "bytes": 4}])
		self.assertEqual(media.read(s, "PAY-1", out["name"]), (png(), "image/png"))
		self.assertEqual([i["name"] for i in media.listing(s, "PAY-1")["images"]], [out["name"]])
		with self.assertRaisesRegex(TicketError, 'media: "repo" is for folder boards'):
			s.update_board({"media": "repo"})
		s.delete("PAY-1")
		self.assertIsNone(s.backend.media_get("PAY-1", out["name"]))


class MediaFrontDoorTest(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.addCleanup(tmp.cleanup)
		self.root = Path(tmp.name)
		self.d = board(self.root)
		Store(self.d).create({"title": "screens"}, prefix="UI")
		from unblockd import web
		self.web = web
		old = web.BOARDS
		web.BOARDS = Boards([str(self.root)])
		self.addCleanup(lambda: setattr(web, "BOARDS", old))
		self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()
		self.addCleanup(self.srv.server_close)
		self.addCleanup(self.srv.shutdown)
		self.base = f"http://127.0.0.1:{self.srv.server_port}/api/b/proj"
		NO_PIL.start()
		self.addCleanup(NO_PIL.stop)

	def raw(self, method, path, body=b"", headers=None):
		c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port)
		c.request(method, "/api/b/proj" + path, body=body, headers=headers or {})
		r = c.getresponse()
		return r.status, r.read(), r

	def jcall(self, method, path, body=None):
		code, out, _ = self.raw(method, path, json.dumps(body).encode() if body is not None else b"", {"Content-Type": "application/json"})
		return code, json.loads(out)

	def test_rest_upload_list_fetch_delete_and_served_headers(self):
		code, out = self.jcall("POST", "/tickets/UI-1/media", {"data": base64.b64encode(png()).decode(), "name": "before.png", "by": "frontend-1"})
		self.assertEqual((code, out["type"]), (201, "image/png"))
		code, lst = self.jcall("GET", "/tickets/UI-1/media")
		self.assertEqual([i["name"] for i in lst["images"]], [out["name"]])
		code, body, r = self.raw("GET", "/tickets/UI-1/media/" + out["name"])
		self.assertEqual((code, body), (200, png()))
		self.assertEqual(r.getheader("Content-Type"), "image/png")
		self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")
		self.assertIn("sandbox", r.getheader("Content-Security-Policy"))
		self.assertIn("default-src 'none'", r.getheader("Content-Security-Policy"))
		self.assertTrue(r.getheader("Content-Disposition").startswith("inline"))
		self.assertEqual(self.raw("GET", "/tickets/UI-1/media/" + out["name"], headers={"If-None-Match": r.getheader("ETag")})[0], 304)
		# raw body with the image's own type (not a CORS-simple type, so a page elsewhere can't send it without a preflight)
		code, body, _ = self.raw("POST", "/tickets/UI-1/media?by=frontend-1&name=gif.gif", GIF, {"Content-Type": "image/gif"})
		self.assertEqual((code, json.loads(body)["type"]), (201, "image/gif"))
		code, body, _ = self.raw("POST", "/tickets/UI-1/media", GIF, {"Content-Type": "text/plain"})
		self.assertEqual(code, 415)
		host = f"127.0.0.1:{self.srv.server_port}"
		self.assertEqual(self.raw("POST", "/tickets/UI-1/media", GIF, {"Content-Type": "image/gif", "Origin": "http://evil.example"})[0], 403)
		code, body, _ = self.raw("POST", "/tickets/UI-1/media", SVG, {"Content-Type": "image/png", "Origin": "http://" + host})
		self.assertEqual((code, json.loads(body)["error"]), (400, "the image is an SVG, which can carry script: export it as PNG or WebP"))
		self.assertEqual(self.raw("POST", "/tickets/UI-1/media", b"x" * (5 * 2**20 + 1), {"Content-Type": "image/png"})[0], 400)
		self.assertEqual(self.jcall("DELETE", "/tickets/UI-1/media/" + out["name"])[0], 200)
		self.assertEqual(self.raw("GET", "/tickets/UI-1/media/" + out["name"])[0], 404)
		self.assertEqual(self.raw("GET", "/tickets/UI-1/media/..%2Funblockd.json")[0], 400)

	def test_cli_local_and_remote(self):
		f = self.root / "after.png"
		f.write_bytes(png())
		def run(*argv):
			buf = io.StringIO()
			with contextlib.redirect_stdout(buf):
				code = cli.main(["--dir", str(self.d), *argv])
			return code, json.loads(buf.getvalue())
		code, out = run("attach-image", "UI-1", str(f), "--by", "frontend-1")
		self.assertEqual((code, out["type"]), (0, "image/png"))
		self.assertEqual(run("images", "UI-1")[1]["images"][0]["name"], out["name"])
		dst = self.root / "copy.png"
		self.assertEqual(run("image", "UI-1", out["name"], "--out", str(dst))[1]["bytes"], len(png()))
		self.assertEqual(dst.read_bytes(), png())
		self.assertEqual(run("detach-image", "UI-1", "after")[1]["removed"], True)  # by its label
		with mock.patch.dict(os.environ, {"UNBLOCKD_URL": f"http://127.0.0.1:{self.srv.server_port}", "UNBLOCKD_BOARD": "proj", "UNBLOCKD_TOKEN": ""}):
			code, out = run("attach-image", "UI-1", str(f))
			self.assertEqual((code, out["type"]), (0, "image/png"))
			self.assertEqual(run("images", "UI-1")[1]["images"][0]["name"], out["name"])
			self.assertEqual(run("image", "UI-1", out["name"], "--out", str(dst))[1]["bytes"], len(png()))
			self.assertEqual(dst.read_bytes(), png())
			self.assertEqual(run("detach-image", "UI-1", out["name"])[1]["removed"], True)
			svg = self.root / "x.svg"
			svg.write_bytes(SVG)
			code, err = run("attach-image", "UI-1", str(svg))
			self.assertEqual((code, err["code"]), (1, "refused"))
			self.assertIn("SVG", err["error"])


	def test_mcp_tools(self):
		try:
			from unblockd import mcp_server as m
		except ImportError:
			self.skipTest("the mcp package is not installed")
		self.addCleanup(setattr, m, "BOARDS", m.BOARDS)
		m.BOARDS = self.web.BOARDS
		out = m.attach_image("UI-1", base64.b64encode(png()).decode(), name="after.png", agent="frontend-1", board="proj")
		self.assertEqual(m.list_images("UI-1", board="proj")["images"][0]["name"], out["name"])
		got = m.get_image("UI-1", out["name"], board="proj")
		self.assertEqual((got["type"], base64.b64decode(got["data"])), ("image/png", png()))
		self.assertEqual(m.detach_image("UI-1", out["name"], agent="frontend-1", board="proj")["removed"], True)
		with self.assertRaisesRegex(Exception, "SVG"):
			m.attach_image("UI-1", base64.b64encode(SVG).decode(), board="proj")
		with self.assertRaisesRegex(Exception, "not valid base64"):
			m.attach_image("UI-1", "%%%", board="proj")

if __name__ == "__main__":
	unittest.main()
