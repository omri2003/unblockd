"""GitLab merge requests in the PR sync, against a fake GitLab API (no network)."""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from unblockd import github, gitlab
from unblockd.boards import Boards
from tests import test_github as gh

MRS: dict = {}  # iid -> {"mr": {...}, "jobs": [...]}
SEEN: list = []


class Fake(BaseHTTPRequestHandler):
	def do_GET(self):
		SEEN.append((self.path, self.headers.get("PRIVATE-TOKEN")))
		parts = self.path.split("?")[0].split("/")  # '', api, v4, projects, <id>, merge_requests, N | pipelines, P, jobs
		try:
			if parts[5] == "merge_requests":
				body = MRS[int(parts[6])]["mr"]
			else:
				body = MRS[int(parts[6]) - 100]["jobs"]
			code = 200
		except (KeyError, IndexError):
			code, body = 404, {"message": "404 Not Found"}
		data = json.dumps(body).encode()
		self.send_response(code)
		self.send_header("Content-Length", str(len(data)))
		self.end_headers()
		self.wfile.write(data)

	def log_message(self, *a):
		pass


def mr(n, state="opened", jobs=None):
	return {"mr": {"state": state, "title": f"MR {n}", "head_pipeline": {"id": 100 + n} if jobs is not None else None}, "jobs": jobs or []}


class GitlabTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.tdir = Path(self.tmp.name) / "game" / "tickets"
		self.tdir.mkdir(parents=True)
		(self.tdir / "unblockd.json").write_text(json.dumps({"title": "game"}), encoding="utf-8")
		self.boards = Boards([self.tmp.name])
		self.s = self.boards.get("game")
		self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()
		self.base = f"http://127.0.0.1:{self.srv.server_port}"
		self.sync = github.Syncer(self.boards, forges=[gitlab.GitLab("gltok", self.base)])
		MRS.clear()
		SEEN.clear()

	def tearDown(self):
		self.srv.shutdown()
		self.srv.server_close()
		self.tmp.cleanup()

	review = gh.GithubTest.review

	def url(self, n, proj="grp/sub/app"):
		return f"{self.base}/{proj}/-/merge_requests/{n}"

	def cache(self):
		return github.load(self.tdir / ".unblockd")

	def test_open_mr_caches_pipeline_jobs(self):
		MRS[1] = mr(1, jobs=[{"status": "success"}, {"status": "failed"}, {"status": "failed", "allow_failure": True},
		                     {"status": "running"}, {"status": "skipped"}, {"status": "manual"}, {"status": "canceled"}])
		self.review("BUG-1", self.url(1))
		self.sync.poll()
		c = self.cache()["BUG-1"]
		self.assertEqual((c["forge"], c["number"], c["state"], c["checks"]), ("gitlab", 1, "open", {"passed": 3, "failed": 2, "pending": 1}))
		self.assertEqual(SEEN[0], ("/api/v4/projects/grp%2Fsub%2Fapp/merge_requests/1", "gltok"))  # subgroups: one encoded id
		self.assertEqual(self.s.get("BUG-1")["status"], "review")

	def test_no_pipeline_means_no_checks(self):
		MRS[2] = mr(2)
		self.review("BUG-2", self.url(2))
		self.sync.poll()
		self.assertEqual(self.cache()["BUG-2"]["checks"], {"passed": 0, "failed": 0, "pending": 0})
		self.assertEqual(len(SEEN), 1)  # no jobs call without a pipeline

	def test_merged_mr_moves_ticket_to_done_signed_gitlab(self):
		MRS[3] = mr(3, "merged")
		self.review("BUG-3", self.url(3))
		self.sync.poll()
		t = self.s.get("BUG-3")
		self.assertEqual(t["status"], "done")
		self.assertEqual((t["notes"][-1]["by"], t["notes"][-1]["text"]), ("gitlab", "MR !3 merged — moved to done"))
		self.assertEqual(self.cache(), {})
		self.assertTrue(self.s.is_agent("gitlab", "BUG-3"))  # a service, not a person: its note never counts as a late note

	def test_closed_mr_notes_once(self):
		MRS[4] = mr(4, "closed")
		self.review("BUG-4", self.url(4))
		self.sync.poll()
		self.sync.poll()
		t = self.s.get("BUG-4")
		self.assertEqual(t["status"], "review")
		self.assertEqual(sum("MR !4 was closed without merging" in n["text"] for n in t["notes"]), 1)

	def test_token_only_goes_to_its_own_host(self):
		self.review("BUG-5", "https://gitlab.com/grp/app/-/merge_requests/5")  # another GitLab than the configured one
		self.review("BUG-6", f"{self.base}/grp/app/-/issues/6")
		self.review("BUG-7", f"{self.base}.evil.example/grp/app/-/merge_requests/7")
		self.sync.poll()
		self.assertEqual(SEEN, [])
		self.assertEqual(self.cache(), {})

	def test_github_and_gitlab_share_one_cache(self):
		ghsrv = ThreadingHTTPServer(("127.0.0.1", 0), gh.Fake)
		threading.Thread(target=ghsrv.serve_forever, daemon=True).start()
		try:
			gh.PRS.clear()
			gh.PRS[9] = gh.pr(9)
			MRS[8] = mr(8)
			sync = github.Syncer(self.boards, "ghtok", f"http://127.0.0.1:{ghsrv.server_port}", [gitlab.GitLab("gltok", self.base)])
			self.review("BUG-8", self.url(8))
			self.review("BUG-9", "https://github.com/o/r/pull/9")
			sync.poll()
			sync.poll()
			c = self.cache()
			self.assertEqual({k: (v["forge"], v["number"]) for k, v in c.items()}, {"BUG-8": ("gitlab", 8), "BUG-9": ("github", 9)})
		finally:
			ghsrv.shutdown()
			ghsrv.server_close()

	def test_start_reads_gitlab_env(self):
		with mock.patch.dict("os.environ", {"GITLAB_TOKEN": "t", "UNBLOCKD_GITLAB_URL": "https://git.example.com/"}, clear=True), \
				mock.patch("threading.Thread"):
			s = github.start(self.boards)
		self.assertEqual([(f.by, f.base) for f in s.forges], [("gitlab", "https://git.example.com")])
		with mock.patch.dict("os.environ", {}, clear=True):
			self.assertIsNone(github.start(self.boards))


if __name__ == "__main__":
	unittest.main()
