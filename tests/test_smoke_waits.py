"""UI-128: tests/ui_smoke.mjs must not ask waitForFunction to wait for a promise.

Playwright reads the promise itself as "true", so such a wait returns at once whatever the server says. Four waits did that:
"Close it" then read the ticket before the close was saved and failed only on a busy machine."""
import re
import unittest
from pathlib import Path

SMOKE = Path(__file__).with_name("ui_smoke.mjs")


def promise_waits(src: str) -> list[str]:
	"""The first line of each waitForFunction(...) call whose arguments hold a fetch, a then or an async function."""
	out = []
	for m in re.finditer(r"waitForFunction\(", src):
		depth, i = 1, m.end()
		while depth and i < len(src):
			if src[i] == "\\":  # an escaped bracket in a regex closes nothing
				i += 2
				continue
			depth += {"(": 1, ")": -1}.get(src[i], 0)
			i += 1
		if re.search(r"\bfetch\(|\.then\(|\basync\b", src[m.end():i]):
			out.append(src[m.start():i].splitlines()[0][:120])
	return out


class SmokeWaits(unittest.TestCase):
	def test_the_check_finds_a_promise_wait(self):
		bad = "await page.waitForFunction((i) => fetch('/t/' + i).then((r) => r.ok), id);"
		self.assertEqual(promise_waits(bad), [bad[len("await page."):-1]])
		self.assertEqual(len(promise_waits("p.waitForFunction(async () => (await x()).y)")), 1)
		self.assertEqual(promise_waits("p.waitForFunction((x) => a(x) === 1, v).then(() => true, () => false); fetch('/x')"), [])
		self.assertEqual(promise_waits(r"p.waitForFunction((x) => /a\(b/.test(x), v); fetch('/x')"), [])

	def test_the_smoke_has_none(self):
		src = SMOKE.read_text(encoding="utf-8")
		self.assertGreater(src.count("waitForFunction("), 100)  # still the file this rule is about
		self.assertEqual(promise_waits(src), [], "poll the server with until(page, what, fn, arg) instead")


if __name__ == "__main__":
	unittest.main()
