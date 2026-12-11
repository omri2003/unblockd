"""CORE-104: a folder board can keep its images in a bucket, and every ticket records its images (name, size, sha256, where),
so a checkout that lacks the bytes says where they are instead of showing a broken picture. Runs against tests/test_s3.py's fake S3."""
import base64
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from unblockd import media, s3, sql
from unblockd import system as sy
from unblockd.errors import NotFound, TicketError
from unblockd.store import Store
from tests.test_s3 import ACCESS, CRYPTO, SECRET, FakeS3, fake_server

GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAICRAEAOw==")


class _Two(unittest.TestCase):
	"""Two checkouts of one project (a and b: same tickets, each with its own runtime folder), like two PCs with their own clone and server."""
	def setUp(self):
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.addCleanup(tmp.cleanup)
		self.tmp = Path(tmp.name)
		self.a, self.b = self.tmp / "a" / "tickets", self.tmp / "b" / "tickets"
		self.a.mkdir(parents=True)
		(self.a / "unblockd.json").write_text(json.dumps({"id": "shop", "title": "Shop"}), encoding="utf-8")
		self.sa = Store(self.a)
		self.sa.create({"title": "cart"}, tid="UI-1")

	def pull(self):
		"""git pull in checkout b: the committed files only (tickets + config), never the runtime folder."""
		shutil.rmtree(self.b.parent, ignore_errors=True)
		self.b.mkdir(parents=True)
		for p in self.a.glob("*.json"):
			shutil.copy(p, self.b / p.name)
		return Store(self.b)


class RecordTest(_Two):
	def test_the_ticket_records_each_image_and_a_checkout_without_it_says_where(self):
		out = media.add(self.sa, "UI-1", GIF, by="w-1", filename="cart-light-1400.gif")
		rec = self.sa.get("UI-1")["images"]
		self.assertEqual(rec, [{"name": out["name"], "bytes": len(GIF), "sha256": out["sha256"], "where": "runtime"}])
		self.assertEqual(self.sa.get("UI-1")["rev"], 2)  # recorded in the ticket file: it travels with git
		sb = self.pull()
		li = media.listing(sb, "UI-1")["images"]
		self.assertEqual((li[0]["name"], li[0]["where"]), (out["name"], "runtime"))
		self.assertIn("the server that took the upload", li[0]["missing"])
		with self.assertRaisesRegex(NotFound, r"UI-1/cart-light-1400\.[0-9a-f]{16}\.gif is stored on the server that took the upload"):
			media.read(sb, "UI-1", "cart-light-1400")
		self.assertNotIn("missing", media.listing(self.sa, "UI-1")["images"][0])  # here it is
		self.assertEqual(media.read(self.sa, "UI-1", out["name"]), (GIF, "image/gif"))

	def test_old_images_without_a_record_still_list_and_delete_drops_the_record(self):
		self.sa.backend.media_put("UI-1", "old-shot.0123456789abcdef.gif", GIF)  # uploaded before tickets recorded images
		self.assertEqual([m["name"] for m in media.listing(self.sa, "UI-1")["images"]], ["old-shot.0123456789abcdef.gif"])
		out = media.add(self.sa, "UI-1", GIF, filename="new-shot.gif")
		media.remove(self.sa, "UI-1", out["name"])
		self.assertEqual(self.sa.get("UI-1")["images"], [])
		media.remove(self.sa, "UI-1", "old-shot")
		self.assertEqual(media.listing(self.sa, "UI-1")["images"], [])

	def test_before_and_after_share_a_label_and_the_second_warns(self):  # AI-74
		one = media.add(self.sa, "UI-1", GIF, filename="before/board-light-1400.gif")
		self.assertNotIn("warnings", one)
		other = base64.b64decode("R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw==")
		two = media.add(self.sa, "UI-1", other, filename="after/board-light-1400.gif")
		self.assertNotEqual(one["name"], two["name"])
		self.assertEqual(one["label"], two["label"])
		self.assertRegex(two["warnings"][0], r"2 images are labelled board-light-1400 now .*full name")
		self.assertTrue(media.add(self.sa, "UI-1", other, filename="board-light-1400.gif")["deduped"])  # the same bytes again: no new image
		self.sa.claim("w-1", tid="UI-1")
		with self.assertRaisesRegex(TicketError, "2 images labelled board-light-1400"):
			self.sa.complete("UI-1", "w-1", "x", evidence=[{"before": "board-light-1400", "after": "board-light-1400", "caption": "c"}])
		t = self.sa.complete("UI-1", "w-1", "x", evidence=[{"before": one["name"], "after": two["name"], "caption": "c"}])
		self.assertEqual(t["result"]["evidence"][0]["after"], two["name"])

	def test_images_can_be_read_not_written(self):
		for call in (lambda: self.sa.update("UI-1", {"images": []}), lambda: self.sa.create({"title": "x", "images": []}, tid="UI-2")):
			with self.assertRaisesRegex(TicketError, "images are recorded by attach_image / detach_image"):
				call()

	def test_settings(self):
		for bad in ({"bucket": "x"}, {"s3": "Bad Name"}, "cloud"):
			cfg = {"id": "shop", "title": "Shop", "media": bad}
			(self.a / "unblockd.json").write_text(json.dumps(cfg), encoding="utf-8")
			with self.assertRaisesRegex(TicketError, r'media must be "runtime".*\{"s3": "<connector>"\}'):
				Store(self.a).config


@unittest.skipUnless(CRYPTO, "the cryptography package stores the bucket's secret (pip install cryptography)")
class BucketTest(_Two):
	def setUp(self):
		super().setUp()
		self.addCleanup(sql.disconnect)
		env = mock.patch.dict(os.environ, {"UNBLOCKD_SYSTEM_DB": str(self.tmp / "system.db"), "UNBLOCKD_SYSTEM_DB_FILE": "",
		                                   "UNBLOCKD_SECRET_KEY": "k" * 40, "UNBLOCKD_SECRET_KEY_FILE": ""})
		env.start()
		self.addCleanup(env.stop)
		self.sys = sy.from_env()
		self.addCleanup(self.sys.close)
		s3._BUCKETS.clear()
		self.sys.add_connector("pics", f"s3+http://{ACCESS}:{SECRET.replace('/', '%2F').replace('+', '%2B')}@127.0.0.1:{fake_server(self)}/files/ub")

	def objects(self) -> dict:
		return {k: v for (b, k), v in FakeS3.objects.items() if b == "files"}

	def test_upload_on_one_checkout_see_it_from_another(self):
		self.assertEqual(self.sa.update_board({"media": {"s3": "pics"}})["changed"], ["media"])
		out = media.add(self.sa, "UI-1", GIF, filename="cart-light-1400.gif")
		self.assertEqual(self.objects(), {f"ub/shop/UI-1/media/{out['name']}": GIF})
		self.assertFalse((self.a / ".unblockd" / "media").exists())  # nothing on this machine
		self.assertEqual(self.sa.get("UI-1")["images"][0]["where"], "s3:pics")
		sb = self.pull()  # the other PC: its own clone and server, the same connector
		self.assertEqual(media.read(sb, "UI-1", "cart-light-1400"), (GIF, "image/gif"))
		self.assertNotIn("missing", media.listing(sb, "UI-1")["images"][0])
		self.assertEqual(media.add(self.sa, "UI-1", GIF, filename="cart-light-1400.gif").get("deduped"), True)  # same bytes, same label
		sb.claim("w-1", tid="UI-1")  # evidence pairs resolve names kept in the bucket
		two = media.add(sb, "UI-1", base64.b64decode("R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw=="), filename="cart-light-1400.gif")
		t = sb.complete("UI-1", "w-1", "cart", evidence=[{"before": out["name"], "after": two["name"], "caption": "cart"}])
		self.assertEqual(t["result"]["evidence"][0]["after"], two["name"])
		sb.delete("UI-1")  # its bucket objects go with it
		self.assertEqual(self.objects(), {})

	def test_detach_deletes_the_object_and_the_record(self):
		self.sa.update_board({"media": {"s3": "pics"}})
		out = media.add(self.sa, "UI-1", GIF, filename="cart.gif")
		media.remove(self.sa, "UI-1", out["name"])
		self.assertEqual((self.objects(), self.sa.get("UI-1")["images"]), ({}, []))

	def test_unknown_connector_is_refused_when_set(self):
		with self.assertRaisesRegex(TicketError, "no bucket connector 'nope'"):
			self.sa.update_board({"media": {"s3": "nope"}})


if __name__ == "__main__":
	unittest.main()
