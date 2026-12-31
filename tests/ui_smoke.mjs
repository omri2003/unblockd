// UI smoke test: python server on a copy of example/, headless Chromium, 2 viewports x 2 themes.
// Local: NODE_PATH=$(npm root -g) node tests/ui_smoke.mjs   (CI: npm i --no-save playwright)
// PW_BROWSER=firefox|webkit runs it in that engine (needs `npx playwright install firefox webkit`; UI-25: not run yet, CI runs Chromium); PW_CHANNEL=msedge|chrome = an installed Chromium
import { createRequire } from 'node:module';
import { spawn, execFileSync } from 'node:child_process';
import { mkdtemp, cp, readFile, writeFile, readdir, rm, mkdir } from 'node:fs/promises';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';

const PW = createRequire(import.meta.url)('playwright'); // require, not import: ESM ignores NODE_PATH
const ENGINE = process.env.PW_BROWSER || 'chromium';
if (!['chromium', 'firefox', 'webkit'].includes(ENGINE)) { console.error('UI SMOKE FAIL: PW_BROWSER must be chromium, firefox or webkit, not ' + ENGINE); process.exit(1); }
const repo = join(dirname(fileURLToPath(import.meta.url)), '..');
// the board refetches when its tab becomes visible again: fire that instead of waiting for the 4 s poll, wait for the reply and a frame to render it
const backOnTab = async (page) => {
	await Promise.all([page.waitForResponse((r) => /\/tickets(\?|$)/.test(r.url())), page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))]);
	await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => setTimeout(r))));
};
// UI-103: a route that rewrites the real reply (r.fetch, then fulfill). unroute makes Playwright continue any request still inside the
// handler, whose fulfill then throws 'Route is already handled!' (a second fetch, e.g. a poll, overlapping the one the step waits for).
// stub() returns off(): it waits for the handlers in flight, then unroutes in the same tick, so none can start in between
const stub = async (page, url, fn) => {
	const live = new Set();
	const h = (r) => { const p = fn(r).catch((e) => { if (!/already handled|closed|cancel/i.test(e.message)) throw e; }); live.add(p); return p.finally(() => live.delete(p)); };
	await page.route(url, h);
	return async () => { while (live.size) await Promise.allSettled([...live]); await page.unroute(url, h); };
};
// the server's real answer for a route that rewrites it: asked without the page's ETag / snapshot headers (a 304 has no body to rewrite), and sent
// on without the ETag, which describes the real body: the page would later be told that the rewritten one is still current
const real = (r) => { const headers = { ...r.request().headers() }; delete headers['if-none-match']; delete headers['x-unblockd-snapshot']; return r.fetch({ headers }); };
const rewrite = (r, res, json) => { const headers = { ...res.headers() }; for (const k of ['etag', 'x-unblockd-snapshot', 'content-length', 'content-encoding']) delete headers[k]; return r.fulfill({ status: res.status(), headers, json }); };
// a gate: every request matching url waits until open() (UI-126: hold replies to force an order a slow machine produces by chance)
const gate = async (page, url) => {
	let open; const shut = new Promise((r) => { open = r; }); const g = { held: 0, done: 0 };
	const h = async (r) => { g.held++; await shut; await r.continue().catch(() => {}); await r.request().response().then((x) => x?.finished()).catch(() => {}); g.done++; }; // done = the body arrived
	await page.route(url, h);
	g.open = open;
	g.drained = async (what) => { const end = Date.now() + 10000; while (g.done < g.held) { if (Date.now() > end) ok(false, `${what}: ${g.held - g.done} held requests never answered`); await page.waitForTimeout(20); } };
	g.off = async () => { open(); await g.drained(String(url)); await page.unroute(url, h); };
	return g;
};
// UI-127: every page block collects browser errors through this one helper, so they all treat the same noise the same way.
// net::ERR_NO_BUFFER_SPACE (Windows WSAENOBUFS when many browsers share the machine) is the OS, not the app: a warning, never a failure.
// skip = a regex for console errors a block provokes on purpose (a 400 refusal, a stubbed 500)
const watchErrors = (page, errs, skip) => {
	page.on('pageerror', (e) => errs.push('pageerror: ' + e.message));
	page.on('console', (m) => { // a net:: error names no request, so add its URL
		if (m.type() !== 'error') return; const t = m.text() + (/^Failed to load/.test(m.text()) ? ' (' + m.location().url + ')' : '');
		if (/net::ERR_NO_BUFFER_SPACE/.test(t)) { console.warn('UI smoke: ignored, the OS ran out of socket buffers (not the app): ' + t); return; }
		if (/status of 404 .*\/api\/me\)$/.test(t)) return; // UI-131: a server without sign-in has no GET /api/me; the UI reads the 404 as sign-in off
		if (skip?.test(t)) return;
		errs.push('console.error: ' + t);
	});
};
const t0 = Date.now();
let server, browser, lastPage;
const die = async (msg) => { console.error('UI SMOKE FAIL: ' + msg); if (process.env.DEBUG && lastPage) { console.error(JSON.stringify(lastPage.viewportSize())); await lastPage.screenshot({ path: process.env.DEBUG + '/fail.png' }).catch(() => {}); } if (process.env.DEBUG && lastPage) console.error(await lastPage.evaluate(() => 'TOASTS: ' + document.getElementById('toasts').innerText + '\nPANEL: ' + document.getElementById('npanel').innerText.slice(0, 600)).catch(() => '')); await cleanup(); process.exit(1); };
const cleanup = async () => { server?.kill(); await browser?.close().catch(() => {}); };
const ok = (c, msg) => { if (!c) throw new Error(msg); };

try {
	// 1. temp copy of example/ + a claim and a split, so claimed cards and activity exist
	const root = await mkdtemp(join(tmpdir(), 'unblockd-ui-'));
	await cp(join(repo, 'example'), join(root, 'example'), { recursive: true });
	const cli = (...a) => execFileSync('python3', ['-m', 'unblockd.cli', '--dir', join(root, 'example/tickets'), ...a], { cwd: repo, stdio: 'pipe' });
	const cliB = (...a) => execFileSync('python3', ['-m', 'unblockd.cli', '--dir', join(root, 'zsecond/tickets'), ...a], { cwd: repo, stdio: 'pipe' }).toString();
	await cp(join(repo, 'example'), join(root, 'zsecond'), { recursive: true }); // second board: the title becomes a switcher
	// the committed example dates age (a doing ticket goes "stuck" after stale_days): restamp both copies to today so the run never depends on the date
	const today = new Date().toISOString().slice(0, 10);
	for (const b of ['example', 'zsecond']) for (const f of (await readdir(join(root, b, 'tickets'))).filter(n => /^[A-Z]+-\d+\.json$/.test(n))) {
		const p = join(root, b, 'tickets', f);
		await writeFile(p, JSON.stringify({ ...JSON.parse(await readFile(p, 'utf8')), created: today, updated: today }, null, 2));
	}
	{ // Docs view bands (UI-59): two tags send docs/sec.md, so the second band lists it as an "also sent" chip; a small budget makes big.md "too big"
		// UI-65: sec also lists the board's AGENT_POLICY.md (a chip marked "can go") and a long path (the chip shows it in full); api lists a section of the
		// board doc (a row marked "can go": the file part is compared); no open ticket has the tag "idle", so its band starts collapsed
		const ep = join(root, 'example/tickets/unblockd.json'), ec = JSON.parse(await readFile(ep, 'utf8'));
		await mkdir(join(root, 'example/skills/review'), { recursive: true }); await writeFile(join(root, 'example/skills/review/SKILL.md'), '# Review' + String.fromCharCode(10) + 'k'.repeat(3000)); // UI-77: a skill bigger than the budget: shown, never inlined, never too big
		await writeFile(ep, JSON.stringify({ ...ec, skills: { ...ec.skills, review: { path: 'skills/review/SKILL.md', description: 'Review a change' } }, context_budget: 2000, docs_by_tag: { api: ['docs/big.md', 'docs/sec.md', 'AGENT_POLICY.md#agent-policy-example', 'docs/a-rather-long-folder-name/with-another-nested-folder/and-a-long-file-name-to-wrap.md'], sec: ['docs/sec.md', 'docs/pick.png', 'docs/mech.md#combat', 'AGENT_POLICY.md', 'docs/a-rather-long-folder-name/with-another-nested-folder/and-a-long-file-name-to-wrap.md'], idle: ['docs/sec.md'] } }, null, 2));
		await mkdir(join(root, 'example/docs/a-rather-long-folder-name/with-another-nested-folder'), { recursive: true });
		await writeFile(join(root, 'example/docs/a-rather-long-folder-name/with-another-nested-folder/and-a-long-file-name-to-wrap.md'), '# Long path');
		await writeFile(join(root, 'example/docs/big.md'), ['# Big', '## Part one', 'x'.repeat(3000), '## Part two', 'end', '## Part three', 'more'].join(String.fromCharCode(10))); // headings: the preview offers one section of it (AI-14)
		await writeFile(join(root, 'example/docs/sec.md'), '# Security. Tokens.');
		await writeFile(join(root, 'example/docs/mech.md'), ['# Mechanics', '## Combat', 'parry', '## Movement', 'run'].join(String.fromCharCode(10))); // a section: path#heading
		await writeFile(join(root, 'example/docs/pick.png'), Buffer.from([0x89, 0x50, 0x4e, 0x47, 0, 0, 0, 0])); // an image: a path, never "broken"
		// UI-66 suggested docs: DOC-1 has no doc but touches scripts/release.sh, which release.md names in a heading; misc.md names only the folder in passing
		const dp = join(root, 'example/tickets/DOC-1.json');
		await writeFile(dp, JSON.stringify({ ...JSON.parse(await readFile(dp, 'utf8')), touches: ['scripts/release.sh'] }, null, 2));
		await writeFile(join(root, 'example/docs/release.md'), ['# Releases', '## scripts/release.sh', 'Run it to cut a release.'].join(String.fromCharCode(10)));
		await writeFile(join(root, 'example/docs/misc.md'), 'Helper scripts live in scripts/.');
		// too big for the 2k budget: releasing.md has headings, so it is offered last with Pick sections; flat.md has none, so never
		await writeFile(join(root, 'example/docs/releasing.md'), ['# Release guide', '## scripts/release.sh', 'r'.repeat(2500), '## Rollback', 'back'].join(String.fromCharCode(10)));
		await writeFile(join(root, 'example/docs/flat.md'), 'scripts/release.sh ' + 'q'.repeat(2500));
		const tp = join(root, 'example/tickets/UI-2.json');
		await writeFile(tp, JSON.stringify({ ...JSON.parse(await readFile(tp, 'utf8')), tags: ['api', 'sec'] }, null, 2));
		const a2 = join(root, 'example/tickets/API-2.json'); await writeFile(a2, JSON.stringify({ ...JSON.parse(await readFile(a2, 'utf8')), skills: ['review'] }, null, 2)); // UI-77
	}
	const cfgP = join(root, 'zsecond/tickets/unblockd.json'), cfg = JSON.parse(await readFile(cfgP, 'utf8'));
	await writeFile(cfgP, JSON.stringify({ ...cfg, id: 'zsecond', title: 'Second board', agent_tickets: 'propose', schema: { prefixes: { ZQ: 'questions', ZP: 'proposed work' }, required: ['done_when', 'priority'], tags: ['bug', 'chore'], body_template: '## Why\n' } }));
	cli('create', '--prefix', 'SM', '--title', 'smoke ticket', '--json', '{"owner":"Claude","pillar":"API"}');
	cli('claim', '--agent', 'backend-1', '--note', 'smoke');
	cli('create', '--prefix', 'SM', '--title', 'smoke ticket with a quiet worker', '--json', '{"owner":"Claude","pillar":"API"}');
	cli('claim', '--agent', 'backend-2', '--note', 'quiet one');
	{ const cp = join(root, 'example/tickets/.unblockd/claims.json'), cl = JSON.parse(await readFile(cp, 'utf8')); // age ONE heartbeat (8 of 15 min, just over half) so the quiet state shows
		for (const c of Object.values(cl)) if (c.agent === 'backend-2') c.heartbeat_at = new Date(Date.now() - 8 * 60000).toISOString().replace(/\.\d+Z$/, '+00:00');
		await writeFile(cp, JSON.stringify(cl)); }
	const editClaims = async (fn) => { const cp = join(root, 'example/tickets/.unblockd/claims.json'), cl = JSON.parse(await readFile(cp, 'utf8')); for (const c of Object.values(cl)) fn(c); await writeFile(cp, JSON.stringify(cl)); }; // runtime state, read on the next poll
	const isoAgo = (min) => new Date(Date.now() - min * 60000).toISOString().replace(/\.\d+Z$/, '+00:00');
	cli('split', 'DOC-1', '--title', 'part one', '--title', 'part two');
	cli('create', '--prefix', 'HND', '--title', 'closed by hand with no summary of what changed', '--json', '{"owner":"Claude","pillar":"UI"}');
	cli('update', 'HND-1', '--json', '{"status":"done"}'); // CORE-68: done by hand, no summary: the digest counts it, its Done card / List row is marked
	// UI-112: one markdown renderer. A 12-column table in the Details, in a note and in a linked doc; a code block, a quote, HTML that must stay text, false tables
	const NL = String.fromCharCode(10), BS = String.fromCharCode(92), wide = (w) => ['| ' + Array.from({ length: 12 }, (_, i) => w + ' column ' + (i + 1)).join(' | ') + ' |', '|' + '---|'.repeat(12), '| ' + Array.from({ length: 12 }, (_, i) => 'value_' + (i + 1) + ' longish-cell-text').join(' | ') + ' |'].join(NL);
	await writeFile(join(root, 'example/docs/wide.md'), ['# Wide doc', wide('doc'), '> a quote in a doc'].join(NL));
	const mdBody = ['Intro with *italics*, snake_case and __init__.py.', wide('body'), '', '> a quoted line', '', '```js', 'const t = "| a | b |";', '|---|---|', '```', '',
		'<script>window.MDX=1</script> <img src=x onerror="window.MDX=2">', '', 'false | table', 'no separator | here', '', '`x | y`', '`---|---`', '', 'esc ' + BS + '| a', '--- | ---', '',
		'- one', '  - nested', '#### Level four'].join(NL);
	const mdId = JSON.parse(cli('create', '--prefix', 'MD', '--title', 'markdown everywhere', '--json', JSON.stringify({ owner: 'Claude', docs: ['docs/wide.md'], body: mdBody }))).id;
	cli('note', mdId, ['Measured:', wide('note'), '```', 'ab -n 10', '```'].join(NL), '--by', 'backend-1', '--kind', 'finding');

	// 2. server on a free port
	const port = await new Promise((r) => { const s = createServer().listen(0, () => { const p = s.address().port; s.close(() => r(p)); }); });
	server = spawn('python3', ['-m', 'unblockd.web'], { cwd: repo, env: { ...process.env, UNBLOCKD_ROOT: root, PORT: String(port) }, stdio: 'ignore' });
	const base = `http://127.0.0.1:${port}/`;
	const home = base + '?view=board'; // UI-131: a bare address with 2+ boards is the overview; a link with view params opens the remembered (or first) board, as a bare address did before
	for (let i = 0; ; i++) {
		if (await fetch(base).then((r) => r.ok, () => false)) break;
		if (i > 50) await die('server did not answer on ' + base);
		await new Promise((r) => setTimeout(r, 100));
	}

	// 3+4. every viewport x theme
	browser = await PW[ENGINE].launch(ENGINE === 'chromium' && process.env.PW_CHANNEL ? { channel: process.env.PW_CHANNEL } : {}); // PW_CHANNEL=chrome: an installed Chrome instead of Playwright's own build
	if (ENGINE === 'firefox') { const nc = browser.newContext.bind(browser); browser.newContext = ({ isMobile, ...o } = {}) => nc(o); } // Firefox has no isMobile: touch (hasTouch) stays
	for (const [w, h] of [[1400, 900], [390, 844]]) for (const theme of ['light', 'dark']) {
		const tag = `${w}px/${theme}`;
		const ctx = await browser.newContext({ viewport: { width: w, height: h }, colorScheme: theme });
		await ctx.addInitScript((t) => { try { localStorage.setItem('theme', JSON.stringify(t)); } catch {} }, theme);
		const page = await ctx.newPage();
		page.setDefaultTimeout(5000); lastPage = page;
		const errs = [];
		const ok = (c, msg) => { if (!c) throw new Error(msg + (errs.length ? '\n  browser errors so far:\n  ' + errs.join('\n  ') : '')); };
		watchErrors(page, errs);
		const pill = async (sel) => { if (w <= 600 && await page.evaluate(() => document.getElementById('fpanel').open)) await page.click('#fpanel > summary'); await page.click(sel); }; // UI-12: on a phone the pills have their own row, which the open Filters panel covers by design (UI-25)
		const visible = async (sel, what) => ok(await page.locator(sel).first().waitFor({ timeout: 3000 }).then(() => true, () => false), `[${tag}] ${what} (${sel}) not visible`);
		const noOverflow = async (view) => { // panels animate in, so give it a moment to settle
			await page.waitForFunction(() => document.documentElement.scrollWidth <= innerWidth, null, { timeout: 1500 }).catch(() => {});
			const sw = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]);
			ok(sw[0] <= sw[1], `[${tag}] ${view}: horizontal overflow, scrollWidth ${sw[0]} > innerWidth ${sw[1]}`);
		};
		const rowsMatch = (what, rows = '#editForm :is(.frow,.frow2)') => page.evaluate((rows) => { // controls side by side in a form row share height and look (a typeable prefix sat 5 px shorter and flat next to the Owner button); a hint never gets cut off
			const bad = [], vis = (e) => e.offsetParent && e.getBoundingClientRect().height > 0;
			for (const row of document.querySelectorAll(rows)) {
				const cs = [...row.querySelectorAll('input:not([type=hidden]):not([type=checkbox]), .ddb, .segc, button.btn')].filter(vis);
				const hs = cs.map((c) => c.getBoundingClientRect().height);
				if (Math.max(...hs) - Math.min(...hs) > 1.5) bad.push('heights ' + cs.map((c, i) => (c.id || c.className) + '=' + hs[i].toFixed(1)).join(' '));
				const look = (c) => { const s = getComputedStyle(c); return s.backgroundColor + '|' + (s.boxShadow === 'none' ? 'flat' : 'raised'); };
				const pick = cs.find((c) => c.matches('.ddb'));
				for (const c of cs) if (pick && c.matches('input') && look(c) !== look(pick)) bad.push(`${c.id} looks ${look(c)}, ${pick.className} ${look(pick)}`);
			}
			for (const i of document.querySelectorAll(rows.split(' ')[0] + ' input[placeholder]')) if (vis(i) && !i.value) { i.value = i.placeholder; const cut = i.scrollWidth > i.clientWidth + 1; i.value = ''; if (cut) bad.push(`${i.id} hint cut off: ${i.placeholder}`); }
			return bad;
		}, rows).then((bad) => ok(!bad.length, `[${tag}] ${what}: form rows line up: ${bad.join('; ')}`));
		const ddPick = async (sel, value) => { // a <select> is drawn as the app's dropdown (button + list); pick like a person does
			await page.locator(`${sel} + .dd .ddb`).click(); const i = await page.$eval(sel, (s, v) => [...s.options].findIndex((o) => o.value === v), value);
			await page.locator(`.dd[open] .ddl li[data-i="${i}"]`).click(); };
		const sum = async (sel) => { // a header panel's summary; on a phone Settings and Agents open from the ⋯ menu (UI-12) and Esc closes them
			if (w > 600 || !['#spanel', '#apanel'].includes(sel)) return page.click(`${sel} > summary`);
			if (await page.evaluate((x) => document.querySelector(x).open, sel)) { await page.keyboard.press('Escape'); return page.waitForFunction((x) => !document.querySelector(x).open, sel); }
			await page.click('#mSum'); await page.click(`#mbody [data-more="${sel === '#spanel' ? 'settings' : 'agents'}"]`); await page.waitForFunction((x) => document.querySelector(x).open, sel);
		};
		const toggle = async (sel, what) => { // open a <details> panel, check it, close it again
			await sum(sel);
			await visible(`${sel} .fbody`, what);
			await noOverflow(what);
			await sum(sel);
		};
		const settle = () => page.waitForFunction(() => document.getAnimations().every((a) => a.playState !== 'running' || a.effect?.getTiming().iterations === Infinity)); // view fade, map zoom: done (the endless live-dot pulse aside), instead of a fixed pause
		const refresh = () => backOnTab(page); // what the 4 s poll does, without waiting for it

		const mdCheck = async () => { // UI-112: one markdown renderer for Details, notes and docs: tables scroll in their own box (the page never does), code and quotes, HTML stays text, false tables stay text
			await page.keyboard.press('Control+k'); await page.fill('#cmdQ', mdId); await page.keyboard.press('Enter');
			await page.waitForFunction((x) => document.querySelector('#drawer .dhead .tid')?.textContent === x, mdId);
			const md = await page.evaluate(() => { const b = document.querySelector('#drawer .body'), n = document.querySelector('#drawer ol.nn'), box = (t) => t && { cols: t.querySelectorAll('thead th').length, scrolls: t.scrollWidth > t.clientWidth + 1, inBox: t.getBoundingClientRect().right <= innerWidth + 1 };
				return { body: box(b.querySelector('.mdt')), note: box(n?.querySelector('.mdt')), tables: b.querySelectorAll('table').length, code: b.querySelector('pre.mdc code')?.textContent, quote: b.querySelector('blockquote.mdq')?.textContent,
					tags: b.querySelectorAll('script,img').length, xss: window.MDX, text: b.innerText, em: b.querySelector('em')?.textContent, nested: b.querySelectorAll('ul.mdl ul.mdl li').length, h4: !!b.querySelector('h6.mdh.h4'), noteCode: n?.querySelector('pre.mdc')?.textContent, label: n?.querySelector('.nk')?.textContent }; });
			ok(md.body?.cols === 12 && md.note?.cols === 12, `[${tag}] UI-112: a 12-column table in the Details and in a note: ${JSON.stringify(md)}`);
			ok(md.tables === 1 && md.code === 'const t = "| a | b |";\n|---|---|' && md.quote === 'a quoted line', `[${tag}] UI-112: a code block and a quote; pipes inside code are no table: ${JSON.stringify(md)}`);
			ok(md.tags === 0 && md.xss === undefined && md.text.includes('<script>window.MDX=1</script>') && md.text.includes('onerror='), `[${tag}] UI-112: HTML in markdown stays text: ${JSON.stringify(md)}`);
			ok(/false \| table\nno separator \| here/.test(md.text) && md.text.includes('esc | a') && md.text.includes('--- | ---'), `[${tag}] UI-112: lines with | but no separator row (or an escaped \\|) stay text: ${md.text}`);
			ok(md.em === 'italics' && md.text.includes('snake_case') && md.nested === 1 && md.h4 && md.noteCode === 'ab -n 10' && md.label === 'Finding:', `[${tag}] UI-112: italics, nested list, h4, a note's code block and kind: ${JSON.stringify(md)}`);
			if (w <= 600) ok(md.body.scrolls && md.note.scrolls && md.body.inBox, `[${tag}] UI-112: a wide table scrolls inside its own box: ${JSON.stringify(md)}`);
			await noOverflow('UI-112 drawer with wide tables');
			await page.evaluate(() => { const d = document.querySelector('#drawer details.kn'); if (d && !d.open) d.querySelector('summary').click(); });
			await page.locator('#know .kdoc[data-doc="docs/wide.md"]').click();
			await page.waitForSelector('#docv:not([hidden]) .mdt table');
			const dv = await page.evaluate(() => { const t = document.querySelector('#docv .mdt'); return { cols: t.querySelectorAll('thead th').length, scrolls: t.scrollWidth > t.clientWidth + 1, quote: document.querySelector('#docv blockquote.mdq')?.textContent }; });
			ok(dv.cols === 12 && dv.quote === 'a quote in a doc' && (w > 600 || dv.scrolls), `[${tag}] UI-112: the doc viewer renders the same tables: ${JSON.stringify(dv)}`);
			await noOverflow('UI-112 doc with a wide table');
			if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/ui112-doc-${w}-${theme}.png` });
			await page.keyboard.press('Escape'); await page.locator('#docv').waitFor({ state: 'hidden' });
			await page.keyboard.press('Escape'); await page.locator('#drawer').waitFor({ state: 'hidden' });
		};
		if (theme === 'dark') { // dark changes colours, not behaviour: the full flow runs in light; here every view and the drawer render with no errors and no overflow
			await page.goto(home);
			await page.waitForSelector('.card', { state: 'attached' });
			ok(await page.evaluate((t) => document.documentElement.dataset.theme === t, theme), `[${tag}] theme not applied`);
			await noOverflow('board');
			for (const v of ['graph', 'docs', 'map', 'roadmap', 'board']) {
				await page.click(`#viewSeg [data-view="${v}"]`);
				await page.waitForFunction((x) => document.querySelector(`#viewSeg [data-view="${x}"]`)?.getAttribute('aria-pressed') === 'true', v);
				await settle();
				await noOverflow(v);
			}
			{ // UI-87 in dark: busy and overdue lines render, no overflow
				await editClaims((c) => { c.until = c.agent === 'backend-1' ? new Date(Date.now() + 60 * 60000).toISOString().replace(/\.\d+Z$/, '+00:00') : isoAgo(3); }); await refresh();
				await page.waitForFunction(() => document.querySelector('#board .liv.busy') && document.querySelector('#board .liv.over'));
				await noOverflow('busy / overdue cards');
				await editClaims((c) => { delete c.until; }); await refresh();
			}
			await page.evaluate(() => document.querySelector('#board .card[data-open]').click());
			await visible('#drawer #dTitle', 'drawer');
			await noOverflow('drawer');
			await page.keyboard.press('Escape');
			const fin = await page.evaluate(() => [...document.querySelectorAll('#board .card.dc[data-open]')].find((c) => c.textContent.includes('finished with a long summary'))?.dataset.open);
			ok(fin, `[${tag}] UI-79: the light pass's done ticket is not on the board`);
			{ // UI-79's done ticket from the light pass: its Result box in dark, no overflow
				await page.evaluate((i) => document.querySelector(`#board [data-open="${i}"]`).click(), fin);
				await visible('#drawer .rbox .rnv', 'done result in dark');
				await noOverflow('done drawer');
				await page.keyboard.press('Escape');
			}
			await mdCheck(); // UI-112's tables, code and quotes in dark
			ok(!errs.length, `[${tag}] browser errors:\n  ` + errs.join('\n  '));
			await ctx.close();
			continue;
		}

		const oid = JSON.parse(cliB('create', '--prefix', 'ZQ', '--title', 'other board question', '--json', '{"owner":"Claude"}')).id; // before the page loads: the other board is only re-read on the 15 s needs poll
		cliB('claim', '--agent', 'backend-1', '--id', oid); cliB('ask', oid, '--agent', 'backend-1', '--question', 'Which colour?');
		await page.goto(home);
		await page.waitForSelector('.card', { state: 'attached' });
		ok((await page.locator('section.col').count()) >= 4, `[${tag}] expected 4 board columns`);
		ok(await page.evaluate((t) => document.documentElement.dataset.theme === t, theme), `[${tag}] theme not applied`);
		ok(await page.locator('.col.doing .liv').count(), `[${tag}] claimed card liveness line missing (claim made via CLI)`);
		ok(/^live · /.test(await page.locator('.col.doing .liv:not(.quiet) [data-hb]').first().innerText()), `[${tag}] a fresh claim should read "live ·"`);
		ok(/ of \d+ min lease used/.test(await page.locator('.col.doing .lbar').first().getAttribute('aria-label')), `[${tag}] lease bar needs a label`);
		ok(await page.locator('#board .card .own svg').count() > 0, `[${tag}] owner shows a glyph`);
		{ // UI-120: a card leaves out the board's default AI owner (here Claude: no default_owner = the first agent owner); a person owner always shows; the drawer keeps it
			const ow = await page.evaluate(() => [...document.querySelectorAll('#board .card .own')].map((o) => o.textContent.trim()));
			ok(!ow.includes('Claude') && ow.includes('Me'), `[${tag}] UI-120: cards hide the default AI owner, show people: ${JSON.stringify([...new Set(ow)])}`);
		}
		{ // UI-119 + UI-122: a claimed card shows the robot glyph on its profile's tint before the agent's name (robot = agent, tint = profile)
			const ag = await page.evaluate(() => [...document.querySelectorAll('#board .card .liv .who')].map((w) => { const b = w.querySelector('.agi'); return [!!b?.querySelector('svg.gl'), (b?.textContent || '').trim(), w.textContent.trim(), b?.style.getPropertyValue('--agb'), b?.title]; }));
			ok(ag.length && ag.every(([svg, txt, n, c, t]) => svg && !txt && n && /^var\(--ag[0-5]b\)$/.test(c) && /^AI agent · profile /.test(t)), `[${tag}] UI-122: every live claim has its robot badge on the profile tint: ${JSON.stringify(ag)}`);
		}
		ok(!(await page.locator('#strip, #working, #sub, #kbHint').count()), `[${tag}] strip, Working now, subtitle and the shortcuts link are gone`);
		ok(/^Agents · \d+ live$/.test(await page.locator('#agBtn').innerText()), `[${tag}] Agents button counts live agents`);
		{ // UI-92: the chat button reads Ask AI at every width (the tooltip and the name say what about); at 390px Agents keeps its whole live count and the count tabs sit on one line
			ok((await page.locator('#chatBtn').innerText()) === 'Ask AI' && (await page.getAttribute('#chatBtn', 'title')) === 'Ask AI about this board (c)' && (await page.getAttribute('#chatBtn', 'aria-label')) === 'Ask AI about this board', `[${tag}] UI-92: the chat button reads Ask AI`);
			if (w <= 600) { // UI-12: on a phone Ask AI, Agents (with its live count), Settings and Columns / List sit in the ⋯ menu
				ok(await page.locator('#chatBtn').isHidden() && await page.locator('#agBtn').isHidden() && await page.locator('#mSum').isVisible(), `[${tag}] UI-12: phone header keeps Ask AI and Agents in ⋯`);
				await page.click('#mSum'); await page.waitForSelector('#mbody [data-more="agents"]');
				const mi = await page.locator('#mbody .mi').allInnerTexts();
				ok(mi[0].startsWith('Ask AI') && /^Agents · \d+ live$/.test(mi[1]) && mi[2] === 'Settings' && await page.locator('#mbody [data-more="list"]').count() === 1, `[${tag}] UI-12: ⋯ lists Ask AI, Agents · N live, Settings, layout: ${JSON.stringify(mi)}`);
				await page.click('#mbody [data-more="agents"]'); await page.waitForFunction(() => document.getElementById('apanel').open && !document.getElementById('mpanel').open);
				await page.keyboard.press('Escape'); await page.waitForFunction(() => !document.getElementById('apanel').open);
				const hs = await page.locator('#tabs .tab').evaluateAll((ts) => ts.map((t) => [t.textContent, Math.round(t.getBoundingClientRect().height)]));
				ok(hs.length >= 4 && hs.every(([, h]) => h === hs[0][1]) && hs.some(([t]) => t.startsWith('Doing')) && await page.getAttribute('#tabs [data-tab="doing"]', 'aria-label') === 'In progress', `[${tag}] UI-92: count tabs on one line, In progress reads Doing: ${JSON.stringify(hs)}`);
			}
		}
		ok(/^\d+$/.test(await page.locator('.col.todo .colhead .n').innerText()), `[${tag}] To do head shows a plain count`);
		{ const wh = await page.locator('.col.pending .colhead h2').innerText(), wl = await page.locator('[data-col=pending] .lane').allInnerTexts(); ok(wh === 'Waiting' && wl.some((x) => /^on other work/i.test(x)), `[${tag}] Waiting column with "On other work" section: ${wh} / ${wl}`); }
		{ // the second claim's heartbeat was aged 8 min in the temp copy (lease 15): it reads "quiet ·", the fresh one "live ·"
			const q = await page.locator('.col.doing .liv.quiet [data-hb]').allInnerTexts();
			ok(q.length === 1 && /^quiet · \d+ min$/.test(q[0]), `[${tag}] one stale claim should read "quiet · N min", got ${q}`);
			ok(/^\d+ of 15 min lease used$/.test(await page.locator('.col.doing .liv.quiet + .lbar').getAttribute('aria-label')), `[${tag}] lease bar reads N of 15 min`);
		}
		{ // UI-73: a heartbeat changes only claim.heartbeat_at: no /needs, /git or /architecture refetch, the liveness line still moves;
			// a component change refetches Needs you; the architecture only when somebody looks at it (here: the Filters panel's Component row); git stays on its own poll.
			// Waits for the real 4 s poll (refresh() fires visibilitychange, which asks for needs itself); a 15 s poll in the window asks for needs AND git, so needs is counted beyond git
			await page.waitForLoadState('networkidle'); // the page's own head start on the Map (once, after the first paint) is not a refetch
			const hits = { needs: 0, git: 0, architecture: 0 }; const onReq = (r) => { const m = /\/api\/(?:b\/[^/]+\/)?(needs|git|architecture)(\?|$)/.exec(r.url()); if (m) hits[m[1]]++; }; page.on('request', onReq);
			const poll = async () => { await page.waitForResponse((r) => /\/api\/tickets$/.test(r.url()) && r.status() === 200, { timeout: 8000 }); await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => setTimeout(r, 50)))); };
			const mine = (await page.evaluate(() => fetch('/api/tickets').then((r) => r.json()))).find((t) => t.claim?.agent === 'backend-1');
			await new Promise((r) => setTimeout(r, 1100)); // the stamp has 1 s resolution
			const hb = JSON.parse(cli('heartbeat', mine.id, '--agent', 'backend-1').toString()).claim.heartbeat_at;
			await poll();
			await page.waitForFunction(([i, h]) => document.querySelector(`#board .card[data-open="${i}"] time[data-hb]`)?.dataset.hb === h, [mine.id, hb]);
			ok(!hits.architecture && hits.needs === hits.git, `[${tag}] a heartbeat-only change refetched ${JSON.stringify(hits)}`);
			const comp = (await page.evaluate(() => fetch('/api/architecture').then((r) => r.json()))).components[0].key; hits.architecture = 0;
			cli('update', mine.id, '--component', comp, '--agent', 'backend-1');
			await poll();
			ok(!hits.architecture && hits.needs > hits.git, `[${tag}] a component change should refetch needs, not git, and leave the architecture until it is looked at: ${JSON.stringify(hits)}`);
			await Promise.all([page.waitForResponse((r) => /\/api\/architecture$/.test(r.url()), { timeout: 8000 }), page.evaluate(() => { document.getElementById('fpanel').open = true; })]);
			await page.evaluate(() => { document.getElementById('fpanel').open = false; });
			page.off('request', onReq);
			cli('update', mine.id, '--json', JSON.stringify({ components: mine.components || [] }), '--agent', 'backend-1'); await refresh();
		}
		{ // UI-87: heartbeat(until=) = a clock and "busy until HH:MM" in place of the live dot; past that time with no heartbeat since = "overdue" (amber), tooltip names worker, time, last heard; the drawer says the same
			const sm = (await page.evaluate(() => fetch('/api/tickets').then((r) => r.json()))).filter((t) => t.claim);
			const b1 = sm.find((t) => t.claim.agent === 'backend-1').id, b2 = sm.find((t) => t.claim.agent === 'backend-2').id;
			cli('heartbeat', b1, '--agent', 'backend-1', '--until', new Date(Date.now() + 90 * 60000).toISOString());
			await editClaims((c) => { if (c.agent === 'backend-2') c.until = isoAgo(3); }); // backend-2 last beat 8 min ago, promised 3 min ago: overdue
			await refresh();
			const tab0 = w <= 600 ? await page.locator('#tabs .tab.on').getAttribute('data-tab') : null; if (tab0) await page.click('#tabs [data-tab="doing"]'); // phones show one column
			const busy = `#board .card[data-open="${b1}"] .liv`, over = `#board .card[data-open="${b2}"] .liv`;
			await page.waitForFunction(([a, b]) => document.querySelector(a)?.classList.contains('busy') && document.querySelector(b)?.classList.contains('over'), [busy, over]);
			ok(/^busy until \d/.test(await page.locator(`${busy} time`).innerText()) && await page.locator(`${busy} .st .gl`).isVisible() && !(await page.locator(`${busy} .pulse`).isVisible()), `[${tag}] UI-87: busy = clock + "busy until HH:MM", no dot`);
			ok(/^backend-1 said it's running a long step until .+ · last heard /.test(await page.locator(busy).getAttribute('title')), `[${tag}] UI-87: busy tooltip names worker, time, last heard`);
			ok(/^overdue · \d+ (s|min)$/.test(await page.locator(`${over} time`).innerText()) && !(await page.locator(over).evaluate((e) => e.classList.contains('quiet'))), `[${tag}] UI-87: past until with no word = "overdue", not quiet`);
			ok(/^backend-2 said it would be done by .+ and hasn't been heard from since \(last heard \d+ min ago\)/.test(await page.locator(over).getAttribute('title')), `[${tag}] UI-87: overdue tooltip`);
			await page.evaluate((i) => document.querySelector(`#board .card[data-open="${i}"]`).click(), b1); await visible('#drawer .wk .bz', 'drawer busy line');
			ok(/^running a long step until \d/.test(await page.locator('#drawer .wk .bz').innerText()), `[${tag}] UI-87: the drawer's claim line says busy too`);
			await page.evaluate((i) => document.querySelector(`#board .card[data-open="${i}"]`).click(), b2); await page.waitForFunction(() => document.querySelector('#drawer .wk .bz.over'));
			ok(/^overdue: said it would be done by \d/.test(await page.locator('#drawer .wk .bz').innerText()), `[${tag}] UI-87: the drawer's claim line says overdue`);
			await noOverflow('busy / overdue cards');
			await page.keyboard.press('Escape');
			await editClaims((c) => { delete c.until; }); await refresh(); // back to live / quiet for the rest of the run
			await page.waitForFunction((a) => !document.querySelector(a)?.classList.contains('busy'), busy);
			ok(/^live · /.test(await page.locator(`${busy} time`).innerText()), `[${tag}] UI-87: no until = live again`);
			if (tab0) await page.click(`#tabs [data-tab="${tab0}"]`);
		}
		{ // UI-7: keyboard verbs on the focused card and in the open ticket: 1-4 status, x done, o assign to me (m stays the Map), e edit; listed in the ? sheet
			const ts = await page.evaluate(() => fetch('/api/tickets').then((r) => r.json()));
			const rt = ts.find((t) => t.status === 'todo' && t.effective_status === 'todo' && !t.claim && !t.proposed_by), id = rt.id, card = `#board .card[data-open="${id}"]`;
			const st = () => page.evaluate((i) => fetch('/api/tickets/' + i).then((r) => r.json()), id);
			if (w > 600) { // a phone shows one column: the moved card leaves the tab (the drawer part below covers 390 px)
				await page.focus(card); await page.keyboard.press('2');
				await page.waitForFunction((i) => document.querySelector(`#board [data-col="doing"] .card[data-open="${i}"]`), id);
				ok(await page.evaluate((i) => document.activeElement?.dataset.open === i, id), `[${tag}] UI-7: 2 moved the card to In progress and kept it focused`);
				await page.keyboard.press('1'); await page.waitForFunction((i) => document.querySelector(`#board [data-col="todo"] .card[data-open="${i}"]`), id);
			}
			if (rt.owner === 'Me') { await page.evaluate((i) => fetch('/api/tickets/' + i, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ owner: 'Claude' }) }), id); rt.owner = 'Claude'; await refresh(); }
			await page.focus(card); await page.keyboard.press('o'); await page.waitForFunction((i) => fetch('/api/tickets/' + i).then((r) => r.json()).then((t) => t.owner === 'Me'), id);
			await page.click('#toasts button:has-text("Undo")'); await page.waitForFunction(([i, o]) => fetch('/api/tickets/' + i).then((r) => r.json()).then((t) => t.owner === o), [id, rt.owner]);
			for (let i = 0; i < 3; i++) { // Undo's refresh may redraw the card between focus and key: the key then goes nowhere, so focus again
				await page.focus(card); await page.keyboard.press('e');
				if (await page.locator('#editForm #f-title').first().waitFor({ timeout: 1500 }).then(() => true, () => false)) break;
			}
			await visible('#editForm #f-title', 'edit form from e');
			ok(await page.locator('#f-title').inputValue() === rt.title, `[${tag}] UI-7: e opens the edit form of the focused card`);
			await page.keyboard.press('Escape'); await page.keyboard.press('Escape'); // form -> ticket -> closed
			await page.evaluate((s) => document.querySelector(s).click(), card); await visible('#drawer #dTitle', 'drawer');
			ok(await page.locator('#drawer [data-setstatus="doing"]').getAttribute('title') === 'In progress (2)' && await page.locator('#drawer [data-edit]').getAttribute('title') === 'Edit (e)', `[${tag}] UI-7: tooltips name the keys`);
			await page.keyboard.press('2'); await page.waitForFunction(() => document.querySelector('#drawer [data-setstatus="doing"]')?.getAttribute('aria-pressed') === 'true');
			ok((await st()).status === 'doing', `[${tag}] UI-7: 2 in the open ticket moves it`);
			await page.keyboard.press('1'); await page.waitForFunction(() => document.querySelector('#drawer [data-setstatus="todo"]')?.getAttribute('aria-pressed') === 'true');
			await page.keyboard.press('Escape');
			await page.keyboard.press('?'); ok(/Assign it to me/.test(await page.locator('#kb').innerText()) && /Done; in Review, Approve/.test(await page.locator('#kb').innerText()), `[${tag}] UI-7: the ? sheet lists the verbs`); await page.keyboard.press('Escape');
		}
		if (w > 600) { // UI-121: a ticket a poll brings to Done gets a jade tick on its Done card (once; a reload shows none)
			const tk = (await page.evaluate(() => fetch('/api/tickets').then((r) => r.json()))).find((t) => t.effective_status === 'todo' && !t.claim && !(t.children || []).length);
			await page.evaluate((i) => fetch('/api/tickets/' + i, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ status: 'done' }) }), tk.id); await refresh();
			await page.waitForSelector(`#board [data-col="done"] .card.justdone[data-open="${tk.id}"] .dtk`, { state: 'attached' });
			ok(await page.locator('#board .card.justdone').count() === 1, `[${tag}] UI-121: only the ticket that just finished ticks`);
			await page.evaluate((i) => fetch('/api/tickets/' + i, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ status: 'todo' }) }), tk.id); await refresh();
			await page.waitForFunction((i) => document.querySelector(`#board [data-col="todo"] .card[data-open="${i}"]`), tk.id);
		}
		{ // UI-100 + UI-124: a parent folds its parts into its card (a card pile, one row: % done, state bar, 'N parts'), search shows parts, remembered per board, z toggles
			const post = (u, b, m = 'POST') => page.evaluate(([u, b, m]) => fetch(u, { method: m, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(b) }).then((r) => r.json()), [u, b, m]);
			const kids = Array.from({ length: 10 }, (_, i) => ({ prefix: 'UI', title: `Fold part ${i + 1}`, parent: '#1', ...(i < 3 ? { status: 'done' } : i === 3 ? { status: 'doing' } : {}) }));
			const made = await post('/api/tickets/batch', { tickets: [{ prefix: 'UI', title: 'Fold epic' }, ...kids] });
			const E = made.ids['#1'], parts = Object.entries(made.ids).filter(([k]) => k !== '#1').map(([, v]) => v), tab = w <= 600;
			await refresh(); if (tab) await page.click('#tabs [data-tab="todo"]');
			const chip = `#board [data-fold="${E}"]`, part = (i) => `#board .card[data-open="${i}"]`;
			await page.waitForSelector(chip);
			ok(await page.getAttribute(chip, 'aria-expanded') === 'true' && /10 parts · fold/.test(await page.innerText(chip)) && await page.locator(part(parts[5])).count() === 1, `[${tag}] UI-100: an unfolded parent has a '10 parts · fold' chip and its parts are on the board`);
			await page.evaluate((c) => document.querySelector(c).click(), chip);
			await page.waitForFunction((c) => document.querySelector(c)?.getAttribute('aria-expanded') === 'false', chip);
			const f = await page.evaluate(([e, ps]) => { const w = document.querySelector(`#board .card[data-open="${e}"]`).closest('.cw'), c = w.querySelector('.card'), cs = [...document.querySelectorAll('#board .col.active .card, #board [data-col="todo"] .card')].filter((x) => !x.closest('.cw.fold,.cw.unf')).map((x) => x.getBoundingClientRect().height); return { fold: w.classList.contains('fold'), sheets: w.querySelectorAll('.fsh').length, pile: w.querySelectorAll('.fpile').length, bar: w.querySelectorAll('.prog.pst b').length, pct: w.querySelector('.prog.pst .pct')?.textContent, chip: w.querySelector('.fctl').innerText.replace(/\s+/g, ' ').trim(), label: w.querySelector('.fctl').getAttribute('aria-label'), h: Math.round(c.getBoundingClientRect().height), hmax: Math.round(Math.max(...cs)), shown: ps.filter((i) => document.querySelector(`#board .card[data-open="${i}"]`)).length, sw: document.documentElement.scrollWidth, iw: innerWidth }; }, [E, parts]);
			ok(f.fold && !f.sheets && f.pile === 2 && f.bar === 3 && f.pct === '30%' && f.chip === '10 parts' && /1 in progress .* 6 to do .* 3 done/.test(f.label) && f.h <= f.hmax + 8 && f.shown === 0 && f.sw <= f.iw, `[${tag}] UI-124: folded = a pile of 2 card backs, one row (30%, a 3-part state bar, '10 parts'), counts in its label, no taller than the column's other cards, parts gone, no overflow: ${JSON.stringify(f)}`);
			await page.fill('#q', parts[9]); await page.waitForSelector(part(parts[9]));
			ok(await page.locator(`#board .cw.fold`).count() === 0, `[${tag}] UI-100: a search shows the folded part it matches (and the parent shows unfolded)`);
			await page.fill('#q', ''); await page.waitForFunction((c) => !document.querySelector(c), part(parts[9]));
			await page.reload(); if (tab) await page.click('#tabs [data-tab="todo"]'); await page.waitForSelector(chip);
			ok(await page.getAttribute(chip, 'aria-expanded') === 'false' && await page.locator(part(parts[5])).count() === 0, `[${tag}] UI-100: the fold is remembered after a reload`);
			await page.focus(`#board .card[data-open="${E}"]`); await page.keyboard.press('z');
			await page.waitForFunction((c) => document.querySelector(c)?.getAttribute('aria-expanded') === 'true', chip);
			ok(await page.locator(part(parts[5])).count() === 1 && await page.evaluate(() => document.activeElement?.dataset.fold) !== undefined, `[${tag}] UI-100: z on the focused parent unfolds it and keeps focus on its chip`);
			ok((await page.locator('#kb kbd[data-k="fold"]').textContent()) === 'z', `[${tag}] UI-100: z is in the ? sheet`);
			if (w <= 600) ok(!(await page.locator('#foldAllBtn').isVisible()), `[${tag}] UI-118: no Fold all next to search on a phone`);
			else { // UI-118: Fold all / Unfold all in the bar (same per-board set as the chips), Shift+Z, remembered after a reload, the ? sheet
				const fa = '#foldAllBtn', nf = () => page.locator('#board .cw.fold').count(), n = await page.evaluate(() => document.querySelectorAll('#board [data-fold]').length);
				await page.waitForSelector(fa); ok(/^Fold all/.test((await page.getAttribute(fa, 'aria-label'))), `[${tag}] UI-118: with a parent unfolded the bar offers Fold all`);
				await page.click(fa); await page.waitForFunction((k) => document.querySelectorAll('#board .cw.fold').length === k, n);
				ok(/^Unfold all/.test((await page.getAttribute(fa, 'aria-label'))) && await page.locator(part(parts[5])).count() === 0, `[${tag}] UI-118: Fold all folds every parent (${n}) and the button turns into Unfold all`);
				await page.reload(); if (tab) await page.click('#tabs [data-tab="todo"]'); await page.waitForSelector(chip);
				ok(await nf() === n && /^Unfold all/.test((await page.getAttribute(fa, 'aria-label'))), `[${tag}] UI-118: folded after a reload`);
				await page.evaluate((c) => document.querySelector(c).click(), chip); await page.waitForFunction((c) => document.querySelector(c)?.getAttribute('aria-expanded') === 'true', chip);
				ok(await nf() === n - 1 && /^Fold all/.test((await page.getAttribute(fa, 'aria-label'))), `[${tag}] UI-118: a chip still toggles one epic after Fold all`);
				await page.evaluate(() => document.activeElement?.blur()); await page.keyboard.press('Shift+Z'); await page.waitForFunction((k) => document.querySelectorAll('#board .cw.fold').length === k, n);
				await page.keyboard.press('Shift+Z'); await page.waitForFunction(() => !document.querySelector('#board .cw.fold'));
				ok(await page.locator(part(parts[5])).count() === 1, `[${tag}] UI-118: Shift+Z folds all, then shows them all again`);
				ok((await page.locator('#kb kbd[data-k="foldall"]').textContent()) === 'Z', `[${tag}] UI-118: Z is in the ? sheet`);
				await noOverflow('fold all');
			}
			{ // UI-101 (a board without review): every part done = the parent stays todo, says so, and its drawer closes it with a generated result
				for (const id of parts) await page.evaluate((i) => fetch('/api/tickets/' + i, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ status: 'done' }) }), id);
				await refresh(); if (tab) await page.click('#tabs [data-tab="todo"]');
				await page.waitForFunction((e) => /All 10 parts done/.test(document.querySelector(`#board .card[data-open="${e}"] .why.pdn`)?.textContent || ''), E);
				await page.click(`#board .card[data-open="${E}"]`); await page.waitForSelector('#drawer .pcue [data-closeparent]');
				await page.click('#drawer .pcue [data-closeparent]');
				await page.waitForFunction((e) => fetch('/api/tickets/' + e).then((r) => r.json()).then((t) => t.status === 'done'), E);
				const res = await page.evaluate((e) => fetch('/api/tickets/' + e).then((r) => r.json()).then((t) => t.result), E);
				ok(/^All 10 parts done:/.test(res?.summary || '') && res.by === 'unblockd', `[${tag}] UI-101: Close it moves the parent to done with the 'All 10 parts done' result: ${JSON.stringify(res)?.slice(0, 120)}`);
				await page.keyboard.press('Escape');
			}
			for (const id of [...parts, E]) await page.evaluate((i) => fetch('/api/tickets/' + i, { method: 'DELETE' }), id);
			await refresh(); if (tab) await page.click('#tabs [data-tab="todo"]');
		}
		{ // UI-110: what a card unblocks is a chip with words ('N waiting on it'), never a bare icon
			const u = await page.evaluate(() => [...document.querySelectorAll('#board .card .meta')].map((m) => ({ chip: m.querySelector('.unb')?.textContent.trim() || '', svg: !!m.querySelector('.unb svg'), old: /Unblocks \d/.test(m.textContent) })));
			ok(u.some((x) => /^\d+ waiting on it$/.test(x.chip) && x.svg) && !u.some((x) => x.old), `[${tag}] UI-110: unblocks shows as 'N waiting on it' with an open lock: ${JSON.stringify(u.filter((x) => x.chip || x.old).slice(0, 3))}`);
		}
		ok(await page.evaluate(() => /unblockd/.test(document.title) && !!document.querySelector('link[rel=icon]')), `[${tag}] title / favicon missing`);
		await noOverflow('board');
		const dgExtra = Array.from({ length: 7 }, (_, i) => JSON.parse(cli('create', '--prefix', 'SM', '--title', `digest filler ${i + 1}`, '--json', '{"pillar":"API"}').toString()).id); // UI-82: a New section past 6 rows, so it has "+N more"; deleted after the digest checks
		await page.evaluate(() => { const k = Object.keys(localStorage).find((x) => x.startsWith('unblockd.lastSeen.')); localStorage.setItem(k, JSON.stringify('2020-01-01T00:00:00Z')); }); // digest: expand/collapse runs the grid-rows transition
		await page.reload(); await page.waitForSelector('.card', { state: 'attached' });
		await visible('#digest [data-dgtoggle]', 'digest bar');
		await page.click('#digest [data-dgtoggle]');
		await page.waitForFunction(() => document.querySelector('#digest .dg-body').getBoundingClientRect().height > 0 && document.querySelector('[data-dgtoggle]')?.getAttribute('aria-expanded') === 'true', null, { timeout: 2000 }).catch(() => ok(false, `[${tag}] digest did not expand`));
		{ // CORE-83 (UI-79): the hand-closed HND-1 is counted in the digest head, marked on its Done card (the age makes room: title >= 120px at 1400) and in the List layout
			ok((await page.locator('#digest .dg-u').allInnerTexts()).join() === '1 without a summary', `[${tag}] digest: want "1 without a summary", got ${await page.locator('#digest .dg-u').allInnerTexts()}`);
			const dn = page.locator('#board .card.dc[data-open="HND-1"]');
			ok((await dn.locator('.unr').allInnerTexts()).join() === 'no summary' && !(await dn.locator('.age').count()), `[${tag}] done card HND-1: want the "no summary" mark instead of the age`);
			if (w > 600) ok(await dn.locator('.ttl').evaluate((e) => e.clientWidth >= 120), `[${tag}] done card HND-1: the mark crowds the title`);
			await page.keyboard.press('l'); await page.waitForSelector('#board .lrow', { state: 'attached' });
			ok((await page.locator('#board .lrow[data-open="HND-1"] .lw.unr').allInnerTexts()).join() === 'Finished without a summary', `[${tag}] List row HND-1 has no "Finished without a summary"`);
			await page.keyboard.press('l'); await page.waitForSelector('#board .card', { state: 'attached' });
		}
		{ // UI-55: each row reads as a ticket (tile, id, title) and lists its ticket once; a render that changes nothing keeps the digest DOM
			const rows = await page.$$eval('#digest .dg-r', (rs) => rs.map((r) => [r.dataset.open, !!r.querySelector('.dg-tile'), !!r.querySelector('.idc .tid'), !!r.querySelector('.dt')]));
			ok(rows.length > 0 && rows.every((r) => r[1] && r[2] && r[3]), `[${tag}] digest rows need a tile, an id and a title: ${JSON.stringify(rows.slice(0, 3))}`);
			ok(new Set(rows.map((r) => r[0])).size === rows.length, `[${tag}] digest lists a ticket twice`);
			const off = await page.evaluate(async () => { // UI-68, UI-69: a row's section (New and Stuck too) agrees with its ticket's status now
				const b = new URLSearchParams(location.search).get('board'), ts = await (await fetch(b ? `/api/b/${encodeURIComponent(b)}/tickets` : '/api/tickets')).json();
				const st = Object.fromEntries((Array.isArray(ts) ? ts : ts?.tickets || []).map((t) => [t.id, t.status])), want = { sta: ['doing'], rev: ['review'], fin: ['done'], stk: ['todo'], new: ['todo'] };
				return [...document.querySelectorAll('#digest .dg-r')].map((r) => [r.dataset.open, [...r.querySelector('.dg-tile').classList].find((c) => want[c]), st[r.dataset.open]]).filter(([, c, s]) => c && !want[c].includes(s));
			});
			ok(off.length === 0, `[${tag}] digest rows contradict the ticket status: ${JSON.stringify(off)}`);
			ok(!(await page.locator('#digest .dg-r .w').allInnerTexts()).some((x) => /by hand/.test(x)), `[${tag}] digest: no "by hand" byline (UI-70: the outcome line says it)`);
			await page.evaluate(() => { document.querySelector('#digest .dg-r').dataset.keep = '1'; });
			await page.fill('#q', 'zz'); await page.fill('#q', ''); await refresh();
			ok(await page.evaluate(() => document.querySelector('#digest .dg-r')?.dataset.keep === '1'), `[${tag}] a render with no digest change rebuilt the digest rows`);
			// UI-69: dismiss one row (x) or a whole section; Undo brings them back
			const rowIds = () => page.$$eval('#digest .dg-r', (rs) => rs.map((r) => r.dataset.open));
			const before = await rowIds(), first = before[0];
			await page.hover(`#digest .dg-r[data-open="${first}"]`); await page.click(`#digest [data-dghide="${first}"]`);
			ok(!(await rowIds()).includes(first), `[${tag}] the row x did not dismiss ${first}`);
			await page.click('#toasts button:has-text("Undo")'); ok((await rowIds()).includes(first), `[${tag}] Undo did not bring ${first} back`);
			const sec = await page.$eval('#digest [data-dghidesec]', (b) => b.dataset.dghidesec);
			await page.click(`#digest [data-dghidesec="${sec}"]`);
			ok(!(await page.$(`#digest .dg-g.${sec}`)), `[${tag}] Dismiss all left the ${sec} section`);
			await page.click('#toasts button:has-text("Undo")'); ok((await rowIds()).length === before.length, `[${tag}] Undo did not restore the ${sec} section`);
			// UI-82: a section collapses on its own (count stays, remembered in this browser); collapsing the digest puts "+N more" back
			await page.click(`#digest [data-dgsec="${sec}"]`);
			ok(await page.evaluate((s) => !document.querySelector(`#digest .dg-g.${s} + .dg-l`) && document.querySelector(`#digest [data-dgsec="${s}"]`)?.getAttribute('aria-expanded') === 'false' && !!document.querySelector(`#digest .dg-g.${s} .n`)?.textContent && JSON.parse(localStorage.getItem('dgShut')).includes(s), sec), `[${tag}] UI-82: the ${sec} section did not collapse on its own with its count kept and remembered`);
			ok((await rowIds()).length < before.length && (await page.$$('#digest .dg-l')).length > 0, `[${tag}] UI-82: collapsing ${sec} hid nothing, or hid the other sections too`);
			await page.click(`#digest [data-dgsec="${sec}"]`); ok((await rowIds()).length === before.length && (await page.evaluate(() => localStorage.getItem('dgShut'))) === '[]', `[${tag}] UI-82: the ${sec} section did not open again`);
			const mo = await page.$eval('#digest [data-dgmore]', (b) => b.dataset.dgmore).catch(() => null);
			ok(mo, `[${tag}] UI-82: the smoke digest needs a section with "+N more"`);
			if (mo) {
				await page.click(`#digest [data-dgmore="${mo}"]`); ok(!(await page.$(`#digest [data-dgmore="${mo}"]`)), `[${tag}] "+N more" did not show the ${mo} section in full`);
				await page.click('#digest [data-dgtoggle]'); await page.waitForFunction((s) => !!document.querySelector(`#digest [data-dgmore="${s}"]`), mo, { timeout: 2000 }).catch(() => ok(false, `[${tag}] UI-82: collapsing the digest did not put "+N more" back in ${mo}`));
				ok(await page.evaluate(() => document.activeElement?.matches('[data-dgtoggle]')), `[${tag}] UI-82: the rebuild after collapsing lost focus on Expand`);
				await page.click('#digest [data-dgtoggle]'); await page.waitForFunction(() => document.querySelector('#digest .dg-body').getBoundingClientRect().height > 0, null, { timeout: 2000 });
			}
		}
		{ // API-7: the server groups the digest (GET digest?since=); the bar's window chips ask it again; an empty window picked by hand keeps the bar
			const pressed = () => page.$$eval('#digest .dg-since [data-dgsince]', (bs) => bs.map((b) => b.dataset.dgsince + (b.getAttribute('aria-pressed') === 'true' ? '*' : '')).join());
			ok((await pressed()) === 'seen*,24h,mon', `[${tag}] digest window chips: want Last visit pressed, got ${await pressed()}`);
			const asked = []; const onD = (r) => /\/digest\?since=/.test(r.url()) && asked.push(r.url()); page.on('request', onD);
			const rows0 = (await page.$$('#digest .dg-r')).length;
			await page.click('#digest [data-dgsince="mon"]');
			await page.waitForFunction(() => document.querySelector('#digest [data-dgsince="mon"]')?.getAttribute('aria-pressed') === 'true', null, { timeout: 3000 }).catch(() => ok(false, `[${tag}] Since Mon did not press`));
			ok(asked.length === 1 && !isNaN(Date.parse(new URL(asked[0]).searchParams.get('since'))), `[${tag}] Since Mon should ask digest?since=<ISO> once: ${asked}`);
			ok((await page.$$('#digest .dg-r')).length > 0, `[${tag}] Since Mon shows no rows (it had ${rows0} since 2020)`);
			await page.route('**/digest?*', (r) => r.fulfill({ contentType: 'application/json', body: JSON.stringify({ since: new Date().toISOString(), truncated: false, sections: [], counts: {} }) }));
			await page.click('#digest [data-dgsince="24h"]');
			await page.waitForSelector('#digest .dg-none', { timeout: 3000 }).catch(() => ok(false, `[${tag}] an empty window picked by hand should keep the bar and say so`));
			ok(await page.evaluate(() => !document.getElementById('digest').hidden && document.querySelector('#digest [data-dgtoggle]').hidden), `[${tag}] empty window: bar shown, Expand hidden`);
			await noOverflow('digest, empty window');
			await page.unroute('**/digest?*');
			await page.click('#digest [data-dgsince="seen"]');
			await page.waitForFunction((n) => document.querySelectorAll('#digest .dg-r').length === n, rows0, { timeout: 3000 }).catch(() => ok(false, `[${tag}] Last visit did not bring the ${rows0} rows back`));
			page.off('request', onD);
		}
		for (const id of dgExtra) cli('delete', id);
		await refresh();
		await page.click('#digest [data-dgtoggle]');
		await page.waitForFunction(() => document.querySelector('#digest .dg-body').getBoundingClientRect().height === 0, null, { timeout: 2000 }).catch(() => ok(false, `[${tag}] digest did not collapse`));
		await page.click('#digest [data-dgdismiss]'); await page.waitForSelector('#digest', { state: 'hidden' });

		const title0 = await page.locator('#appTitle').innerText(); // board switcher: the title is the menu
		ok(!(await page.locator('#bsum').evaluate((e) => e.inert)), `[${tag}] two boards: title should be a button`);
		await page.click('#bsum');
		await visible('#bbody .bi', 'board list');
		ok((await page.locator('#bbody .bi[data-bd]').count()) === 4 && (await page.locator('#bbody .bi[data-bact]').count()) === 2, `[${tag}] board list: 2 boards + All boards + New board, then Archive / Delete board (CORE-170: sign-in off offers them): ${JSON.stringify(await page.locator('#bbody .bi').allInnerTexts())}`);
		ok((await page.locator('#bbody [aria-current=true]').innerText()).includes(title0), `[${tag}] current board not marked`);
		await noOverflow('board list');
		await page.keyboard.press('Escape');
		ok(!(await page.locator('#bpanel').evaluate((e) => e.open)), `[${tag}] Escape should close the board list`);
		if (w > 600) { await page.keyboard.press('Shift+B'); ok(await page.locator('#bpanel').evaluate((e) => e.open), `[${tag}] Shift+B should open the board list`); await page.keyboard.press('Escape'); }
		{ // UI-102: a board that fails to open says "Can't open" with the server's reason (a down database is not a config error)
			const off = await stub(page, '**/api/boards', async (r) => { const res = await real(r), j = await res.json(); j.push({ id: 'zdown', title: 'Payments', error: 'database unreachable: connection refused (postgres://db:5432)', open: 0, ready: 0 }); await rewrite(r, res, j); });
			await page.reload(); await page.waitForSelector('#board .card'); await page.click('#bsum'); await visible('#bbody .bi', 'board list');
			const b = await page.evaluate(() => { const x = [...document.querySelectorAll('#bbody .bi')].find((e) => e.dataset.bd === 'zdown'), d = x && document.getElementById(x.getAttribute('aria-describedby')), m = d?.querySelector('.bmsg'); return x && { tag: x.querySelector('.bx')?.textContent, next: d?.querySelector('.bnext')?.textContent, msg: m?.textContent, whole: m && m.scrollHeight <= m.clientHeight + 1 && m.scrollWidth <= m.clientWidth + 1, retry: !!d?.querySelector('[data-bretry=zdown]'), old: /config error/.test(x.textContent) }; });
			ok(b && b.tag === 'Can’t open' && /database unreachable/.test(b.msg) && b.whole && /did not answer/.test(b.next) && b.retry && !b.old, `[${tag}] UI-102/UI-125: a broken board reads "Can't open", a plain next step, the whole reason and Retry: ${JSON.stringify(b)}`);
			await noOverflow('board list with a broken board');
			{ // UI-125: Retry asks /api/boards again with the menu still open; arrow keys reach it
				let n = 0; const onR = (r) => /\/api\/boards$/.test(r.url()) && n++; page.on('request', onR);
				await page.click('#bbody [data-bretry=zdown]');
				await page.waitForFunction(() => /Still can’t open Payments/.test(document.getElementById('toasts').textContent) && document.activeElement?.dataset?.bretry === 'zdown'); page.off('request', onR); // the toast comes after the repaint, which put focus back on Retry
				ok(n === 1 && await page.locator('#bpanel').evaluate((e) => e.open), `[${tag}] UI-125: Retry refetched the boards (${n}) and kept the menu open`);
				await page.keyboard.press('ArrowUp'); ok(await page.evaluate(() => document.activeElement?.dataset?.bd === 'zdown'), `[${tag}] UI-125: ArrowUp from Retry goes to its board`);
				await page.keyboard.press('ArrowDown'); ok(await page.evaluate(() => document.activeElement?.dataset?.bretry === 'zdown'), `[${tag}] UI-125: ArrowDown reaches Retry`);
			}
			await page.keyboard.press('Escape'); await off(); await page.reload(); await page.waitForSelector('#board .card');
		}
		// UI-74: the switch happens in the page: no reload, no /api/boards; filters drop as a reload did (search and URL params gone); Back returns
		const boardsReq = []; const onB = (r) => /\/api\/boards$/.test(r.url()) && boardsReq.push(r.url()); page.on('request', onB);
		const needsReq = []; const onN = (r) => /\/api\/needs/.test(r.url()) && needsReq.push(r.url()); // API-18 after a switch: the new board's needs
		await page.fill('#q', 'smoke'); await page.waitForFunction(() => /[?&]q=smoke/.test(location.search));
		await page.evaluate(() => { window.__noReload = 1; });
		page.on('request', onN);
		await page.click('#bsum');
		await page.waitForFunction(() => document.activeElement.classList.contains('bi')); // the list focuses the current board
		await page.keyboard.press('ArrowDown'); await page.keyboard.press('Enter'); // focus starts on the current board, so Down = the other one
		await page.waitForURL(/board=zsecond/);
		await page.waitForFunction(() => document.getElementById('appTitle').textContent === 'Second board');
		await page.waitForSelector('#board .card', { state: 'attached' });
		ok(await page.evaluate(() => window.__noReload === 1), `[${tag}] a board switch should not reload the page`);
		ok(await page.evaluate(() => !/[?&]q=/.test(location.search) && document.getElementById('q').value === ''), `[${tag}] the search should drop on a switch, as a reload did`);
		ok(await page.evaluate(() => !document.querySelector('#board .card[data-open^="SM-"]') && !!document.querySelector('#board .card[data-open^="ZQ-"]')), `[${tag}] the second board shows its own tickets, none of the first`);
		ok((await page.locator('#bbody [aria-current=true]').textContent()).includes('Second board'), `[${tag}] the menu marks the new board`);
		ok(needsReq.length > 0 && needsReq.every((u) => new URL(u).searchParams.get('board') === 'zsecond'), `[${tag}] after a switch /api/needs should ask board=zsecond: ${needsReq}`);
		{ // UI-126: Back moves the address first, then switchBoard waits for meta; a render in that wait (here a poll that finds the left board changed) once wrote that board's view over the entry, dropping q=smoke
			const mGate = await gate(page, '**/meta'), metaAsked = page.waitForRequest((r) => /\/meta$/.test(r.url()));
			await page.goBack(); // Back: the previous board, with the URL it had (the search came back from it)
			await metaAsked;
			const zid = JSON.parse(cliB('create', '--prefix', 'ZQ', '--title', 'changed while Back waits')).id;
			await Promise.all([page.waitForResponse((r) => /\/api\/b\/zsecond\/tickets$/.test(r.url())), page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))]);
			await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => setTimeout(r)))); // the poll painted
			ok(await page.evaluate(() => /[?&]q=smoke/.test(location.search)), `[${tag}] UI-126: a render while Back waits for meta rewrote the address: ${await page.evaluate(() => location.search)}`);
			await mGate.off(); cliB('delete', zid);
		}
		await page.waitForFunction((t) => document.getElementById('appTitle').textContent === t, title0);
		await page.waitForFunction(() => /[?&]q=smoke/.test(location.search) && document.getElementById('q').value === 'smoke');
		await page.waitForSelector('#board .card', { state: 'attached' });
		await page.goForward(); await page.waitForFunction(() => document.getElementById('appTitle').textContent === 'Second board');
		{ // BUG-1: Back then Forward while Back's switch waits for meta: popstate once compared the address with the shown board (still this one), so Back's switch landed on the first board while the address named this one
			const mGate = await gate(page, '**/meta'), metaAsked = page.waitForRequest((r) => /\/meta$/.test(r.url()));
			await page.goBack(); await metaAsked; await page.goForward();
			await mGate.off(); await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => setTimeout(r, 50)))); // the held switch had its chance to land
			const at = await page.evaluate(() => ({ addr: new URLSearchParams(location.search).get('board'), shown: document.getElementById('appTitle').textContent, cur: document.querySelector('#bbody [aria-current=true]')?.dataset.bd }));
			ok(at.addr === 'zsecond' && at.cur === 'zsecond' && at.shown === 'Second board', `[${tag}] BUG-1: Back then Forward before meta answered: the address and the shown board disagree: ${JSON.stringify(at)}`);
		}
		await page.click('#bsum'); await page.click('#bbody [data-bd="example"]'); // and back
		await page.waitForFunction((t) => document.getElementById('appTitle').textContent === t, title0);
		await page.waitForSelector('.card', { state: 'attached' });
		ok(await page.evaluate(() => window.__noReload === 1 && document.getElementById('q').value === ''), `[${tag}] switching back stays in the page, search dropped`);
		page.off('request', onB); page.off('request', onN); ok(!boardsReq.length, `[${tag}] a board switch should not ask /api/boards: ${boardsReq.length}`);
		await page.evaluate(() => document.getElementById('kbBtn').click()); // hidden at <=600px (no keyboard there), so click it directly
		await visible('#kb', 'shortcuts sheet from the hint');
		ok((await page.locator('#kb').innerText()).includes('Shift'), `[${tag}] ? sheet should mention Shift-click select`);
		const sp = await browser.newPage({ viewport: { width: w, height: h } }); // fresh page: an unknown board names itself
		await sp.goto(base + '?board=nope');
		ok(await sp.waitForSelector('#toasts .toast:has-text("nope")', { timeout: 3000 }).then(() => true, () => false), `[${tag}] an unknown board's toast should name it`);
		await sp.close();
		await page.keyboard.press('Escape');
		{ // command palette (UI-44): Ctrl+K, an id, Enter opens that ticket; Esc closes the palette and nothing else
			const tid = await page.locator('#board .card[data-open]').first().getAttribute('data-open');
			await page.keyboard.press('Control+k'); await visible('#cmdk', 'command palette');
			await page.keyboard.type(tid.toLowerCase());
			ok((await page.locator('#cmdL [role=option]').first().innerText()).startsWith(tid), `[${tag}] palette: the typed id comes first`);
			await page.keyboard.press('Enter');
			await page.waitForFunction((i) => !document.getElementById('drawer').hidden && location.hash === '#' + i, tid);
			ok(await page.locator('#cmdk').isHidden(), `[${tag}] palette closes after running`);
			await page.keyboard.press('Control+k'); await visible('#cmdk', 'palette over the drawer');
			ok((await page.locator('#cmdL').innerText()).includes(`Move ${tid} to`), `[${tag}] palette offers the open ticket's status moves`);
			{ // UI-93: every command with a one-key shortcut shows it as <kbd>, the same key the ? sheet shows (both read KEYS)
				const sheet = Object.fromEntries(await page.locator('#kb kbd[data-k]').evaluateAll((ks) => ks.map((k) => [k.dataset.k, k.textContent])));
				const rows = await page.locator('#cmdL [role=option]').evaluateAll((os) => os.map((o) => [o.querySelector('.ct').textContent, [...o.querySelectorAll('.ck kbd')].map((k) => k.textContent).join(' ')]));
				const want = { 'New ticket': sheet.new, 'Go to Graph': sheet.graph, 'Go to Docs': sheet.docs, 'Go to Map': sheet.map, 'Go to Roadmap': sheet.roadmap, 'Show as list': sheet.list, [`Move ${tid} to Done`]: sheet.done, 'Priority: P1': sheet.prio + ' 1' };
				const got = Object.fromEntries(rows);
				ok(sheet.new === 'n' && sheet.graph === 'g' && Object.entries(want).every(([l, k]) => !(l in got) || got[l] === k) && got['New ticket'] === 'n' && got['Go to Graph'] === 'g', `[${tag}] UI-93: palette rows show the ? sheet's keys: ${JSON.stringify(rows)}`);
			}
			await page.keyboard.press('Escape');
			ok(await page.locator('#cmdk').isHidden() && !(await page.locator('#drawer').isHidden()), `[${tag}] Esc closes only the palette`);
			await page.keyboard.press('Escape');
		}
		{ // search (UI-11): a match count, and an exact id + Enter opens that ticket; the search stays
			const tid = await page.locator('#board .card[data-open]').first().getAttribute('data-open');
			await page.fill('#q', tid.toLowerCase());
			await page.waitForFunction((i) => !document.getElementById('qn').hidden && document.getElementById('qn').textContent.includes('Enter opens ' + i), tid);
			ok(/^\d+ match(es)?|^No matches/.test(await page.locator('#qn').textContent()), `[${tag}] search shows a match count`);
			await noOverflow('search with a match count');
			await page.press('#q', 'Enter');
			await page.waitForFunction((i) => !document.getElementById('drawer').hidden && location.hash === '#' + i, tid);
			ok(await page.inputValue('#q') === tid.toLowerCase(), `[${tag}] the search stays after Enter opens the ticket`);
			await page.keyboard.press('Escape');
			await page.fill('#q', 'zzz-no-such-words');
			await page.waitForFunction(() => document.getElementById('qn').textContent === 'No matches');
			await page.press('#q', 'Enter'); ok(await page.locator('#drawer').isHidden(), `[${tag}] Enter on words that are no id opens nothing`);
			await page.fill('#q', ''); await page.waitForFunction(() => document.getElementById('qn').hidden);
		}
		{ // peek (UI-51): a ticket drawer has no scrim, j steps to the next ticket, the edit form is still modal
			const ids = await page.evaluate(() => [...new Set([...document.querySelectorAll('#board .card[data-open]')].filter((c) => c.offsetParent).map((c) => c.dataset.open))]);
			if (ids.length > 1) {
				await page.click(`#board .card[data-open="${ids[0]}"]`); await page.waitForFunction((i) => location.hash === '#' + i, ids[0]);
				ok(await page.locator('#scrim').isHidden(), `[${tag}] a ticket drawer is a peek: no scrim`);
				ok(await page.locator('#dTitle').count() === 1 && (await page.locator('.props dt').count()) >= 1, `[${tag}] Details are label / value rows`);
				await page.evaluate(() => document.activeElement.blur()); await page.keyboard.press('j');
				await page.waitForFunction((i) => location.hash === '#' + i, ids[1]);
				await page.click('[data-edit]'); ok(!(await page.locator('#scrim').isHidden()), `[${tag}] the edit form stays modal`);
				await page.keyboard.press('Escape'); await page.keyboard.press('Escape');
			}
		}
		{ // list layout (UI-49): l switches, a row opens its ticket, the URL keeps it, l switches back
			await page.keyboard.press('l'); await page.waitForSelector('#board.list .lrow');
			ok(/layout=list/.test(page.url()), `[${tag}] list layout should be in the URL`);
			const rid = await page.locator('#board .lrow').first().getAttribute('data-open');
			await page.click(`#board .lrow[data-open="${rid}"]`);
			await page.waitForFunction((i) => !document.getElementById('drawer').hidden && location.hash === '#' + i, rid);
			await page.keyboard.press('Escape');
			await page.keyboard.press('l'); await page.waitForSelector('#board:not(.list) .card');
			ok(!/layout=list/.test(page.url()), `[${tag}] columns again, the URL drops layout`);
		}
		if (w > 1100) { // an empty column (not To do) is a thin strip, still a drop target (UI-47)
			const thin = await page.evaluate(() => [...document.querySelectorAll('#board .col')].map((c) => [c.dataset.col, c.querySelectorAll('.card').length, Math.round(c.getBoundingClientRect().width)]));
			ok(thin.every(([k, n, wd]) => k === 'todo' || n > 0 || wd <= 60), `[${tag}] empty columns should be strips: ${JSON.stringify(thin)}`);
		}

		if (w >= 1100) { // one header row: the first column starts near the top of the page
			const top = await page.evaluate(() => document.querySelector('.col').getBoundingClientRect().top + scrollY);
			ok(top < 200, `[${tag}] header should be one row, the first column starts at ${top}px`);
		}
		await page.click('[data-view="graph"]');
		await visible('#graph', 'graph canvas');
		await noOverflow('graph');
		await page.click('[data-view="docs"]');
		await visible('#dStage .dn', 'docs strip node'); // #dSvg (edges) is display:none on mobile by design
		if (w > 600) await visible('#dSvg', 'docs strip svg');
		await noOverflow('docs');
		{ // Docs view bands: one band per rule, the doc a second tag sends is an "also here" row, a ticket shows its tags and what its agent gets
			await visible('#dD .dband[data-band="tag:api"]', 'tag band');
			{ // UI-65: the docs an earlier band lists are one line of chips with the full path; an entry the board already sends is marked "can go"
				const ch = await page.locator('#dD .dband[data-band="tag:sec"] .gchip').evaluateAll((cs) => cs.map((c) => c.querySelector('.gp').textContent).sort());
				ok(ch.join('|') === ['AGENT_POLICY.md', 'docs/a-rather-long-folder-name/with-another-nested-folder/and-a-long-file-name-to-wrap.md', 'docs/sec.md'].sort().join('|'), `[${tag}] docs: the sec band lists its repeats as full-path chips: ${ch.join('|')}`);
				const cg = page.locator('#dD .dband[data-band="tag:sec"] .gchip .dwarn');
				ok(await cg.count() === 1 && (await cg.innerText()).trim().toLowerCase() === 'can go' && (await cg.getAttribute('title')).includes("board's docs"), `[${tag}] docs: the board doc listed again under a tag is a short "can go" label with the reason in its tooltip`);
				ok(await page.locator('#dD [data-n="d:AGENT_POLICY.md#agent-policy-example"] .dwarn', { hasText: 'can go' }).count() === 1, `[${tag}] docs: a section of a doc the board sends whole can go too`);
				ok(await page.locator('#dD .dband[data-band="tag:api"] [data-n^="d:docs/sec.md"] .dwarn').count() === 0, `[${tag}] docs: a doc the board does not send is not marked`);
				ok(await page.locator('#dD .dband[data-band="tag:idle"].shut').count() === 1 && (await page.locator('#dD .dband[data-band="tag:idle"] em').innerText()).includes('no open ticket uses it'), `[${tag}] docs: a tag no open ticket has starts collapsed and says why`);
				await page.click('[data-dshut="a:tag:idle"]');
				await page.waitForFunction(() => !document.querySelector('#dD .dband[data-band="tag:idle"]').classList.contains('shut'));
				ok(await page.evaluate(() => JSON.parse(localStorage.getItem('docsOpen.example') || '[]').includes('a:tag:idle')), `[${tag}] docs: opening an unused band is remembered`);
				await page.click('[data-dshut="a:tag:idle"]');
				await page.waitForFunction(() => document.querySelector('#dD .dband[data-band="tag:idle"]').classList.contains('shut'));
			}
			ok(await page.locator('[data-dsel="t:UI-2"] .dtg').count() === 2, `[${tag}] docs: UI-2 should show its two tags`);
			{ const tb = page.locator('[data-dsel="t:UI-2"] .tag.warn', { hasText: 'too big' }); ok(await tb.innerText() === '1 too big' && (await tb.getAttribute('title')).includes('docs/big.md'), `[${tag}] docs: UI-2's row says 1 too big and names docs/big.md`); }
			ok((await page.locator('#dProb').innerText()).includes('1 doc too big to send'), `[${tag}] docs: big.md is over the 2k budget`);
			await visible('#dD .dband[data-band="component"]', 'From the Map band'); // UI-2 maps to api + web-ui: their notes are in its context
			ok((await page.locator('#dD .dband[data-band="component"] .bn').innerText()) === 'From the Map', `[${tag}] docs: the component band reads From the Map`);
			ok((await page.locator('#dD [data-n="d:docs/mech.md#combat"]').innerText()).includes('section'), `[${tag}] docs: a path#heading entry is a section row`);
			{ const im = page.locator('#dD [data-n="d:docs/pick.png"]'); ok((await im.getAttribute('class')).includes('img') && (await im.innerText()).includes('image · path sent'), `[${tag}] docs: an image is a path, not broken`); }
			ok((await page.locator('#dProb .dbud').innerText()).includes('≈500 tokens') && (await page.getAttribute('#dProb .dbud', 'title')).includes('2,000 characters'), `[${tag}] docs: the budget reads as estimated tokens, exact characters in the tooltip`);
			ok(await page.evaluate(() => [...document.querySelectorAll('#dD .dband[data-band="ticket"] .bn')].every((b) => b.textContent === 'Picked per ticket')), `[${tag}] docs: the ticket band reads Picked per ticket`);
			{ // UI-91: no chip says 0 (the all-clear ones are one muted line); the legend is folded under "How to read this view", its state remembered in this browser
				const chips = await page.locator('#dProb [data-dprob]').allInnerTexts(), dok = await page.locator('#dProb .dok').allInnerTexts();
				ok(chips.length && chips.every((t) => !/^(⚠ )?0 /.test(t)) && dok.length <= 1 && dok.every((t) => t.startsWith('✓ ')), `[${tag}] UI-91: docs chips only for problems with a count, one all-clear line: ${chips.join(' / ')} | ${dok.join()}`);
				const how = page.locator('#docsWrap details[data-how="docs"]'), leg = page.locator('#docsWrap details[data-how="docs"] .dleg');
				ok(!(await how.evaluate((d) => d.open)) && await leg.isHidden() && (await how.locator('summary').innerText()) === 'How to read this view', `[${tag}] UI-91: docs legend starts folded`);
				const kept = (v) => page.waitForFunction((x) => localStorage.getItem('how.docs') === x, v, { timeout: 2000 }).then(() => true, () => false); // the toggle event comes a task after the click
				await how.locator('summary').click(); await leg.waitFor();
				ok(await kept('true'), `[${tag}] UI-91: opening the docs legend is remembered`);
				await how.locator('summary').click(); await leg.waitFor({ state: 'hidden' });
				ok(await kept('false'), `[${tag}] UI-91: closing it is remembered too`);
			}
			{ // UI-77: skills are a pointer band of their own (last), outside the budget: a size, never "too big", never counted in the ticket's row
				const sr = page.locator('#dD .dband[data-band="skill"] [data-n="d:skills/review/SKILL.md"]');
				ok((await page.locator('#dD .dband[data-band="skill"] .bn').innerText()) === 'Skills' && (await sr.getAttribute('class')).includes(' sk'), `[${tag}] docs: the Skills band lists the ticket's skill`);
				ok(!(await sr.innerText()).includes('too big') && !(await sr.locator('.szw.big').count()) && (w <= 700 || (await sr.innerText()).includes('not inlined')), `[${tag}] docs: a skill bigger than the budget is not "too big": ${await sr.innerText()}`);
				ok((await page.locator('#dD .dband:last-child').getAttribute('data-band')) === 'skill', `[${tag}] docs: the Skills band comes last`);
				await page.click('[data-dsel="t:API-2"]'); await page.waitForSelector('#dT .dctx .dskh');
				ok((await page.locator('#dT .dctx .dskh').innerText()).startsWith('Skills') && (await page.locator('#dT .dsk .dcard').innerText()).includes('skills/review/SKILL.md') && !(await page.locator('#dT .cbar i').evaluateAll((xs) => xs.some((x) => (x.title || '').includes('SKILL')))), `[${tag}] docs: API-2's preview lists its skill under Skills, outside the budget bar`);
				await noOverflow('docs preview with skills');
			}
			{ // CORE-95: + New doc writes a doc; the viewer's Edit saves it with If-Match; a save that lost a race (409) keeps the draft, shows the text saved since, and the next Save goes through
				const p = `docs/smoke-${w}.md`, f = join(root, 'example', p);
				await page.click('[data-docnew]'); await page.waitForSelector('#docPath');
				await page.fill('#docPath', p); await page.fill('#docTa', '# Smoke\n\none\n');
				await page.keyboard.press('Control+Enter'); await page.waitForSelector('#docv:not([hidden]) .body');
				ok((await readFile(f, 'utf8')) === '# Smoke\n\none\n', `[${tag}] docs: + New doc created ${p}`);
				await page.click('#docv [data-docedit]'); await page.waitForSelector('#docTa');
				ok((await page.inputValue('#docTa')) === '# Smoke\n\none\n', `[${tag}] docs: Edit opens the doc's text`);
				await page.fill('#docTa', '# Smoke\n\nmine\n');
				await writeFile(f, '# Smoke\n\ntheirs\n'); // someone saved it since
				await page.click('#docEd button[type=submit]'); await page.waitForSelector('#docEd .dthey');
				ok((await page.inputValue('#docTa')).includes('mine') && (await page.locator('#docEd .dthey pre').innerText()).includes('theirs'), `[${tag}] docs: a 409 keeps the draft and shows the newer text`);
				await noOverflow('doc editor after a conflict');
				for (let i = errs.length - 1; i >= 0; i--) if (errs[i].includes('status of 409')) errs.splice(i, 1); // the browser logs the 409 this step provoked
				await page.click('#docEd button[type=submit]'); await page.waitForSelector('#docv:not([hidden]) .body');
				ok((await readFile(f, 'utf8')) === '# Smoke\n\nmine\n', `[${tag}] docs: Save after the conflict replaces the newer text`);
				await page.click('[data-docclose]'); await rm(f);
			}
			await page.click('[data-dsel="t:UI-2"]');
			await page.waitForSelector('#dT .dctx h3');
			const ctx = await page.locator('#dT .dctx').innerText();
			ok(ctx.includes('What an agent gets for UI-2') && ctx.includes('Too big: path only') && ctx.includes('Sent'), `[${tag}] docs: UI-2's preview should say what is sent and what is not: ${ctx.slice(0, 200)}`);
			{ // UI-64 (owner decision 2026-11-16): a doc did not fit, so the bar spans what everything needs: hatched parts past the sent ones, a tick at today's budget, ONE label with the number to set
				const fit = await page.locator('#dT .dfit').innerText();
				const n = +(fit.match(/^Needs ≈[\d.]+k? tokens, the budget is ≈[\d.]+k? · set context_budget to (\d+) characters$/) || [])[1];
				ok(await page.locator('#dT .dfit').count() === 1 && n > 2000, `[${tag}] docs: UI-2's preview labels the budget at which everything fits: ${fit}`);
				ok(await page.locator('#dT .cbar i.x').count() >= 1 && await page.locator('#dT .cbw .ctk').count() === 1, `[${tag}] docs: the bar shows the docs that did not fit as hatched parts and a tick at the budget`);
				ok(((await page.getAttribute('#dT .cbar', 'aria-label')) || '').includes('more needed to send everything'), `[${tag}] docs: the bar says in words how much more everything needs`);
			}
			if (w > 600) ok(await page.locator('#dSvg path.s').count() >= 2, `[${tag}] docs: the selected ticket draws a line into each band it reaches`);
			{ // AI-14 (design C): a doc too big to send folds out its headings with size bars; tick two, Send, both are in the preview; Undo takes them back
				await page.locator('#dT .dsb.pk').first().click(); await page.waitForSelector('#dT .dsec .dsr'); const sec = page.locator('#dT .dsec').first(); // Pick sections sits in the doc's head (owner, 2026-11-17)
				const hs = await sec.locator('.dsr').evaluateAll((rs) => rs.map((r) => r.querySelector('.dst span').firstChild.textContent.trim() + (r.querySelector('input').disabled ? '!' : '')));
				ok(hs.join('|') === 'Big!|Part one!|Part two|Part three', `[${tag}] docs: the fold lists big.md's headings, the ones over the budget disabled: ${hs.join('|')}`);
				await sec.locator('.dsr', { hasText: 'Part two' }).locator('input').check();
				await page.locator('#dT .dsec').first().locator('.dsr', { hasText: 'Part three' }).locator('input').check();
				await page.click('#dT [data-dsecgo]');
				await page.waitForFunction(() => { const c = document.querySelector('#dT .dctx')?.innerText || ''; return [...document.querySelectorAll('#dT .dsc')].map((x) => x.textContent).join('|') === 'Part two|Part three'; }, null, { timeout: 8000 }).catch(() => ok(false, `[${tag}] docs: the two ticked sections are not one big.md row with two chips in UI-2's preview`));
				ok((await page.locator('#dT .dsec summary').first().innerText()) === 'Change sections' && (await page.locator('#dT .dcard .dsrc.k-ticket').count()) >= 1, `[${tag}] docs: a doc with picked sections is a ticket card + Change sections`);
				await page.click('#toasts button:has-text("Undo")');
				await page.waitForFunction(() => { const c = document.querySelector('#dT .dctx')?.innerText || ''; return c.includes('big.md') && !document.querySelector('#dT .dsc'); }, null, { timeout: 8000 }).catch(() => ok(false, `[${tag}] docs: Undo did not take the sections back`)); await page.waitForSelector('#toasts :text("docs restored")'); // Undo's reload is done
			}
			{ // UI-72: a doc that did not fit gets "Didn't fit" under its head and Pick sections IN the head, where a sent doc's Sections button is (owner, 2026-11-17)
				const card = page.locator('#dT .dcard:has(.dstrip)').first();
				ok((await card.locator('.dstrip').innerText()).includes("Didn't fit") && (await card.locator('.dstrip .s.out').innerText()).includes('path only') && !(await card.locator('.dch .s').count()) && (await card.locator('.dch .dsb.pk').innerText()).includes('Pick sections') && !(await card.locator('.dstrip button, .dstrip .dsb').count()), `[${tag}] docs: a doc that did not fit has Pick sections in its head and, below, ONE line with its status ("Too big: path only") and "Didn't fit", with no button in it`);
			}
			{ // UI-72: a doc with no headings that did not fit says what to do instead; a sent doc with 2+ headings gets a quiet Sections button
				await writeFile(join(root, 'example/docs/plain.txt'), 'plain notes with no headings '.repeat(100));
				await writeFile(join(root, 'example/docs/mid.md'), ['# Mid', '## One', 'y'.repeat(400), '## Two', 'z'.repeat(400)].join(String.fromCharCode(10)));
				await writeFile(join(root, 'example/docs/small.md'), ['# Small', '## A', 'a', '## B', 'b'].join(String.fromCharCode(10))); // UI-75: small, 2+ headings
				await writeFile(join(root, 'example/docs/one.md'), ['# One heading', 'text'].join(String.fromCharCode(10))); // 1 heading: nothing to pick
				const nid = JSON.parse(cli('create', '--prefix', 'DOC', '--title', 'sections trigger', '--json', JSON.stringify({ docs: ['docs/mid.md', 'docs/plain.txt', 'docs/small.md', 'docs/one.md'] })).toString()).id;
				await page.click('[data-drefresh]'); await page.waitForSelector(`[data-dsel="t:${nid}"]`); await page.click(`[data-dsel="t:${nid}"]`);
				await page.waitForSelector('#dT .dctx .dstrip');
				ok((await page.locator('#dT .dstrip').innerText()).includes('no headings to pick from'), `[${tag}] docs: a doc with no headings that did not fit says so`);
				const sb = await page.locator('#dT .dsb').evaluateAll((bs) => bs.map((b) => b.dataset.dsecopen.split('|')[1]).sort().join(','));
				ok(sb === 'docs/mid.md,docs/small.md' && !(await page.locator('#dT .dsec').count()), `[${tag}] docs: a quiet Sections button on mid.md (big) and small.md (UI-75: small, 2 headings), none on one.md (1 heading), folds closed: ${sb}`);
				await page.click('#dT .dsb[data-dsecopen$="|docs/mid.md"]'); await page.waitForSelector('#dT .dsec .dsr');
				ok((await page.locator('#dT .dsb[data-dsecopen$="|docs/mid.md"]').getAttribute('aria-expanded')) === 'true' && (await page.locator('#dT .dsec .dsr').count()) === 3, `[${tag}] docs: the Sections button opens mid.md's tree`);
				await page.click('#dT .dsb[data-dsecopen$="|docs/small.md"]');
				await page.waitForFunction(() => document.querySelectorAll('#dT .dsec .dsr').length === 6, null, { timeout: 5000 }).catch(() => ok(false, `[${tag}] docs: small.md's Sections button did not open its 3 headings (UI-75)`));
				await page.click(`[data-dsel="t:${nid}"]`); cli('delete', nid); await page.click('[data-drefresh]'); await page.waitForFunction((id) => !document.querySelector(`[data-dsel="t:${id}"]`), nid);
				await page.click('[data-dsel="t:UI-2"]'); await page.waitForSelector('#dT .dctx .dcard');
			}
			{ // UI-66: a ticket without docs is offered a doc that names what it touches, with the reason; Add puts it on the ticket, Undo takes it off
				ok((await page.locator('#dProb').innerText()).includes('could get a doc'), `[${tag}] docs: the problem strip counts tickets that could get a doc`);
				ok(await page.locator('[data-dsel="t:DOC-1"] .tag.sug').count() === 1, `[${tag}] docs: DOC-1's row says a doc is suggested`);
				await page.click('[data-dsel="t:DOC-1"]'); await page.waitForSelector('#dT .dsug');
				const sug = await page.locator('#dT .dsug').innerText();
				ok(sug.includes('Names scripts/release.sh in a heading') && !sug.includes('misc.md'), `[${tag}] docs: the suggestion says why, and a passing folder mention is not suggested: ${sug.slice(0, 200)}`);
				await page.click('#dT .dsug [data-path="docs/release.md"]');
				await visible('#toasts .toast:has-text("Added docs/release.md")', 'added toast');
				await page.waitForFunction(() => !document.querySelector('[data-dsel="t:DOC-1"] .tag.sug') && !document.querySelector('#dT .dsug'));
				ok(JSON.parse(cli('get', 'DOC-1')).docs.includes('docs/release.md'), `[${tag}] docs: Add saved the doc on DOC-1`);
				await page.click('#toasts .toast:has-text("Added docs/release.md") button');
				await page.waitForFunction(() => document.querySelector('[data-dsel="t:DOC-1"] .tag.sug') && document.querySelector('#dT .dsug'), null, { timeout: 8000 }).catch(() => ok(false, `[${tag}] docs: Undo did not bring the suggestion back`));
				ok(!(JSON.parse(cli('get', 'DOC-1')).docs || []).includes('docs/release.md'), `[${tag}] docs: Undo took it off`);
				// a doc bigger than the budget with headings comes after the ones that fit, marked, and its button opens the section picker
				const rows = await page.locator('#dT .dsug .dcard').evaluateAll((cs) => cs.map((c) => c.querySelector('.dl').textContent + (c.classList.contains('bad') ? '!' : '') + '|' + (c.querySelector('.dsc.out')?.textContent || '') + '|' + c.querySelector('[data-dadd]').textContent));
				ok(rows.join(' / ') === 'docs/release.md||Add to DOC-1 / docs/releasing.md!|too big: pick sections|Pick sections', `[${tag}] docs: release.md fits and comes first, releasing.md is too big (red mark, Pick sections), flat.md (no headings) is not offered: ${rows.join(' / ')}`);
				await page.click('#dT .dsug [data-path="docs/releasing.md"]');
				await page.waitForSelector('#dT .dsec.miss[open] .dsr', { timeout: 8000 }).catch(() => ok(false, `[${tag}] docs: Pick sections did not open releasing.md's section tree`));
				ok((await page.locator('#dT .dcard:has(.dsec.miss[open]) .dstrip').innerText()).includes("Didn't fit") && (await page.locator('#dT .dcard:has(.dsec.miss[open]) .dsb.pk').getAttribute('aria-expanded')) === 'true' && (await page.locator('#dT .dsec.miss[open] .dsr').count()) === 3, `[${tag}] docs: the picker is the usual "Didn't fit" fold with releasing.md's 3 headings`);
				ok(JSON.parse(cli('get', 'DOC-1')).docs.includes('docs/releasing.md'), `[${tag}] docs: Pick sections put releasing.md on DOC-1`);
				{ // the sections that name scripts/release.sh start ticked, so the picker shows why the doc was offered
					const ticked = await page.locator('#dT .dsec.miss[open] input[data-dsbox]:checked').evaluateAll((xs) => xs.map((x) => x.value).join(','));
					ok(ticked === 'scripts-release-sh' && (await page.locator('#dT .dsec.miss[open] .sugpk').innerText()).includes('scripts/release.sh') && (await page.locator('#dT .dsec.miss[open] [data-dsecgo]').innerText()) === 'Send 1 section', `[${tag}] docs: Pick sections opens with the section naming the file ticked, says so, and offers Send 1 section: ${ticked}`);
					ok(!(await page.locator('#dT .dsec.miss[open] [data-dsecreset]').count()), `[${tag}] docs: no Reset while the ticks are the suggested ones`);
					// unticking keeps the line but rewords it (owner, 2026-11-16: it must not say "ticked for you" over an empty box); Reset ticks it again
					await page.locator('#dT .dsec.miss[open] input[data-dsbox][value="scripts-release-sh"]').click();
					await page.waitForFunction(() => /^Suggested: .*Reset ticks it again/.test(document.querySelector('#dT .dsec.miss[open] .sugpk')?.textContent || ''), null, { timeout: 4000 }).catch(() => ok(false, `[${tag}] docs: unticking the suggested section did not reword the line`));
					ok(!(await page.locator('#dT .dsec.miss[open] input[data-dsbox]:checked').count()) && (await page.locator('#dT .dsec.miss[open] [data-dsecreset]').count()) === 1, `[${tag}] docs: after unticking nothing is ticked and Reset is offered`);
					await page.click('#dT .dsec.miss[open] [data-dsecreset]');
					await page.waitForFunction(() => document.querySelector('#dT .dsec.miss[open] input[data-dsbox][value="scripts-release-sh"]')?.checked && /^Ticked for you/.test(document.querySelector('#dT .dsec.miss[open] .sugpk')?.textContent || ''), null, { timeout: 4000 }).catch(() => ok(false, `[${tag}] docs: Reset did not bring the suggested tick back`));
					ok(JSON.parse(cli('get', 'DOC-1')).docs.join(',') === 'docs/releasing.md', `[${tag}] docs: unticking and Reset changed nothing on the ticket`);
				}
				await noOverflow('docs with a too-big suggestion picked');
				await page.click('#toasts .toast:has-text("Added docs/releasing.md") button');
				await page.waitForFunction(() => document.querySelector('#dT .dsug [data-path="docs/releasing.md"]'), null, { timeout: 8000 }).catch(() => ok(false, `[${tag}] docs: Undo did not bring releasing.md back as a suggestion`));
				ok(!(JSON.parse(cli('get', 'DOC-1')).docs || []).length, `[${tag}] docs: Undo took releasing.md off`);
				await noOverflow('docs with a suggestion');
				await page.click('[data-dsel="t:UI-2"]'); await page.waitForSelector('#dT .dctx .dcard');
			}
			{ // UI-66 weak matches: a ticket with no real suggestion gets at most 2 grey "weak match" cards with the reason; it is not counted as "could get a doc"
				const could = async () => ((await page.locator('#dProb').innerText()).match(/(\d+) tickets? could get a doc/) || [])[1];
				const strip = await could();
				const wid = JSON.parse(cli('create', '--prefix', 'DOC', '--title', 'release notes', '--json', JSON.stringify({ touches: ['scripts/notes.sh'] })).toString()).id;
				await page.click('[data-drefresh]'); await page.waitForSelector(`[data-dsel="t:${wid}"]`);
				ok(!(await page.locator(`[data-dsel="t:${wid}"] .tag.sug`).count()) && (await could()) === strip, `[${tag}] docs: weak matches do not tag the row or change the problem strip`);
				await page.click(`[data-dsel="t:${wid}"]`); await page.waitForSelector('#dT .dsug');
				const w = await page.locator('#dT .dsug .dcard').evaluateAll((cs) => cs.map((c) => c.classList.contains('weak') + '|' + c.querySelector('.dsrc').textContent + '|' + c.querySelector('.dsrc').title));
				ok(w.length === 2 && w.every((x) => x.startsWith('true|weak match|Only names the folder scripts/')) && (await page.locator('#dT .dsug h4').innerText()).startsWith('Weak matches'), `[${tag}] docs: 2 weak matches, grey, labelled, the reason in the tooltip: ${w.join(' / ')}`);
				ok((await page.locator('#dT .dsug .weak ul').first().innerText()).includes('Only names the folder scripts/'), `[${tag}] docs: the weak match's reason is also written under it`);
				const bg = await page.locator('#dT .dsug .dcard.weak').first().evaluate((c) => getComputedStyle(c).borderTopStyle);
				ok(bg === 'dashed', `[${tag}] docs: a suggestion card has a dashed outline (not added yet): ${bg}`);
				await noOverflow('docs with weak matches');
				await page.click('#dT .dsug .weak [data-dadd]');
				await visible(`#toasts .toast:has-text("to ${wid}")`, 'weak added toast');
				ok((JSON.parse(cli('get', wid)).docs || []).length === 1, `[${tag}] docs: Add on a weak match puts it on the ticket`);
				await page.click(`[data-dsel="t:${wid}"]`); cli('delete', wid); await page.click('[data-drefresh]'); await page.waitForFunction((id) => !document.querySelector(`[data-dsel="t:${id}"]`), wid);
				await page.click('[data-dsel="t:UI-2"]'); await page.waitForSelector('#dT .dctx .dcard');
			}
			await noOverflow('docs with a preview');
			await page.keyboard.press('Escape');
			await page.waitForFunction(() => !document.querySelector('#dT .dctx'));
			// a server started before this page (no `rules` / `budget` in /knowledge) says "restart it" instead of hanging on "Reading docs"
			const offK = await stub(page, /\/knowledge\?suggest=0$/, async (r) => { const res = await real(r); const j = await res.json(); delete j.rules; delete j.budget; await rewrite(r, res, j); });
			await page.click('[data-drefresh]');
			await page.waitForFunction(() => (document.querySelector('#dT')?.textContent || '').includes('older than this page'));
			await offK();
			await page.click('[data-drefresh]');
			await visible('#dD .dband[data-band="tag:api"]', 'tag band after a restart');
			// collapse + search: a collapsed band keeps its header (lines end there), a search opens a collapsed group holding a match, Esc clears it
			await page.click('[data-dshut="a:tag:api"]');
			await page.waitForFunction(() => document.querySelector('#dD .dband[data-band="tag:api"]')?.classList.contains('shut'));
			ok(await page.locator('#dD .dband[data-band="tag:api"] ol').count() === 0, `[${tag}] docs: a collapsed band hides its rows`);
			ok((await page.locator('#dD .dband[data-band="tag:api"] .dwarn').innerText()) === '1 too big', `[${tag}] docs: a collapsed band keeps its too-big warning`);
			if (w > 600) ok(await page.locator('#dSvg path').count() > 0, `[${tag}] docs: lines still reach a collapsed band's header`);
			await page.click('[data-dshut^="p:"]');
			await page.waitForFunction(() => document.querySelectorAll('#dT .dgrp.shut').length === 1);
			await page.click('[data-drefresh]');
			await page.waitForFunction(() => document.querySelectorAll('#dT .dgrp.shut').length === 1 && document.querySelector('#dD .dband.shut'));
			await page.click('#dShutAll'); // some open -> collapse all
			await page.waitForFunction(() => !document.querySelector('#dStage [data-dshut][aria-expanded="true"]') && document.querySelector('#dShutAll').textContent === 'Expand all');
			await page.locator('#dQ').blur();
			await page.keyboard.press('/');
			ok(await page.evaluate(() => document.activeElement?.id === 'dQ'), `[${tag}] docs: / focuses the Docs search`);
			await page.keyboard.type('sec.md');
			await page.waitForFunction(() => !document.querySelector('#dD .dband[data-band="tag:api"]').classList.contains('shut'));
			ok((await page.locator('#dQn').innerText()).includes('1 doc'), `[${tag}] docs: the search counts its matches`);
			ok(!(await page.locator('#dD [data-n="d:docs/sec.md"]').getAttribute('class')).includes('fade') && (await page.locator('#dD [data-n="d:docs/big.md"]').getAttribute('class')).includes('fade'), `[${tag}] docs: a match stays bright, the rest fades`);
			await noOverflow('docs search');
			await page.keyboard.press('Escape');
			await page.waitForFunction(() => document.querySelector('#dQ').value === '' && document.querySelector('#dD .dband[data-band="tag:api"]').classList.contains('shut'));
			await page.click('#dShutAll'); // all shut -> expand all, so the next pass starts open
			await page.waitForFunction(() => !document.querySelector('#dStage .shut'));
		}
		{ // Roadmap view: example has 2 milestones (v0.1 is next) and one unscheduled ticket; a milestone opens the board filtered to it
			await page.click('[data-view="roadmap"]');
			await page.waitForFunction(() => document.querySelectorAll('#roadWrap .rmi:not(.run)').length === 2);
			ok(await page.getAttribute('#viewSeg [data-view="roadmap"]', 'title') === 'Roadmap (r)', `[${tag}] Roadmap tooltip should carry its key`);
			const first = page.locator('#roadWrap .rmi').first();
			ok((await first.getAttribute('class')).includes('rnext') && (await first.getAttribute('class')).includes('open'), `[${tag}] roadmap: v0.1 is Next and starts expanded`);
			ok((await first.locator('.rbar').getAttribute('aria-label')).includes('done'), `[${tag}] roadmap: the bar says its states in words`);
			const v01s = await page.evaluate(async () => (await (await fetch('/api/tickets?milestone=v0.1')).json()).map((t) => [t.id, t.status === 'done']));
			const ids = (done) => v01s.filter((x) => x[1] === done).map((x) => x[0]).sort().join();
			const chipIds = async () => (await first.locator('.rch').evaluateAll((c) => c.map((x) => x.dataset.open))).sort().join();
			ok(await chipIds() === ids(false), `[${tag}] roadmap: open tickets as chips, Done collapsed: ${await chipIds()} vs ${ids(false)}`);
			ok((await first.locator('.rgrp h5').allInnerTexts()).some((h) => /^Done\s+\d+/.test(h)), `[${tag}] roadmap: grouped under state headings with a Done group`);
			await first.locator('[data-rmd]').click(); // Show the Done group
			ok(await chipIds() === v01s.map((x) => x[0]).sort().join(), `[${tag}] roadmap: Show adds the done tickets`);
			await first.locator('[data-rmd]').click();
			ok((await page.locator('#roadWrap .rmi.run').innerText()).includes('Unscheduled') && !(await page.locator('#roadWrap .rmi.run').getAttribute('class')).includes('open'), `[${tag}] roadmap: the unscheduled row, collapsed`);
			await page.click('#roadWrap .rmi.run [data-rmx]'); // expand: its open tickets
			await page.waitForFunction(() => document.querySelector('#roadWrap .rmi.run.open .rch'));
			await page.click('#roadWrap .rmi.run [data-rmx]'); // and collapse
			await page.waitForFunction(() => !document.querySelector('#roadWrap .rmi.run.open'));
			await noOverflow('roadmap');
			await first.locator('.rch').first().click(); // a chip opens its ticket
			await visible('#drawer #dTitle', 'ticket from a roadmap chip');
			await page.keyboard.press('Escape');
			if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/roadmap-${w}-${theme}.png` });
			await settle(); // the view cross-fade swallows pointer events
			await page.click('#roadWrap [data-msgo="v0.1"]');
			await page.waitForFunction(() => document.querySelector('#viewSeg [data-view="board"]')?.getAttribute('aria-pressed') === 'true');
			const v01 = await page.evaluate(async () => (await (await fetch('/api/tickets?milestone=v0.1')).json()).map((t) => t.id));
			const shown = await page.evaluate(() => [...new Set([...document.querySelectorAll('#board .card')].map((c) => c.dataset.open))]);
			ok(shown.length && shown.every((id) => v01.includes(id)), `[${tag}] milestone filter: ${shown} should all be in v0.1 (${v01})`);
			ok(new URL(page.url()).searchParams.get('milestone') === 'v0.1', `[${tag}] the milestone filter should be in the URL`);
			await pill('#pills [data-ms]');
			await page.waitForFunction(() => !new URL(location.href).searchParams.has('milestone'));
		}
		await page.click('[data-view="board"]');

		{ // Map view: example board has 4 component notes (docs/arch); UI-2 spans api + web-ui, DOC-1 maps to nothing
			const view = (v) => page.waitForFunction((x) => document.querySelector(`#viewSeg [data-view="${x}"]`)?.getAttribute('aria-pressed') === 'true', v);
			await page.waitForFunction(() => document.querySelector('#viewSeg [data-view="board"]')?.getAttribute('aria-pressed') === 'true');
			await page.keyboard.press('m'); await view('map'); // the shortcut
			ok(await page.getAttribute('#viewSeg [data-view="map"]', 'title') === 'Map (m)', `[${tag}] Map tooltip should carry its key`);
			await page.waitForFunction(() => document.querySelectorAll('#mapList .mc').length === 4);
			if (w > 700) {
				await visible('#mapIn .mc', 'map card');
				await settle(); // the view cross-fade swallows pointer events
				ok((await page.locator('#mapIn .mc').count()) === 4 && (await page.locator('#mapSvg .eg').count()) >= 4, `[${tag}] map: 4 cards and its edges`);
				ok((await page.locator('#mProb [data-mprob]').count()) === 1, `[${tag}] map: only problems with a count are listed (example has 1)`);
				ok((await page.locator('#mProb .dok').count()) === 0 && !(await page.locator('#mapWrap details[data-how="map"]').evaluate((d) => d.open)) && await page.locator('#mapWrap details[data-how="map"] .dleg').isHidden(), `[${tag}] UI-91: map has a problem chip (no all-clear line) and its legend starts folded`);
				ok((await page.locator('#mapSvg .eg.both').count()) === 1, `[${tag}] map: api <-> web-ui is ONE two-headed link`);
				const mid = await page.evaluate(() => { const p = document.querySelector('#mapSvg .eg.both .eh'), q = p.getPointAtLength(p.getTotalLength() / 2), m = p.getScreenCTM(); return [q.x * m.a + m.e, q.y * m.d + m.f]; }); // the curve's own midpoint: its bounding-box centre may be empty
				await page.mouse.move(mid[0], mid[1]);
				await page.waitForFunction(() => { const t = document.getElementById('mapTip').textContent; return t.includes('REST API → Web UI:') && t.includes('Web UI → REST API:'); });
				await page.mouse.move(5, 5);
				{ // UI-109: hovering a card colours its lines by direction (out jade, in plum), outlines the cards they reach, dims the rest; UI-108: nothing spills out of a card
					await page.hover('#mapIn [data-mc="api"]');
					const h = await page.evaluate(() => ({ hov: document.getElementById('mapSvg').classList.contains('hov'), o: document.querySelectorAll('#mapSvg .eg.o').length, i: document.querySelectorAll('#mapSvg .eg.i').length, all: document.querySelectorAll('#mapSvg .eg').length, nb: document.querySelectorAll('#mapIn .mc.no, #mapIn .mc.ni').length, both: document.querySelectorAll('#mapSvg .eg.o.i').length, oc: getComputedStyle(document.querySelector('#mapSvg .eg.o .ev') || document.body).stroke }));
					ok(h.hov && h.o >= 1 && h.o + h.i < h.all && h.nb >= 1 && !h.both, `[${tag}] map hover: api's lines coloured by direction, not every line: ${JSON.stringify(h)}`);
					ok(await page.isVisible('#mLeg') && /uses\s+used by\s+both ways/.test((await page.innerText('#mLeg')).replace(/\s+/g, ' ')), `[${tag}] map legend names uses / used by / both ways`);
					await page.mouse.move(5, 5);
					ok(await page.evaluate(() => !document.querySelector('#mapSvg.hov, #mapSvg .eg.o, #mapSvg .eg.i, #mapIn .mc.no, #mapIn .mc.ni')), `[${tag}] map hover: leaving the card clears the colours`);
					ok(await page.evaluate(() => [...document.querySelectorAll('#mapIn .mc')].every((b) => { const r = b.getBoundingClientRect(); return [...b.children].every((c) => { const q = c.getBoundingClientRect(); return q.top >= r.top - 1 && q.bottom <= r.bottom + 1; }); })), `[${tag}] map: every card's lines sit inside the card`);
				}
				await page.click('#mapIn [data-mc="store"]');
				await visible('#drawer #dTitle', 'map panel');
				ok((await page.locator('#drawer #dTitle').innerText()) === 'Ticket store' && (await page.locator('#drawer .mcl li').count()) >= 2, `[${tag}] map panel: title and connections`);
				ok((await page.locator('#mapIn .mc.fade').count()) === 1 && (await page.locator('#mapIn .mc.fade').getAttribute('data-mc')) === 'web-ui', `[${tag}] focus should fade only the non-neighbour`);
				await refresh(); // a poll + refetch must keep the focus
				ok((await page.locator('#mapIn .mc.on').count()) === 1, `[${tag}] focus lost over a poll`);
				await page.keyboard.press('Escape');
				ok((await page.locator('#mapIn .mc.fade').count()) === 0 && await page.locator('#drawer').isHidden(), `[${tag}] Esc should leave the focus and close the panel`);
				await settle(); // the map re-centres when the panel closes
				const m1 = await page.evaluate(() => { const p = document.querySelector('#mapSvg .eg:not(.both) .eh'), q = p.getPointAtLength(p.getTotalLength() / 2), m = p.getScreenCTM(); return [q.x * m.a + m.e, q.y * m.d + m.f]; });
				await page.mouse.move(m1[0], m1[1]); // contract tooltip of a one-way edge
				await page.waitForFunction(() => !document.getElementById('mapTip').hidden && document.getElementById('mapTip').textContent.length > 8);
				await page.click('[data-mprob="cross"]');
				ok((await page.locator('#mapIn .mc.on').count()) === 2, `[${tag}] "tickets span 2+ components" should light api + web-ui`);
				await page.keyboard.press('Escape');
				{ // zoom / pan / drag nodes
					const k = () => page.evaluate(() => +document.getElementById('mapIn').style.transform.match(/scale\(([\d.]+)/)[1]), box = (key) => page.locator(`#mapIn [data-mc="${key}"]`).boundingBox();
					await page.keyboard.press('0'); await settle();
					const k0 = await k(), sb = await page.locator('#mapStage').boundingBox();
					await page.mouse.move(sb.x + sb.width / 2, sb.y + 40); await page.mouse.wheel(0, -200);
					await page.waitForFunction((x) => +document.getElementById('mapIn').style.transform.match(/scale\(([\d.]+)/)[1] > x, k0); ok((await k()) > k0, `[${tag}] map: wheel zooms in`);
					await page.click('[data-mz="fit"]'); await settle();
					ok(Math.abs((await k()) - k0) < 0.01, `[${tag}] map: Fit restores the fitted zoom`);
					let b0 = await box('store'), x0 = b0.x + b0.width / 2, y0 = b0.y + b0.height / 2; // eslint-disable-line
					await page.mouse.move(x0, y0); await page.mouse.down(); await page.mouse.move(x0 + 3, y0); await page.mouse.up();
					await visible('#drawer #dTitle', 'map panel after a 3px wiggle'); // under the threshold it is a click
					await page.keyboard.press('Escape'); await settle();
					b0 = await box('store'); x0 = b0.x + b0.width / 2; y0 = b0.y + b0.height / 2;
					await page.mouse.move(x0, y0); await page.mouse.down(); await page.mouse.move(x0 + 60, y0 + 30, { steps: 5 }); await page.mouse.up();
					const rel = async () => { const a = await box('store'), c = await box('api'), z = await k(); return (a.x - c.x) / z; };
					const r1 = await rel(), b1 = await box('store'); ok(Math.abs(b1.x - b0.x - 60) < 3 && await page.locator('#drawer').isHidden(), `[${tag}] map: dragging a card moves it without opening it`);
					await page.reload(); await page.waitForFunction(() => document.querySelector('#viewSeg [data-view="map"]')?.getAttribute('aria-pressed') === 'true');
					await settle();
					ok(Math.abs((await rel()) - r1) < 2, `[${tag}] map: dragged position survives a reload`);
					ok(await page.evaluate(() => Object.keys(JSON.parse(localStorage.getItem(Object.keys(localStorage).find((x) => x.startsWith('mapPos.'))) || '{}')).includes('store')), `[${tag}] map: dragged position is saved`);
					await page.click('#mReset'); await settle();
					ok(await page.evaluate(() => localStorage.getItem(Object.keys(localStorage).find((x) => x.startsWith('mapPos.'))) === '{}') && await page.locator('#mReset').isDisabled(), `[${tag}] map: Reset layout clears positions`);
				}
				await page.keyboard.press('Escape');
			} else {
				ok((await page.locator('#mapList .mcon li').count()) >= 4, `[${tag}] mobile map: connections listed under each component`);
				ok(await page.locator('#mapStage').isHidden(), `[${tag}] mobile map has no canvas`);
			}
			await noOverflow('map');
			await page.evaluate(() => document.querySelector('[data-open=\"UI-2\"]').click()); await visible('#drawer .ovf', 'ticket drawer');
			await page.click('#drawer .ovf > summary'); await page.click('#drawer [data-onmap]'); await view('map');
			await page.waitForFunction(() => !document.getElementById('mNote').hidden);
			if (w > 700) ok((await page.locator('#mapIn .mc.on').count()) === 2, `[${tag}] Show on map: UI-2 should light both its components`);
			await page.click('#mNote [data-mclear]');
			ok(await page.locator('#mNote').isHidden(), `[${tag}] Clear should leave the blast radius`);
			await page.evaluate(() => document.querySelector('[data-open=\"API-2\"]').click()); await page.click('#drawer .ovf > summary'); await page.click('#drawer [data-onmap]'); await view('map');
			await visible('#drawer #dTitle', 'map panel from a ticket');
			ok((await page.locator('#drawer #dTitle').innerText()) === 'REST API', `[${tag}] Show on map: API-2 should open REST API`);
			await page.evaluate(() => document.querySelector('[data-open=\"DOC-1\"]').click());
			ok((await page.locator('#drawer [data-onmap]').count()) === 0, `[${tag}] DOC-1 maps to no component: no Show on map`);
			await page.click('#drawer [data-close]'); await page.click('[data-view="board"]'); await view('board');
		}

		await toggle('#fpanel', 'Filters panel');
		ok(await page.locator('.card .prog').count(), `[${tag}] parent progress bar missing (DOC-1 was split)`);
		await page.click('#fpanel > summary'); // Group by parent -> swimlane headings; Parent filter -> only its parts
		await page.click('[data-group="parent"]');
		ok(await page.locator('.col .lane').count(), `[${tag}] Group by parent drew no swimlanes`);
		await page.click('[data-group="none"]');
		await page.click('#parentSeg [data-parent]:not([data-parent="ALL"])');
		ok((await page.locator('.card').count()) === 2, `[${tag}] Parent filter should leave the 2 parts`);
		await pill('#pills [data-parent]');
		if (await page.evaluate(() => document.getElementById('fpanel').open)) await page.click('#fpanel > summary');
		{ // the parent's drawer lists its parts with the progress bar; a part's "Part of" link opens the parent
			await page.evaluate(() => document.querySelector('[data-open="DOC-1"]').click()); await visible('#drawer #dTitle', 'parent drawer');
			const parts = '#drawer h3:has(.prog) + ul.links';
			ok((await page.locator(`${parts} li`).count()) === 2 && await page.locator('#drawer h3 .prog').count(), `[${tag}] parent drawer should list 2 parts and a progress bar`);
			const ptitle = await page.locator('#drawer #dTitle').innerText();
			await page.click(`${parts} li button`); await page.waitForFunction((t) => document.querySelector('#drawer #dTitle')?.textContent !== t, ptitle);
			await page.click('#drawer .props [data-open="DOC-1"]'); await page.waitForFunction((t) => document.querySelector('#drawer #dTitle')?.textContent === t, ptitle);
			await noOverflow('drawer with parts');
			if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/parts-drawer-${w}-${theme}.png` });
			await page.click('#drawer [data-close]');
		}

		{ // Components: filter (explicit OR derived), Group by (two lanes), picker, bulk add, drawer chip -> Map, Map -> board
			await page.waitForFunction(() => !document.getElementById('compSeg').hidden); // /architecture has arrived
			ok((await page.getAttribute('#pillarSeg', 'title')).includes('kind of work') && (await page.getAttribute('#compSeg', 'title')).includes('parts of the system'), `[${tag}] Pillar and Component rows should explain themselves`);
			const ids = () => page.evaluate(() => [...new Set([...document.querySelectorAll('#board .card')].map((c) => c.dataset.open))].sort());
			const all = await ids();
			const fp = async () => { if (!(await page.evaluate(() => document.getElementById('fpanel').open))) await page.click('#fpanel > summary'); }; // a click outside (a pill) closes it
			await fp(); await page.click('#compSeg [data-comp="api"]');
			const api = await ids();
			ok(api.includes('API-2') && api.includes('UI-2') && !api.includes('UI-1') && api.length < all.length, `[${tag}] Component api should match derived tickets (API-2, UI-2) and not UI-1; got ${api}`);
			await page.click('#compSeg [data-comp="web-ui"]');
			ok((await ids()).includes('UI-1') && (await ids()).includes('UI-2'), `[${tag}] Component web-ui: UI-1 (explicit) and UI-2 (derived)`);
			ok((await page.locator('#pills .pill').innerText()).includes('Component: Web UI'), `[${tag}] active Component filter should be a removable pill`);
			await pill('#pills [data-comp]');
			{ const back = await ids(); ok(back.join() === all.join(), `[${tag}] removing the pill should show everything again: before ${all}; after ${back}; ${await page.evaluate(() => location.search)}`); }
			await fp(); await page.click('[data-group="component"]');
			ok((await page.locator('#board .card[data-open="UI-2"]').count()) === 2, `[${tag}] a ticket on 2 components should be in both lanes`);
			ok(/no component/i.test(await page.locator('#board .lane').last().textContent()), `[${tag}] the no-component lane should come last`);
			await noOverflow('group by component');
			await fp(); await page.click('[data-group="none"]');
			await page.keyboard.press('Escape');

			await page.evaluate(() => document.querySelector('[data-open="UI-2"]').click()); // picker in the edit form
			await visible('#drawer [data-mapcomp="api"]', 'derived component chip in the drawer');
			ok(await page.locator('#drawer [data-mapcomp="api"].der').count(), `[${tag}] chips derived from touches should be marked`);
			await page.click('[data-edit]');
			{ // edit form order: Title, Status | Owner | Priority, Area | Milestone, Blocked by, Details, Done when; filled fields stay out of the More fold
				const eo = await page.evaluate(() => [...document.querySelectorAll('#editForm > *')].map((e) => e.matches('details') ? 'more' : e.querySelector('[id^="f-"]')?.id).filter(Boolean));
				ok(eo.slice(0, 6).join() === 'f-title,f-status,f-pillar,f-blocked,f-body,f-done' && eo.at(-1) === 'more', `[${tag}] edit form order: ${eo}`);
				ok(await page.evaluate(() => { const a = document.getElementById('f-pillar'), m = document.getElementById('f-ms'); return a.closest('.frow2') === m.closest('.frow2') && (innerWidth <= 480 || Math.abs(a.getBoundingClientRect().top - m.getBoundingClientRect().top) < 4); }), `[${tag}] edit form: Area and Milestone side by side`);
				await rowsMatch('edit form');
				ok((await page.locator('#editForm > * #f-touches').count()) === 1 && (await page.locator('#fMore #f-touches').count()) === 0, `[${tag}] edit form: filled Touches stays outside the fold`);
				ok((await page.locator('#fMore #f-waiting').count()) === 1 && /waiting on/.test(await page.locator('#fMore > summary').innerText()), `[${tag}] edit form: empty Waiting on folds, named in the summary`);
				await page.click('#fMore > summary');
			}
			ok((await page.locator('#f-comp .pc').count()) === 0, `[${tag}] UI-2 has no explicit components`);
			await page.fill('#f-comp .pq', 'zzz-nothing'); await visible('#f-comp .pl .none', 'component picker no-match row');
			await page.keyboard.press('Enter');
			ok((await page.locator('#f-comp .pc').count()) === 0, `[${tag}] no free text can become a component`);
			await page.fill('#f-comp .pq', 'REST'); await page.keyboard.press('Enter');
			ok((await page.locator('#f-comp .pc[data-id="api"]').innerText()).startsWith('REST API'), `[${tag}] chip shows the title, value is the key`);
			await noOverflow('component picker');
			await page.fill('#f-skills .pq', 'zzz-nothing'); await visible('#f-skills .pl .none', 'skill picker no-match row'); // closed list: registry names only
			await page.keyboard.press('Enter');
			ok((await page.locator('#f-skills .pc').count()) === 0, `[${tag}] no free text can become a skill`);
			await page.fill('#f-skills .pq', 'policy'); await page.keyboard.press('Enter');
			await page.fill('#f-mcp .pq', 'brow'); await page.keyboard.press('Enter');
			ok((await page.locator('#f-skills .pc').evaluateAll(c => c.map(x => x.dataset.id))).join() === 'agent-policy', `[${tag}] skill chip is the registry name`);
			await page.click('#editForm button[type="submit"]');
			await visible('#toasts .toast:has-text("Saved UI-2")', 'save with components');
			ok(JSON.parse(cli('get', 'UI-2')).components.join() === 'api', `[${tag}] the picker should set components`);
			const u2 = JSON.parse(cli('get', 'UI-2'));
			ok(u2.skills.join() === 'agent-policy' && u2.mcp.join() === 'browser', `[${tag}] the pickers should set skills and mcp`);
			await visible('#drawer .props .tag:has-text("agent-policy")', 'skill chip in the drawer (under Skills)');
			cli('update', 'UI-2', '--json', '{"skills":[],"mcp":[]}');
			await visible('#drawer [data-mapcomp="api"]:not(.der)', 'explicit chip after save');
			cli('update', 'UI-2', '--json', '{"components":[]}');
			await page.keyboard.press('Escape');

			await page.locator('.card >> visible=true').nth(0).click({ modifiers: ['Shift'] }); // bulk: ADD a component to 2 tickets, one Undo
			await page.locator('.card >> visible=true').nth(1).click({ modifiers: ['Shift'] });
			const sel = await page.evaluate(() => [...document.querySelectorAll('.card.sel')].map((c) => c.dataset.open));
			await noOverflow('bulk bar with Component');
			await ddPick('#bulk [data-bulk="components"]', 'store');
			await visible('#toasts .toast:has-text("2 updated")', 'bulk component toast');
			ok(sel.every((id) => JSON.parse(cli('get', id)).components.includes('store')), `[${tag}] bulk should add store to ${sel}`);
			await page.click('#toasts .toast button');
			await visible('#toasts .toast:has-text("Reverted")', 'bulk component undo');
			ok(sel.every((id) => !JSON.parse(cli('get', id)).components.includes('store')), `[${tag}] Undo should take it off again`);
			await page.keyboard.press('Escape');

			await page.evaluate(() => document.querySelector('[data-open="UI-2"]').click()); // chip -> Map focused -> Show N on the board
			await page.click('#drawer [data-mapcomp="api"]');
			await page.waitForFunction(() => document.querySelector('#viewSeg [data-view="map"]')?.getAttribute('aria-pressed') === 'true');
			await page.waitForFunction(() => document.querySelector('#drawer #dTitle')?.textContent === 'REST API');
			const n = await page.evaluate(() => +document.querySelector('#drawer [data-showboard]').textContent.match(/\d+/)[0]);
			await page.click('#drawer [data-showboard="api"]');
			await page.waitForFunction(() => document.querySelector('#viewSeg [data-view="board"]')?.getAttribute('aria-pressed') === 'true');
			await page.waitForFunction(() => document.querySelector('#compSeg [data-comp="api"]')?.getAttribute('aria-pressed') === 'true');
			ok((await ids()).length === n && n >= 2, `[${tag}] Show N tickets on the board: expected ${n} cards, got ${(await ids()).length}`);
			await pill('#pills [data-comp]');

			// CORE-93: the Map counts open tickets on no component; Show = the board filtered by comp=- (exactly those)
			const um = await page.evaluate(() => fetch('/api/architecture').then((r) => r.json()).then((a) => a.unmapped));
			ok(um.ids.includes('DOC-1') && !um.ids.includes('UI-1') && !um.ids.includes('UI-2'), `[${tag}] unmapped: DOC-1 (no components, no touches), not UI-1 / UI-2; got ${um.ids}`);
			await page.keyboard.press('m'); await page.waitForFunction(() => document.querySelector('#viewSeg [data-view="map"]')?.getAttribute('aria-pressed') === 'true');
			await visible('#mProb .munm', 'Unmapped count on the Map');
			{ const ut = (await page.locator('#mProb .munm').textContent()).replace(/\s+/g, ' ').trim(); ok(ut.startsWith(`Unmapped: ${um.ids.length} ticket`) && ut.includes(um.doing.length ? `(${um.doing.length} in progress)` : 'Show') && (um.doing.length || !ut.includes('in progress')), `[${tag}] Unmapped line: ${ut}`); }
			await noOverflow('map with the Unmapped count');
			if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/map-unmapped-${w}-${theme}.png` });
			await page.click('#mProb .munm [data-showboard="-"]');
			await page.waitForFunction(() => document.querySelector('#viewSeg [data-view="board"]')?.getAttribute('aria-pressed') === 'true');
			ok(new URL(page.url()).searchParams.get('comp') === '-', `[${tag}] Show puts comp=- in the URL: ${page.url()}`);
			ok(JSON.stringify(await ids()) === JSON.stringify([...um.ids].sort()), `[${tag}] comp=- shows exactly the unmapped open tickets: ${await ids()} vs ${um.ids}`);
			ok((await page.locator('#pills .pill').innerText()).includes('No component'), `[${tag}] comp=- is a removable pill`);
			if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/board-nocomp-${w}-${theme}.png` });
			await pill('#pills [data-comp]');
			ok((await ids()).length === all.length, `[${tag}] removing the No component pill shows everything again`);
			// suggested components: chips under Components, a click adds one, nothing is set on its own
			await page.keyboard.press('n'); await visible('#f-title', 'New ticket form');
			ok((await page.locator('#fMore #f-comp').count()) === 1 && !(await page.evaluate(() => document.getElementById('fMore').open)), `[${tag}] Components folds under More in a new ticket`);
			await page.fill('#f-title', 'unmapped idea'); await page.fill('#f-body', 'Fix the steps in docs/guide.md.');
			await visible('#fSugC [data-sugc="docs"]', 'suggested component from a path the body names');
			ok((await page.locator('#f-comp .pc').count()) === 0, `[${tag}] a suggested component is not set by itself`);
			await noOverflow('suggested components');
			if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/form-sugc-${w}-${theme}.png` });
			await page.click('#fSugC [data-sugc="docs"]');
			ok((await page.locator('#f-comp .pc').evaluateAll((c) => c.map((x) => x.dataset.id))).join() === 'docs' && await page.evaluate(() => document.getElementById('fMore').open), `[${tag}] the clicked suggestion joins Components, which comes into view`);
			await page.waitForFunction(() => document.getElementById('fSugC').hidden, null, { timeout: 5000 }); // mapped now: no more suggestions
			await page.click('#drawer [data-close]'); await page.waitForFunction(() => document.getElementById('drawer').hidden);
		}
		await toggle('#spanel', 'Settings panel');
		await toggle('#apanel', 'Agents panel');
		await sum('#apanel'); await visible('#apanel .fbody', 'Agents panel');
		ok(!/\bother\b/i.test(await page.locator('#apanel .fbody').innerText()), `[${tag}] Agents panel should not have an "other" row`);
		{ // UI-53: every live claim is listed under its profile's row: badge + worker, the ticket (opens the drawer), its last note, the age filled by tickAges
			const cl = (await page.evaluate(() => fetch('/api/tickets').then((r) => r.json()))).filter((t) => t.claim);
			await page.waitForFunction((n) => document.querySelectorAll('#apanel .ali').length === n, cl.length); // the panel reads the activity log first (a loading line until then)
			const li = await page.evaluate(() => [...document.querySelectorAll('#apanel .ali')].map((l) => [l.querySelector('.who').textContent.trim(), l.querySelector('.alt')?.dataset.open, l.querySelector('.aln q')?.textContent || '', l.querySelector('time[data-hb]').textContent, !!l.querySelector('.who .agi'), l.querySelector('time[data-since]').textContent]));
			ok(li.length === cl.length && cl.every((t) => li.some(([who, id, note, age, badge, since]) => who.startsWith(t.claim.agent) && id === t.id && note === (t.claim.note || '') && /^(live|quiet|busy|overdue)/.test(age) && badge && since)), `[${tag}] UI-53: one row per live claim with worker, ticket, note and age: ${JSON.stringify(li)}`);
			await noOverflow('Agents panel live list');
			if (w === 1400 && theme === 'light') { // the 4 s poll leaves the list alone while nothing changed; a new note shows without reopening the panel; the ticket opens the drawer
				await page.evaluate(() => { document.querySelector('#apanel .alist').dataset.keep = '1'; });
				const mine = cl.find((t) => t.claim.agent === 'backend-1');
				await page.waitForTimeout(4500);
				ok(await page.locator('#apanel .alist[data-keep]').count() === 1, `[${tag}] UI-53: an idle poll re-rendered the live list`);
				cli('heartbeat', mine.id, '--agent', 'backend-1', '--note', 'smoke: panel follows');
				await page.waitForFunction(() => [...document.querySelectorAll('#apanel .aln q')].some((q) => q.textContent === 'smoke: panel follows'), null, { timeout: 9000 });
				await page.click(`#apanel .alt[data-open="${mine.id}"]`);
				await page.waitForFunction((t) => !document.getElementById('apanel').open && !document.getElementById('drawer').hidden && document.querySelector('#drawer #dTitle')?.textContent === t, mine.title);
				await page.keyboard.press('Escape'); await page.waitForFunction(() => document.getElementById('drawer').hidden);
				await sum('#apanel'); await page.waitForSelector('#apanel .alist');
			}
		}
		{ // Profiles and tools: off for every worker, back on for one profile; Undo changes drops the draft (nothing saved: the board is shared by later steps)
			await page.click('#apanel [data-aptab="tools"]'); await visible('#apanel .tlbox', 'tools tab');
			const pr = await page.locator('#apanel [data-tp]').first().getAttribute('data-tp');
			await page.click('#apanel [data-tb][data-t="read_doc"]');
			ok((await page.locator(`#apanel [data-tp="${pr}"][data-t="read_doc"]`).getAttribute('aria-pressed')) === 'false', `[${tag}] tools: off for every worker is off for ${pr} too`);
			await page.click(`#apanel [data-tp="${pr}"][data-t="read_doc"]`);
			ok((await page.locator(`#apanel [data-tp="${pr}"][data-t="read_doc"]`).getAttribute('aria-pressed')) === 'true', `[${tag}] tools: ${pr} switches it back on`);
			await noOverflow('tools tab');
			{ // UI-123: the profile's badge colour is in the same draft: a swatch + word per colour, one pressed, the box's badge follows; Undo changes drops it too
				const sw = await page.locator(`#apanel [data-agc^="${pr}:"]`).evaluateAll((bs) => bs.map((b) => [b.textContent.trim(), !!b.querySelector('.agi'), b.getAttribute('aria-pressed')]));
				ok(sw.length === 7 && sw.every(([t, s]) => t && s) && sw.filter(([, , p]) => p === 'true').length === 1 && sw.map(([t]) => t).join() === 'auto,blue,violet,teal,orange,rose,olive', `[${tag}] UI-123: colour picker = auto + 6 named swatches, one pressed: ${JSON.stringify(sw)}`);
				await page.click(`#apanel [data-agc="${pr}:violet"]`);
				ok(await page.locator(`#apanel [data-agc="${pr}:violet"]`).getAttribute('aria-pressed') === 'true' && await page.locator('#apanel [data-tsave]').isEnabled(), `[${tag}] UI-123: picking a colour makes the draft saveable`);
				ok(await page.evaluate((p) => [...document.querySelectorAll('#apanel .tlbox h4 .agn')].some((h) => h.textContent.trim() === p && h.querySelector('.agi').style.getPropertyValue('--agb') === 'var(--ag1b)'), pr), `[${tag}] UI-123: the profile's badge shows the picked colour`);
				await noOverflow('colour picker');
			}
			await page.click('#apanel [data-treset]');
			ok((await page.locator('#apanel [data-tb][data-t="read_doc"]').getAttribute('aria-pressed')) === 'true', `[${tag}] tools: Undo changes`);
			ok(await page.locator(`#apanel [data-agc="${pr}:"]`).getAttribute('aria-pressed') === 'true', `[${tag}] UI-123: Undo changes drops the colour too`);
			// AI-51: profiles from the panel. A starter template creates one at once; the editor's preview follows the rules; delete it again (later steps share the board)
			await page.click('#apanel [data-pftpl="researcher"]'); await visible('#apanel .pfed', 'profile editor after a template');
			await page.waitForFunction(() => /Gets \d+ open ticket/.test(document.querySelector('#pfPrev')?.innerText || ''));
			ok((await page.locator('#apanel [data-pfedit="researcher"]').count()) === 1, `[${tag}] profiles: the template made a researcher profile`);
			ok(await page.locator('#apanel [data-pftpl="researcher"]').count() === 0, `[${tag}] profiles: the template row hides while editing`);
			await page.click('#apanel [data-pft="pillars"][data-v="UI"]'); // UI tickets go to frontend first: the preview says they match it too
			await page.waitForFunction(() => /listed earlier/.test(document.querySelector('#pfPrev')?.innerText || ''));
			await page.fill('#apanel [data-pff="instructions"]', 'Cite sources.');
			await noOverflow('profile editor');
			await page.click('#apanel [data-pfsave]'); await page.waitForSelector('#apanel .pfed', { state: 'detached' });
			ok(await page.evaluate(() => fetch('/api/meta').then((r) => r.json()).then((m) => m.config.agents.find((a) => a.name === 'researcher')?.instructions === 'Cite sources.')), `[${tag}] profiles: saved to unblockd.json`);
			ok(/1 ticket matches two profiles|tickets match two profiles/.test(await page.locator('#apanel .tlbox').first().innerText()), `[${tag}] profiles: the list warns on a double match`);
			await page.click('#apanel [data-pfedit="researcher"]'); await page.click('#apanel [data-pfdel]');
			await page.waitForFunction(() => fetch('/api/meta').then((r) => r.json()).then((m) => !m.config.agents.some((a) => a.name === 'researcher')));
			await visible('#toasts .toast:has-text("Deleted profile researcher")', 'profile delete toast');
			await page.waitForSelector('#toasts .toast:has(button)', { state: 'detached', timeout: 12000 }); // their Undo buttons must not catch a later step's click
			await page.click('#apanel [data-aptab="stats"]');
		}
		await sum('#apanel');

		await page.locator('.card >> visible=true').nth(0).click({ modifiers: ['Shift'] }); // bulk edit: select 2, set priority, Undo
		await page.locator('.card >> visible=true').nth(1).click({ modifiers: ['Shift'] });
		await visible('#bulk', 'bulk bar');
		ok((await page.locator('#bulk b').innerText()).startsWith('2 selected'), `[${tag}] bulk bar should say 2 selected`);
		await noOverflow('bulk bar');
		const bsel = [...new Set(await page.$$eval('#board .card.sel', (els) => els.map((e) => e.dataset.open)))], bprio = bsel.map((id) => JSON.parse(cli('get', id)).priority);
		const patches = [], onPatch = (r) => { if (r.method() === 'PATCH') patches.push(r.url()); };
		page.on('request', onPatch);
		{ // the bulk bar's list opens upward (no room below) and nothing of it is cut off
			await page.click('#bulk [data-bulk="priority"] + .dd .ddb'); await visible('.dd[open] .ddl li', 'bulk priority list');
			const g = await page.evaluate(() => { const l = document.querySelector('.dd[open] .ddl').getBoundingClientRect(), b = document.querySelector('#bulk .dd[open] .ddb').getBoundingClientRect(); return { up: document.querySelector('.dd[open] .ddl').classList.contains('up'), top: l.top, bottom: l.bottom, bar: b.top, left: l.left, right: l.right, vw: innerWidth }; });
			ok(g.up && g.top >= 0 && g.bottom <= g.bar && g.left >= 0 && g.right <= g.vw, `[${tag}] bulk list flips up over its button, inside the viewport: ${JSON.stringify(g)}`);
			await noOverflow('bulk bar with a list open');
			await page.keyboard.press('Escape'); ok(await page.evaluate(() => !document.querySelector('.dd[open]') && document.activeElement?.matches('#bulk .ddb')), `[${tag}] Esc closes the bulk list and gives focus back`);
			ok(await page.locator('#bulk b').count() === 1, `[${tag}] Esc closed only the list, the selection stays`);
		}
		await rowsMatch('bulk bar', '#bulk');
		await ddPick('#bulk [data-bulk="priority"]', 'P3');
		await visible('#toasts .toast:has-text("2 updated")', 'bulk update toast');
		ok(patches.length === 1 && /\/tickets$/.test(patches[0]), `[${tag}] bulk edit should send ONE PATCH tickets, sent ${JSON.stringify(patches)}`);
		ok(bsel.length === 2 && bsel.every((id) => JSON.parse(cli('get', id)).priority === 'P3'), `[${tag}] bulk should set P3 on ${bsel}`);
		await page.click('#toasts .toast:has-text("2 updated") button');
		await visible('#toasts .toast:has-text("Reverted")', 'bulk undo toast');
		ok(patches.length === 2, `[${tag}] bulk Undo should be ONE request, sent ${patches.length - 1}`);
		ok(bsel.every((id, i) => JSON.parse(cli('get', id)).priority === bprio[i]), `[${tag}] bulk Undo should restore ${bprio}`);
		page.off('request', onPatch);
		await page.click('#bulkParent .pq'); // Parent picker: lists tickets, no free text
		await visible('#bulkParent .pl [data-pk]', 'bulk parent picker list');
		await noOverflow('bulk parent picker');
		await page.keyboard.press('Escape'); // closes the list only
		ok(await page.locator('#bulk').isVisible(), `[${tag}] Escape in the picker should only close its list`);
		await page.keyboard.press('Escape');
		ok(await page.locator('#bulk').isHidden(), `[${tag}] Escape should clear the selection`);
		await page.click('.card >> visible=true');
		await visible('#drawer', 'ticket drawer');
		await noOverflow('drawer');
		const pcur = await page.locator('#drawer .dhead .seal').innerText().catch(() => ''), pkey = pcur === 'P0' ? '1' : '0'; // p, then a digit: priority of the open ticket, with Undo
		await page.keyboard.press('p'); await visible('#toasts .toast:has-text("press 0 1 2 3")', 'priority hint');
		await page.keyboard.press(pkey);
		await page.waitForFunction((v) => document.querySelector('#drawer .dhead .seal')?.textContent === v, 'P' + pkey);
		await page.click('#toasts .toast:has(button) button');
		await page.waitForFunction((v) => (document.querySelector('#drawer .dhead .seal')?.textContent || '') === v, pcur);
		await page.click('[data-edit]'); // Blocked by picker: search, pick, chip appears, remove it
		const nChips = await page.locator('#f-blocked .pc').count();
		await page.fill('#f-blocked .pq', 'smoke');
		await page.keyboard.press('Enter');
		ok((await page.locator('#f-blocked .pc').count()) === nChips + 1, `[${tag}] picking a blocker should add a chip`);
		ok((await page.locator('#f-blocked .pc[data-id="SM-1"]').innerText()).startsWith('SM-1'), `[${tag}] picked chip should be SM-1, labelled with its id`);
		await page.fill('#f-blocked .pq', 'zzz-nothing');
		await visible('#f-blocked .pl .none', 'picker no-match row');
		await noOverflow('edit form');
		await page.click('#f-blocked .pc[data-id="SM-1"] [data-pkrm]');
		ok((await page.locator('#f-blocked .pc').count()) === nChips, `[${tag}] removing the chip should drop it`);
		await page.keyboard.press('Escape'); // list already closed by the click: back to the ticket
		await visible('[data-setstatus="done"]', 'drawer back in view mode');
		await page.click('[data-setstatus="done"]'); // status change through the UI -> toast
		await visible('#toasts .toast', 'status-change toast');
		await page.click('#toasts .toast button'); // Undo, so the next run sees the same board
		await visible('#toasts .toast:has-text("back in")', 'undo confirmation toast');
		await page.keyboard.press('Escape');
		// UI-8: the drawer's "+ blocker" pickers: `b` focuses Blocked by, one pick PATCHes (with the rev as If-Match), Undo takes it off; a loop shows the server's words
		const bkOf = (id) => JSON.stringify(JSON.parse(cli('get', id)).blocked_by), ui1 = bkOf('UI-1'), ui2 = bkOf('UI-2');
		await page.keyboard.press('Control+k'); await page.fill('#cmdQ', 'UI-2'); await page.keyboard.press('Enter');
		await page.waitForFunction(() => document.querySelector('#drawer .dhead .tid')?.textContent === 'UI-2');
		await page.keyboard.press('b');
		ok(await page.evaluate(() => document.activeElement === document.querySelector('#dBlk .pq')), `[${tag}] b should focus the drawer's Blocked by picker`);
		ok((await page.inputValue('#dBlk .pq')) === '', `[${tag}] b must not be typed into the picker`);
		const ifm = []; const onIfm = (r) => { if (r.method() === 'PATCH') ifm.push(r.headers()['if-match']); }; page.on('request', onIfm);
		await page.keyboard.type('API-1'); await visible('#dBlk .pl [data-pk="API-1"]', 'blocker picker row'); await page.keyboard.press('Enter');
		await visible('#toasts .toast:has-text("API-1 now blocks UI-2")', 'blocker added toast');
		ok(JSON.parse(bkOf('UI-2')).includes('API-1'), `[${tag}] one pick should add API-1 to UI-2's blocked_by: ${bkOf('UI-2')}`);
		ok(ifm.length === 1 && /^\d+$/.test(ifm[0] || ''), `[${tag}] the blocker PATCH should send If-Match: <rev>, sent ${JSON.stringify(ifm)}`);
		await page.waitForFunction(() => document.querySelector('#drawer .links [data-open="API-1"]'));
		await noOverflow('drawer blocker picker');
		await page.click('#toasts .toast:has-text("API-1 now blocks UI-2") button');
		await page.waitForFunction(() => !document.querySelector('#drawer .links [data-open="API-1"]'));
		ok(bkOf('UI-2') === ui2, `[${tag}] Undo should put UI-2's blockers back: ${bkOf('UI-2')}`);
		page.off('request', onIfm);
		await page.click('#dBlks .pq'); await page.keyboard.type('UI-1'); await visible('#dBlks .pl [data-pk="UI-1"]', 'blocks picker row'); await page.keyboard.press('Enter');
		await visible('#toasts .toast.err:has-text("loop")', 'loop refused with the server message');
		ok(bkOf('UI-1') === ui1, `[${tag}] a refused loop must change nothing: ${bkOf('UI-1')}`);
		{ const i = errs.findIndex((x) => /status of 400/.test(x)); if (i >= 0) errs.splice(i, 1); } // the refused PATCH's 400 is the point here, not a page error
		await page.keyboard.press('Escape'); // the list is shut after a pick: Esc closes the drawer
		await page.locator('#drawer').waitFor({ state: 'hidden' });
		await page.locator('#board [data-open] >> visible=true').first().focus(); // b on a focused card opens its drawer at the picker
		await page.keyboard.press('b');
		await page.waitForFunction(() => !document.getElementById('drawer').hidden && document.activeElement === document.querySelector('#dBlk .pq'));
		await page.keyboard.press('Escape'); await page.keyboard.press('Escape'); // list, then drawer
		await page.locator('#drawer').waitFor({ state: 'hidden' });
		{ // UI-95: what is empty is one chip row, not empty headings. UI-2 has no description, a blocker and blocks nothing
			const heads = () => page.locator('#drawer h3').allInnerTexts(), chipTx = () => page.locator('#drawer .echip').allInnerTexts();
			await page.keyboard.press('Control+k'); await page.fill('#cmdQ', 'UI-2'); await page.keyboard.press('Enter');
			await page.waitForFunction(() => document.querySelector('#drawer .dhead .tid')?.textContent === 'UI-2');
			let h = await heads(), c = await chipTx();
			ok(!h.includes('Details') && h.includes('Blocked by') && !h.includes('Blocks'), `[${tag}] UI-95: no empty Details / Blocks headings, Blocked by kept for its list: ${h}`);
			ok(c.length === 2 && /No description: agents get only the title/.test(c[0]) && c[1] === 'Blocks nothing', `[${tag}] UI-95: Add chip + Blocks nothing: ${c}`);
			ok((await page.locator('#drawer .dpicks #dBlks').count()) === 1 && (await page.locator('#drawer .dpicks #dBlk').count()) === 0, `[${tag}] UI-95: the empty side keeps its picker under the row`);
			await noOverflow('drawer chip row');
			await page.click('#drawer .echip.add');
			await visible('#editForm', 'UI-95: the No description chip opens the edit form');
			await page.keyboard.press('Escape'); await visible('#drawer .echip.add', 'drawer back in view mode');
			await page.keyboard.press('Escape'); await page.locator('#drawer').waitFor({ state: 'hidden' });
			const eid = JSON.parse(cli('create', '--prefix', 'EM', '--title', 'has a description', '--json', '{"owner":"Claude","body":"Says what to do."}')).id;
			await refresh(); await page.waitForFunction((x) => document.querySelector(`#board [data-open="${x}"]`), eid); // refresh() can catch a poll that left before the CLI wrote: wait for the ticket itself
			await page.keyboard.press('Control+k'); await page.fill('#cmdQ', eid); await page.keyboard.press('Enter');
			await page.waitForFunction((x) => document.querySelector('#drawer .dhead .tid')?.textContent === x, eid);
			h = await heads(); c = await chipTx();
			ok(h.includes('Details') && !h.includes('Blocked by') && !h.includes('Blocks') && c.join('|') === 'Not blocked|Blocks nothing' && (await page.locator('#drawer .echip.add').count()) === 0, `[${tag}] UI-95: with a body only the grey chips, under it: ${h} / ${c}`);
			ok(await page.locator('#drawer .body + .dchips').count() === 1, `[${tag}] UI-95: the chips sit under the body`);
			await page.keyboard.press('Escape'); await page.locator('#drawer').waitFor({ state: 'hidden' });
		}

		await mdCheck();

		{ // CORE-159: a GitLab merge request (any host, subgroups) is an MR !N pill with the GitLab icon; files link to its diff by sha1(path)
			const gid = JSON.parse(cli('create', '--prefix', 'NY', '--title', 'merged on gitlab', '--json', '{"owner":"Claude"}')).id;
			cli('claim', '--agent', 'backend-1', '--id', gid);
			cli('complete', gid, '--agent', 'backend-1', '--summary', 'Shipped', '--file', 'src/app.py', '--ref', 'https://git.example.com/grp/sub/app/-/merge_requests/7');
			await refresh();
			await page.waitForFunction((i) => document.querySelector(`#board .card[data-open="${i}"]`), gid);
			await page.evaluate((i) => document.querySelector(`#board .card[data-open="${i}"]`).click(), gid);
			await visible('#drawer .rbox a.prl', 'GitLab MR pill');
			const g = await page.evaluate(() => { const a = document.querySelector('#drawer .rbox a.prl'), f = document.querySelector('#drawer .rbox a.rfile'); return { href: a.getAttribute('href'), text: a.innerText.trim(), title: a.title, file: f && f.getAttribute('href') }; });
			ok(g.href === 'https://git.example.com/grp/sub/app/-/merge_requests/7' && /^MR !7\b/.test(g.text) && /merge request/.test(g.title), `[${tag}] CORE-159: GitLab MR pill: ${JSON.stringify(g)}`);
			ok(g.file === 'https://git.example.com/grp/sub/app/-/merge_requests/7/diffs#' + createHash('sha1').update('src/app.py').digest('hex'), `[${tag}] CORE-159: a changed file links to its diff in the MR: ${g.file}`);
			await page.keyboard.press('Escape');
			await page.locator('#drawer').waitFor({ state: 'hidden' });
		}
		// Needs you (header badge + side panel, this board only): a review + an agent question here; the question on the other board shows only there
		const rid = JSON.parse(cli('create', '--prefix', 'NY', '--title', 'review me', '--json', '{"owner":"Claude","done_when":["it works"]}')).id;
		cli('claim', '--agent', 'backend-1', '--id', rid); // result is only written by complete(); the example board has no review gate, so move it to review by hand
		cli('complete', rid, '--agent', 'backend-1', '--summary', 'Did the **thing**. NOT verified: on Safari', '--file', 'a.py', '--ref', 'https://github.com/example/demo/pull/1', '--handoff', 'nothing');
		cli('update', rid, '--json', '{"status":"review"}');
		const qid = JSON.parse(cli('create', '--prefix', 'NY', '--title', 'question me', '--json', '{"owner":"Claude","priority":"P1"}')).id;
		cli('create', '--prefix', 'NY', '--title', 'after the question', '--json', `{"owner":"Claude","blocked_by":["${qid}"]}`);
		cli('claim', '--agent', 'backend-1', '--id', qid);
		cli('ask', qid, '--agent', 'backend-1', '--question', 'Which one?'); // an agent question: in the panel
		cli('create', '--prefix', 'NY', '--title', 'parked by hand', '--json', '{"owner":"Claude","waiting_on":"Omri: later"}'); // hand-parked: not in the panel
		const badge = () => page.locator('#needsBadge .n').innerText();
		// the CLI wrote the files: refresh as the 4 s poll would, then wait for the state
		await refresh();
		await page.waitForFunction(() => document.querySelector('#needsBadge .n')?.textContent === '2'); // this board only: the second board's question is not counted here
		ok(/needs? you/.test(await page.locator('#needsBadge').textContent()), `[${tag}] Needs badge is in words`);
		await page.waitForFunction(() => [...document.querySelectorAll('[data-col=pending] .lane')].some((l) => /^parked/i.test(l.innerText)), null, { timeout: 5000 }).catch(() => {}); // the badge can count 2 from a poll that left before the hand-parked ticket was written
		{ const wl = await page.locator('[data-col=pending] .lane').allInnerTexts(); // the agent question and the hand-parked ticket land in their own Waiting sections
			ok(['on you', 'on other work', 'parked'].every((x) => wl.some((y) => y.toLowerCase().startsWith(x))), `[${tag}] Waiting sections On you / On other work / Parked: ${wl}`); }
		ok((await page.getAttribute('#needsBadge', 'title')) === 'Needs you (i)', `[${tag}] badge tooltip`);
		for (const v of ['graph', 'docs', 'board']) { // visible in every view; Free/Blocked only in the Graph
			await page.click(`[data-view="${v}"]`);
			await page.waitForFunction((x) => document.querySelector(`#viewSeg [data-view="${x}"]`)?.getAttribute('aria-pressed') === 'true' && !document.getElementById('needsBadge').hidden && (x === 'graph') === !document.getElementById('depSeg').hidden, v);
		}
		{ // Graph's Free/Blocked must not leak into the Board
			await page.waitForFunction((x) => x.every((id) => document.querySelector(`#board .card[data-open="${id}"]`)), [rid, qid]); // the 4 s poll has brought this board's new tickets (the badge can come from the 15 s timer)
			const n0 = await page.locator('#board .card').count();
			await page.click('[data-view="graph"]'); await page.waitForFunction(() => document.querySelector('#viewSeg [data-view="graph"]')?.getAttribute('aria-pressed') === 'true');
			await page.click('#depSeg [data-dep="BLOCKED"]');
			await page.click('[data-view="board"]'); await page.waitForFunction(() => document.querySelector('#viewSeg [data-view="board"]')?.getAttribute('aria-pressed') === 'true');
			await settle();
			{ const n1 = await page.locator("#board .card").count(); ok(n1 === n0, `[${tag}] Blocked chosen in the Graph should not filter the Board (${n0} -> ${n1})`); }
			await page.click('[data-view="graph"]'); await page.click('#depSeg [data-dep="ALL"]'); await page.click('[data-view="board"]');
		}
		await page.click('#needsBadge'); // open via the badge, close with Esc, open again with the key
		await visible('#npanel .nr', 'Needs you panel');
		await page.keyboard.press('Escape');
		ok(await page.locator('#npanel').isHidden(), `[${tag}] Escape should close the panel`);
		await page.keyboard.press('i');
		await visible('#npanel .nr', 'Needs you panel via the i key');
		ok((await page.locator('#npList .nr').count()) === 2, `[${tag}] panel should list this board's 2 items only`);
		ok((await page.locator('#npList .ng').count()) === 0 && (await page.locator(`#npList .nr[data-key="zsecond/${oid}"]`).count()) === 0, `[${tag}] only this board's items, no board groups`);
		ok((await page.locator('#npList .nr').first().locator('.nb').innerText()) === 'Question', `[${tag}] higher score (P1, blocks a ticket) should sort first`);
		ok(!(await page.locator('#npanel').innerText()).includes('parked by hand'), `[${tag}] hand-parked ticket must not be in the panel`);
		ok((await page.locator(".card:has-text(\"parked by hand\") .why.park").first().innerText()) === 'Parked: Omri: later', `[${tag}] hand-parked card should say Parked`);
		ok((await page.locator(`.card:has-text("question me") .why`).first().innerText()) === 'backend-1 asks', `[${tag}] agent question card should say <agent> asks, not the first word`);
		{ // UI-96: the question follows the title as a quote, 2 lines (1 in compact), the whole text in the card's tooltip; parked cards get none
			const qc = page.locator(`#board .card[data-open="${qid}"]`).first();
			ok((await qc.locator('.askq').innerText()) === 'Which one?' && (await qc.getAttribute('title')) === 'backend-1 asks: Which one?', `[${tag}] UI-96: quote + tooltip on the question card`);
			ok((await page.locator('.card:has-text("parked by hand") .askq').count()) === 0, `[${tag}] UI-96: a hand-parked card has no quote`);
			const tab0 = w <= 600 ? await page.locator('#tabs .tab.on').getAttribute('data-tab') : null; if (tab0 && tab0 !== 'pending') await page.evaluate(() => document.querySelector('#tabs [data-tab="pending"]').click()); // phone: one column at a time
			const lines = () => qc.locator('.askq').evaluate((e) => { const lh = parseFloat(getComputedStyle(e).lineHeight); e.dataset.was = e.dataset.was || e.textContent; e.textContent = 'word '.repeat(300); return Math.round(e.getBoundingClientRect().height / lh); });
			ok((await lines()) === 2, `[${tag}] UI-96: a long question clamps to 2 lines`);
			await page.evaluate(() => document.documentElement.classList.add('compact'));
			ok((await lines()) === 1, `[${tag}] UI-96: 1 line in compact density`);
			await page.evaluate(() => document.documentElement.classList.remove('compact'));
			await qc.locator('.askq').evaluate((e) => { e.textContent = e.dataset.was; });
			if (tab0 && tab0 !== 'pending') await page.evaluate((x) => document.querySelector(`#tabs [data-tab="${x}"]`).click(), tab0);
		}
		await noOverflow('needs panel');
		{ // UI-88: the collapsed review row says what was done (summary's first line, NOT verified, files, PR) before its Approve button
			const rs = page.locator(`#npList .nr:not(.open):has(.nb.r) .nd-rs`);
			ok((await rs.count()) === 1, `[${tag}] UI-88: collapsed review row should show its result`);
			const t = await rs.innerText();
			ok(/backend-1:\s*Did the thing\./.test(t) && /NOT verified:\s*on Safari/.test(t) && t.includes('1 file') && (await rs.locator('a[href="https://github.com/example/demo/pull/1"]').innerText()).startsWith('PR #1'), `[${tag}] UI-88: summary line, NOT verified, files count and PR link: ${t}`);
			ok((await page.locator('#npList .nr:not(:has(.nb.r)) .nd-rs').count()) === 0, `[${tag}] UI-88: rows without a result get no result block`);
		}
		{ // a long collapsed question shows up to 3 lines
			const q = page.locator('#npList .nr:not(.open) .nd-q').first();
			const [h1, h] = await q.evaluate((e) => { const lh = parseFloat(getComputedStyle(e).lineHeight); e.textContent = 'word '.repeat(400); return [lh, e.getBoundingClientRect().height]; });
			ok(h > h1 * 1.5 && h <= h1 * 3.2, `[${tag}] collapsed question should clamp to 3 lines (line ${h1}, height ${h})`);
		}
		// expand the question: full text, a multi-line answer box; Enter = newline, Ctrl+Enter sends
		const boardId = 'example', qrow = `#npList .nr[data-key="${boardId}/${qid}"]`;
		await page.click(`${qrow} .nttl`);
		await visible(`${qrow}.open textarea`, 'expanded answer box');
		await noOverflow('needs panel expanded');
		const h1 = await page.locator(`${qrow} textarea`).evaluate((e) => e.offsetHeight);
		await page.fill(`${qrow} textarea`, 'line one'); await page.keyboard.press('Enter'); await page.keyboard.type('line two'); await page.keyboard.press('Enter'); await page.keyboard.type('line three'); await page.keyboard.press('Enter'); await page.keyboard.type('line four');
		ok((await page.inputValue(`${qrow} textarea`)) === 'line one\nline two\nline three\nline four', `[${tag}] Enter should add a newline`);
		ok((await page.locator(`${qrow} textarea`).evaluate((e) => e.offsetHeight)) > h1, `[${tag}] the answer box should grow with its text`);
		if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/needs-${w}-${theme}.png` });
		// collapse and expand again: the draft (with its newlines) is kept
		await page.click(`${qrow} .nttl`); await page.click(`${qrow} .nttl`);
		ok((await page.inputValue(`${qrow} textarea`)) === 'line one\nline two\nline three\nline four', `[${tag}] draft should survive collapse and expand`);
		await page.keyboard.press('Control+Enter'); // not the Enter key alone: that was a newline
		await page.waitForFunction((k) => !document.querySelector(`#npList .nr[data-key="${k}"]`), `${boardId}/${qid}`);
		ok((await badge()) === '1', `[${tag}] badge should drop to 1 after answering`);
		const answered = await page.evaluate((i) => fetch('/api/tickets/' + i).then((r) => r.json()), qid);
		ok(answered.notes.some((n) => n.kind === 'answer' && n.q === 'Which one?' && n.text === 'line one\nline two\nline three\nline four') && !answered.waiting_on, `[${tag}] the multi-line answer should be on the ticket: ${answered.body}`);
		{ // UI-96: re-asked, the drawer's Questions shows the open one + the answered pair; Notes don't repeat them; a draft answer survives the poll
			cli('claim', '--agent', 'backend-1', '--id', qid); cli('ask', qid, '--agent', 'backend-1', '--question', 'And the colour?');
			await refresh();
			await page.keyboard.press('Escape'); await page.locator('#npanel').waitFor({ state: 'hidden' });
			await page.keyboard.press('Control+k'); await page.fill('#cmdQ', qid); await page.keyboard.press('Enter');
			await page.waitForFunction((x) => document.querySelector('#drawer .dhead .tid')?.textContent === x, qid);
			await page.waitForFunction(() => [...document.querySelectorAll('#drawer h3')].some((h) => /^Questions\s+1 open/.test(h.innerText)), null, { timeout: 5000 }).catch(() => {}); // the drawer can open on the poll before the one that carries the new question
			const hs = await page.locator('#drawer h3').allInnerTexts();
			ok(hs.some((h) => /^Questions\s+1 open · 1 answered/.test(h)) && !hs.includes('Question'), `[${tag}] UI-96: Questions heading with its counts: ${hs}`);
			ok((await page.locator('#drawer .qmeta').innerText()).startsWith('backend-1 asked') && (await page.locator('#drawer .qmeta + .nd-q').innerText()) === 'And the colour?', `[${tag}] UI-96: the open question, who and when`);
			const pr = page.locator('#drawer details.qpast[open] .qh > li');
			ok((await pr.count()) === 1 && (await pr.locator('.qq').innerText()).includes('Which one?') && (await pr.locator('.qa').innerText()).includes('line one'), `[${tag}] UI-96: the answered pair, open (n <= 2)`);
			const nn = (await page.locator('#drawer ol.nn').count()) ? await page.innerText('#drawer ol.nn') : '';
			ok(!nn.includes('Which one?') && !nn.includes('And the colour?'), `[${tag}] UI-96: Notes do not repeat the questions: ${nn}`);
			await page.fill('#drawer form[data-nform="answer"] textarea', 'half an answer');
			cli('note', qid, 'poll me', '--by', 'backend-1'); await refresh(); // a changed ticket re-renders the drawer
			await page.waitForFunction(() => document.querySelector('#drawer ol.nn')?.textContent.includes('poll me'));
			ok((await page.inputValue('#drawer form[data-nform="answer"] textarea')) === 'half an answer', `[${tag}] UI-96: the answer draft survives the re-render`);
			await noOverflow('drawer questions');
			await page.fill('#drawer form[data-nform="answer"] textarea', '');
			cli('answer', qid, 'blue', '--by', 'Me'); await refresh();
			await page.keyboard.press('Escape'); await page.locator('#drawer').waitFor({ state: 'hidden' });
			await page.keyboard.press('i'); await visible('#npanel .nr', 'Needs you panel again');
		}
		// the review: open the ticket from the panel (the panel gives way to the drawer)
		await page.click(`#npList .nr:has(.nb.r) .nid`);
		await visible('#drawer .rbox a[href^="https://github.com/example/demo/pull/1"]', 'review result with link');
		ok((await page.getAttribute('#drawer .rbox a.rfile', 'href')) === 'https://github.com/example/demo/pull/1/files#diff-' + createHash('sha256').update('a.py').digest('hex'), `[${tag}] UI-57: a changed file links to its diff in the PR`);
		ok((await page.locator('#drawer .rbox h5').allInnerTexts()).join('|') === 'Files changed|Handoff', `[${tag}] result box labels (the PR is the pill, so References, holding only it, is gone)`);
		{ const pl = await page.evaluate(() => { const a = document.querySelector('#drawer .rbox a.prl'); return a && { href: a.getAttribute('href'), text: a.innerText.trim(), icon: !!a.querySelector('svg'), after: a.previousElementSibling?.className, html: a.parentElement.innerHTML.slice(0, 300) }; });
		ok(pl && pl.href === 'https://github.com/example/demo/pull/1' && /^PR #1\b/.test(pl.text) && pl.icon && /\b(rsum|rnv)\b/.test(pl.after || ''), `[${tag}] UI-111: the result's PR is a PR #1 pill with the GitHub icon, right under the summary (and its NOT verified line): ${JSON.stringify(pl)}`); }
		ok(await page.locator('#drawer .rbox > .rsum:first-child strong').innerText() === 'thing', `[${tag}] UI-79: the result box leads with the summary, as markdown`);
		ok(!(await page.locator('#drawer ol.nn').count()) || !(await page.innerText('#drawer ol.nn')).includes('Did the'), `[${tag}] UI-79: the complete note equal to the summary is not repeated in Notes`);
		ok((await page.locator('#drawer .rbox a').first().evaluate((e) => getComputedStyle(e).color)) !== 'rgb(0, 0, 238)', `[${tag}] result link should use the app link colour`);
		ok(await page.locator('#npanel').isHidden(), `[${tag}] opening a ticket should close the panel`);
		ok(await page.locator('#drawer details.kn[open]').count(), `[${tag}] review drawer should open Knowledge and activity`);
		await noOverflow('review drawer');
		if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/ui6-drawer-${w}-${theme}.png` });
		await page.keyboard.press('Escape');
		await page.keyboard.press('i');
		// expanded review: result + done_when + notes; a half-typed reject reason survives a data change (a note arrives from outside)
		const rrow = `#npList .nr[data-key="${boardId}/${rid}"]`;
		await page.click(`${rrow} .nttl`);
		await visible(`${rrow} .rbox a.rfile[href*="/pull/1/files#diff-"]`, 'review result inside the expanded row, its file linked to the diff (UI-57)');
		ok((await page.locator(`${rrow} .dw li`).first().innerText()) === 'it works', `[${tag}] done_when in the expanded row`);
		ok(/^Request changes/.test(await page.locator(`${rrow} .rqd > summary`).innerText()) && !(await page.locator(`${rrow} [data-approve]`).evaluate((e) => e.classList.contains('ghost'))), `[${tag}] review row: Approve is primary, sending back is a quiet "Request changes…"`);
		await page.click(`${rrow} .rqd > summary`);
		await page.fill(`${rrow} textarea`, 'half typed');
		cli('note', rid, 'checked the diff', '--by', 'omri');
		await refresh(); // as the 4 s poll would
		await page.waitForFunction((r) => document.querySelector(`${r} .nn`)?.textContent.includes('checked the diff'), rrow); // the 4 s poll brought it
		ok((await page.inputValue(`${rrow} textarea`)) === 'half typed', `[${tag}] draft lost when the data changed`);
		await page.fill(`${rrow} textarea`, '');
		await page.click(`${rrow} [data-approve]`);
		await page.waitForFunction((k) => !document.querySelector(`#npList .nr[data-key="${k}"]`), `${boardId}/${rid}`);
		ok(await page.locator('.col.done .card:has-text("review me")').count(), `[${tag}] approved ticket should be in Done`);
		{ // UI-79: a done ticket opens on its outcome: Result (summary first, folded past ~600 chars, NOT verified as its own line) above Details
			const fid = JSON.parse(cli('create', '--prefix', 'NY', '--title', 'finished with a long summary', '--json', '{"owner":"Claude","body":"The brief."}')).id;
			cli('claim', '--agent', 'backend-1', '--id', fid);
			cli('complete', fid, '--agent', 'backend-1', '--summary', 'Cause: the **cache** kept a stale entry. ' + 'Fix: re-read the row when its version moved, and drop it on delete. '.repeat(10) + 'Tests: 4 new. NOT verified: real Docker, touch devices.', '--file', 'unblockd/sql.py', '--usage', '{"input":2140,"output":18420,"cache_read":1284300,"model":"claude-test","source":"orchestrator"}');
			await refresh();
			await page.waitForFunction((i) => document.querySelector(`[data-open="${i}"]`), fid);
			await page.evaluate((i) => document.querySelector(`#board [data-open="${i}"]`).click(), fid);
			await visible('#drawer .rbox .rnv', 'done result NOT verified line');
			ok((await page.innerText('#drawer .rbox .rnv')) === 'NOT verified: real Docker, touch devices.', `[${tag}] UI-79: NOT verified line: ${await page.innerText('#drawer .rbox .rnv')}`);
			ok(!(await page.innerText('#drawer .rsum')).includes('NOT verified'), `[${tag}] UI-79: NOT verified is not repeated in the summary`);
			ok(await page.evaluate(() => { const h = [...document.querySelectorAll('#drawer h3')].map((x) => x.textContent); return h.indexOf('Result') >= 0 && h.indexOf('Result') < h.indexOf('Details'); }), `[${tag}] UI-79: a done ticket's Result sits above Details`);
			ok(await page.locator('#drawer .rsum.fold').count() === 1, `[${tag}] UI-79: a long summary is folded`);
			ok((await page.innerText('#drawer .rbox .usg')).replace(/\s+/g, ' ') === '2.1k input · 18k output · 1.3M cache read', `[${tag}] AI-65: measured token counters show in the result: ${await page.innerText('#drawer .rbox .usg')}`);
			await page.click('#drawer [data-rmore]');
			ok(await page.locator('#drawer .rsum.fold').count() === 0 && (await page.innerText('#drawer [data-rmore]')) === 'Show less', `[${tag}] UI-79: Show more unfolds it`);
			await refresh(); // the 4 s poll keeps it unfolded
			ok(await page.locator('#drawer .rsum.fold').count() === 0, `[${tag}] UI-79: the poll folded the summary again`);
			await noOverflow('done drawer with a long result');
			if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/ui79-done-${w}-${theme}.png` });
			await page.keyboard.press('Escape');
			// moved to done by hand (CORE-68 `unreported`): a card mark, the drawer says so and takes the missing summary
			const uid = JSON.parse(cli('create', '--prefix', 'NY', '--title', 'closed by hand')).id;
			cli('update', uid, '--json', '{"status":"done"}');
			await refresh();
			await page.waitForFunction((i) => document.querySelector(`#board [data-open="${i}"] .unr`), uid);
			await page.evaluate((i) => document.querySelector(`#board [data-open="${i}"]`).click(), uid);
			await visible('#drawer .unrep form[data-nform=report] textarea', 'unreported done ticket: Add summary');
			ok((await page.innerText('#drawer .unrep .rnv')).startsWith('Finished without a summary.'), `[${tag}] UI-79: unreported done ticket says so`);
			await noOverflow('unreported done drawer');
			await page.fill('#drawer .unrep textarea', 'Moved the check into the store. NOT verified: Docker');
			await page.click('#drawer .unrep [type=submit]');
			await page.waitForFunction(() => document.querySelector('#drawer .rbox .rnv')?.textContent === 'NOT verified: Docker' && !document.querySelector('#drawer .unrep'));
			const rep = await page.evaluate((i) => fetch('/api/tickets/' + i).then((r) => r.json()), uid);
			ok(rep.result?.summary === 'Moved the check into the store. NOT verified: Docker' && rep.result.by === 'human' && !rep.unreported, `[${tag}] UI-79: Add summary should record it: ${JSON.stringify(rep.result)}`);
			ok(!(await page.locator(`#board [data-open="${uid}"] .unr`).count()), `[${tag}] UI-79: the card mark goes once the summary is there`);
			await page.keyboard.press('Escape');
		}
		{ // UI-90: every done card = id + age (or the no summary mark) on line 1, the title alone on line 2 (2-line clamp); no seal / owner chip, still opens the drawer, still has its Move-to menu
			const d = page.locator('.col.done .card.dc').first(), td = page.locator('.col.todo .card').first();
			ok(await d.getAttribute('data-open') && await d.getAttribute('title'), `[${tag}] done card keeps data-open and the full title`);
			ok((await d.locator('.seal, .own').count()) === 0, `[${tag}] done card should show no priority seal or owner chip`);
			ok((await d.locator('xpath=..').locator('[data-moveto]').count()) > 0, `[${tag}] done card keeps its Move-to menu`);
			const hd = await d.boundingBox(), ht = await td.boundingBox();
			if (hd && ht) ok(hd.height < ht.height * 0.75, `[${tag}] done card (${hd.height}px) should stay well under a To do card (${ht.height}px)`);
			const lay = await page.evaluate(() => [...document.querySelectorAll('.col.done .card.dc')].map((c) => { const l = c.querySelector('.dl1'), t = c.querySelector('.ttl'), s = getComputedStyle(t);
				return { id: c.dataset.open, l1: !!l && l.firstElementChild?.classList.contains('tid') && !!l.querySelector('.age,.unr'), below: !!l && t.getBoundingClientRect().top >= l.getBoundingClientRect().bottom - 1, clamp: s.webkitLineClamp === '2' }; }));
			ok(lay.length && lay.every((x) => x.l1 && x.below && x.clamp), `[${tag}] UI-90: every done card has id + age / mark on line 1 and the title (2-line clamp) below: ${JSON.stringify(lay)}`);
			// UI-83: one outline (the wrapper draws no box of its own: it used to share the Docs view's .dn node style); Move to never covers the title; it stays up on keyboard focus only
			const wb = await d.locator('xpath=..').evaluate((e) => { const s = getComputedStyle(e); return s.borderTopWidth + ' ' + s.backgroundColor; });
			ok(wb === '0px rgba(0, 0, 0, 0)', `[${tag}] UI-83: the done card's wrapper draws a second box (${wb})`);
			if (w > 600) {
				await d.hover();
				const [tr, mr] = await Promise.all([d.locator('.ttl').boundingBox(), d.locator('xpath=..').locator('.mv summary').boundingBox()]);
				ok(tr && mr && (tr.x + tr.width <= mr.x || tr.y >= mr.y + mr.height - 1), `[${tag}] UI-83 / UI-90: Move to covers the done card's title on hover (title ${JSON.stringify(tr)}, Move to ${JSON.stringify(mr)})`);
				await d.click(); await page.waitForSelector('#drawer:not([hidden])'); await page.click('#drawer [data-close]'); await page.mouse.move(2, 2);
				ok(await d.evaluate((e) => document.activeElement === e && !e.matches(':focus-visible') && getComputedStyle(e.parentNode.querySelector('.mv summary')).opacity === '0'), `[${tag}] UI-83: after a click, the done card keeps a focus ring or its Move to`);
			}
		}
		ok((await page.evaluate((i) => fetch('/api/tickets/' + i).then((r) => r.json()), rid)).result.approved_by === 'human', `[${tag}] Approve should record the approver (human when I am is not set)`);
		{ // Approve / Reject from the drawer (same handlers, same draft key as the panel); own review tickets, so the panel checks around it stay as they are
			const mk = (title) => { const id = JSON.parse(cli('create', '--prefix', 'NY', '--title', title, '--json', '{"owner":"Claude"}')).id; cli('claim', '--agent', 'backend-1', '--id', id); cli('complete', id, '--agent', 'backend-1', '--summary', 'done it'); cli('update', id, '--json', '{"status":"review"}'); return id; };
			const st = async (id) => (await page.evaluate((i) => fetch('/api/tickets/' + i).then((r) => r.json()), id));
			const open = async (id) => { await page.keyboard.press('Escape'); await page.waitForFunction((i) => document.querySelector(`.col.review [data-open="${i}"]`), id); await page.evaluate((i) => document.querySelector(`[data-open="${i}"]`).click(), id); await visible('#drawer [data-nform=reject]', 'drawer reject form'); };
			const aid = mk('approve me'), xid = mk('reject me');
			await open(aid); await noOverflow('review drawer with decide');
			await page.click('#drawer [data-approve]'); await page.waitForFunction(() => /Approved/.test(document.querySelector('#toasts')?.textContent || ''));
			ok(await page.waitForSelector('#toasts button:has-text("Undo")', { timeout: 3000 }).then(() => true, () => false) && (await st(aid)).status === 'done', `[${tag}] Approve from the drawer: done, with Undo`);
			await open(xid);
			await page.click('#drawer [data-nform=reject] .rqd > summary'); await page.fill('#drawer [data-nform=reject] textarea', 'needs tests'); await page.click('#drawer [data-nform=reject] button[type=submit]');
			for (let n = 0; n < 50 && (await st(xid)).status !== 'todo'; n++) await page.waitForTimeout(100);
			ok((await st(xid)).notes.some((n) => n.kind === 'rejected' && n.text === 'needs tests'), `[${tag}] Reject from the drawer: back to To do with the reason in the body`);
			cli('delete', aid); cli('delete', xid);
			await page.keyboard.press('Escape'); await page.keyboard.press('i'); await visible('#npanel .none:not([hidden])', 'panel back, empty (this board is done)');
		}
		await page.waitForFunction(() => document.getElementById('needsBadge').hidden); // this board is clear
		await page.waitForSelector('#npanel .none:not([hidden])'); // the panel stays open and says so
		// the other board's question shows on that board
		await page.keyboard.press('Escape');
		const nreq = []; const onReq = (r) => /\/api\/needs/.test(r.url()) && nreq.push(r.url()); page.on('request', onReq);
		await page.goto(base + '?board=zsecond'); await page.waitForSelector('.card', { state: 'attached' });
		await page.waitForFunction(() => document.querySelector('#needsBadge .n')?.textContent === '1');
		page.off('request', onReq); // API-18: the UI asks for its own board only, never every board
		ok(nreq.length > 0 && nreq.every((u) => new URL(u).searchParams.get('board') === 'zsecond'), `[${tag}] /api/needs should carry board=zsecond: ${nreq}`);
		await page.keyboard.press('i');
		const orow = `#npList .nr[data-key="zsecond/${oid}"]`;
		await page.fill(`${orow} input[data-draft]`, 'Teal'); await page.keyboard.press('Enter');
		await page.waitForFunction(() => document.getElementById('needsBadge').hidden);
		const oans = await page.evaluate((i) => fetch('/api/b/zsecond/tickets/' + i).then((r) => r.json()), oid);
		ok(oans.notes.some((n) => n.kind === 'answer' && n.q === 'Which colour?' && n.text === 'Teal'), `[${tag}] the other board's ticket should carry the answer`);
		await page.keyboard.press('Escape');
		await page.goto(base + '?board=' + boardId); await page.waitForSelector('.card', { state: 'attached' }); // explicit: the page reopens the last board (zsecond) otherwise
		await page.keyboard.press('i'); await page.waitForSelector('#npanel .none:not([hidden])');
		ok((await page.locator('#attnSeg').count()) === 0, `[${tag}] the Needs attention chip is gone (Stuck lives in the panel)`);
		// Stuck: a doing ticket nobody touched for stale_days, and a todo whose blocker file is gone (both crafted in the JSON); the open panel picks them up
		const age = async (id, change) => { const f = join(root, 'example/tickets', `${id}.json`); await writeFile(f, JSON.stringify({ ...JSON.parse(await readFile(f, 'utf8')), ...change })); };
		const sid = JSON.parse(cli('create', '--prefix', 'ST', '--title', 'gone quiet', '--json', '{"owner":"Claude"}')).id;
		cli('claim', '--agent', 'backend-1', '--id', sid); await age(sid, { updated: '2020-01-01' });
		const mid = JSON.parse(cli('create', '--prefix', 'ST', '--title', 'lost its blocker', '--json', '{"owner":"Claude"}')).id;
		await age(mid, { blocked_by: ['GONE-1'] });
		const bk = JSON.parse(cli('create', '--prefix', 'ST', '--title', 'the blocker', '--json', '{"owner":"Claude"}')).id;
		const did = JSON.parse(cli('create', '--prefix', 'ST', '--title', 'doing while blocked', '--json', '{"owner":"Claude"}')).id;
		cli('claim', '--agent', 'backend-1', '--id', did); await age(did, { blocked_by: [bk] }); // claimed first (claim refuses a blocked ticket), blocker added in the JSON
		await refresh(); // as the 4 s poll would
		await page.waitForFunction(() => document.querySelectorAll('#npList .nb.s').length === 3);
		ok((await page.locator('#npSum').innerText()) === '3 stuck', `[${tag}] header counts: ${await page.locator('#npSum').innerText()}`);
		const srow = `#npList .nr[data-key="${boardId}/${sid}"]`, mrow = `#npList .nr[data-key="${boardId}/${mid}"]`;
		const drow = `#npList .nr[data-key="${boardId}/${did}"]`;
		ok((await page.locator(`${drow} .nd-q`).innerText()).startsWith(`In progress but blocked by ${bk} (To do)`) && (await page.locator(`${drow} [data-release]`).count()) === 1, `[${tag}] doing+blocked row names the blocker: ${await page.locator(`${drow} .nd-q`).innerText()}`);
		if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/stuck-${w}-${theme}.png` });
		ok((await page.locator(`${mrow} .nd-q`).innerText()) === 'Points at GONE-1, which was deleted. Open it to remove or replace the blocker.', `[${tag}] missing-blocker hint`);
		ok((await page.locator(`${mrow} [data-release]`).count()) === 0 && (await page.locator(`${mrow} [data-open]`).count()) === 2, `[${tag}] a missing blocker only gets Open (id + button)`);
		ok((await page.locator(`${srow} .nd-q`).innerText()).startsWith('In progress for '), `[${tag}] stale hint`);
		await noOverflow('stuck rows');
		// failed-N-times (UI-26): 3 claim+release rounds = a stuck row saying so, with a note box instead of Release; the card gets the cue; a note from the row clears both
		const fid = JSON.parse(cli('create', '--prefix', 'ST', '--title', 'keeps failing', '--json', '{"owner":"Claude"}')).id;
		for (let i = 0; i < 3; i++) { cli('claim', '--agent', 'backend-1', '--id', fid); cli('release', fid, '--agent', 'backend-1', '--reason', 'tried ' + i); }
		await refresh();
		await page.waitForFunction((i) => /^Released 3 times$/.test(document.querySelector(`#board [data-open="${i}"] .wl.fail`)?.textContent || ''), fid);
		let gid;
		{ // UI-54: the row says what happened and the last reason, the same reason once, and offers ways to start the note; a repeated note shows once
			const frow = `#npList .nr[data-key="${boardId}/${fid}"]`;
			await page.waitForSelector(`${frow} .nsg`);
			ok((await page.locator(`${frow} .nd-q`).innerText()).startsWith('Released 3 times since a person last wrote on it. Last reason: tried 2.'), `[${tag}] stuck row leads with what happened: ${await page.locator(`${frow} .nd-q`).innerText()}`);
			await page.click(`${frow} .nsg >> nth=0`);
			ok(/^These can wait/.test(await page.locator(`${frow} [data-draft]`).inputValue()), `[${tag}] a note suggestion fills the note box`);
			await page.fill(`${frow} [data-draft]`, ''); await page.dispatchEvent(`${frow} [data-draft]`, 'input');
			gid = JSON.parse(cli('create', '--prefix', 'ST', '--title', 'same wall', '--json', '{"owner":"Claude"}')).id;
			for (let i = 1; i <= 3; i++) { cli('claim', '--agent', 'backend-' + i, '--id', gid); cli('note', gid, 'C-09 fails', '--by', 'backend-' + i, '--kind', 'finding'); cli('release', gid, '--agent', 'backend-' + i, '--reason', 'C-09 fails'); }
			await refresh();
			const grow = `#npList .nr[data-key="${boardId}/${gid}"]`;
			await page.waitForSelector(grow);
			ok((await page.locator(`${grow} .nd-q`).innerText()).includes('The same reason each time: C-09 fails.'), `[${tag}] the same reason is said once: ${await page.locator(`${grow} .nd-q`).innerText()}`);
			await page.click(`${grow} .nttl`);
			await page.waitForSelector(`${grow}.open .nn li`);
			await page.waitForFunction((s) => /^backend-1, backend-2, backend-3/.test(document.querySelector(s)?.innerText || ''), `${grow} .nn li`).catch(() => {});
			ok((await page.locator(`${grow} .nn li`).count()) === 1 && /repeated 5 times/.test(await page.locator(`${grow} .nn li`).innerText()) && /^backend-1, backend-2, backend-3\b/.test(await page.locator(`${grow} .nn li`).innerText()), `[${tag}] a note repeating the one before shows once, naming each author: ${await page.locator(`${grow} .nn`).innerText()}`);
			await page.click(`${grow} .nttl`);
			cli('note', gid, 'file C-09 as its own ticket', '--by', 'human'); // a person's note clears it (deleting it would hand its id, and its history, to the 390 px pass)
		}
		await refresh();
		const frow = `#npList .nr[data-key="${boardId}/${fid}"]`;
		await page.waitForFunction((k) => !document.querySelector(`#npList .nr[data-key="${k}"]`), `${boardId}/${gid}`);
		await page.waitForSelector(`${frow} form[data-nform=notes]`);
		ok((await page.locator(`${frow} .nb`).innerText()) === 'Stuck' && (await page.locator(`${frow} [data-release]`).count()) === 0, `[${tag}] failed row is Stuck, with a note box instead of Release`);
		ok((await page.locator('#npSum').innerText()) === '4 stuck', `[${tag}] header counts the failed row: ${await page.locator('#npSum').innerText()}`);
		await noOverflow('failed stuck row');
		await page.fill(`${frow} [data-draft]`, 'try the other approach');
		await page.click(`${frow} form[data-nform=notes] button[type=submit]`);
		await page.waitForFunction((k) => !document.querySelector(`#npList .nr[data-key="${k}"]`), `${boardId}/${fid}`);
		await page.waitForFunction((i) => !document.querySelector(`#board [data-open="${i}"] .wl.fail`), fid);
		{ const ft = await page.evaluate((i) => fetch('/api/tickets/' + i).then((r) => r.json()), fid);
			ok(ft.notes.some((n) => n.kind === 'note' && n.by === 'human' && n.text === 'try the other approach') && ft.status === 'todo', `[${tag}] the row's note should be on the ticket: ${JSON.stringify(ft.notes.slice(-1))}`); }
		ok((await page.locator('#npSum').innerText()) === '3 stuck', `[${tag}] the failed row left the count: ${await page.locator('#npSum').innerText()}`);
		cli('delete', fid);
		await page.click(`${srow} [data-release]`);
		await page.waitForFunction((k) => !document.querySelector(`#npList .nr[data-key="${k}"]`), `${boardId}/${sid}`);
		const rel = await page.evaluate((i) => fetch('/api/tickets/' + i).then((r) => r.json()), sid);
		ok(rel.status === 'todo' && !rel.claim, `[${tag}] Release to To do should drop the claim: ${rel.status}`);
		cli('delete', did); cli('delete', bk);
		cli('delete', mid); // the other one goes when its ticket does
		{ // AI-50: a person's note on a done ticket is listed (Note after done) until Dismiss (Undo lists it again) or Reopen (back to To do)
			const lid = JSON.parse(cli('create', '--prefix', 'LN', '--title', 'finished then noted', '--json', '{"owner":"Claude"}')).id;
			cli('claim', '--agent', 'backend-1', '--id', lid); cli('complete', lid, '--agent', 'backend-1', '--summary', 'done it');
			await age(lid, { done_at: '2020-01-01T00:00:00+00:00' });
			cli('note', lid, 'this broke the login page', '--by', 'omri');
			await refresh();
			const lrow = `#npList .nr[data-key="${boardId}/${lid}"]`;
			await page.waitForSelector(`${lrow} [data-dismissnotes]`);
			ok(/after it was done: omri: this broke the login page/.test(await page.locator(`${lrow} .nd-q.lt`).innerText()) && (await page.locator(`${lrow} .nb`).innerText()) === 'Note after done', `[${tag}] late note row: ${await page.locator(`${lrow} .nd-q.lt`).innerText()}`);
			await noOverflow('late note row');
			await page.click(`${lrow} [data-dismissnotes]`);
			await page.waitForFunction((k) => !document.querySelector(`#npList .nr[data-key="${k}"] [data-dismissnotes]`), `${boardId}/${lid}`);
			await page.locator('#toasts > *', { hasText: 'note dismissed' }).locator('button:has-text("Undo")').click(); // not an older toast's Undo
			await page.waitForSelector(`${lrow} [data-reopen]`);
			await page.click(`${lrow} [data-reopen]`);
			await page.waitForFunction((k) => !document.querySelector(`#npList .nr[data-key="${k}"]`), `${boardId}/${lid}`);
			const lt = await page.evaluate((i) => fetch('/api/tickets/' + i).then((r) => r.json()), lid);
			ok(lt.status === 'todo' && lt.notes.at(-1).pinned && !lt.notes.at(-1).dismissed_by, `[${tag}] Reopen: back to To do, the note pinned for the next worker`);
			cli('delete', lid);
		}
		await refresh();
		await page.waitForFunction(() => document.getElementById('needsBadge').hidden);
		await page.keyboard.press('Escape');
		await page.evaluate(() => scrollTo(0, 0));
		await page.screenshot({ path: process.env.SHOTS ? `${process.env.SHOTS}/ui6-${w}-${theme}.png` : tmpdir() + '/ui6.png' });
		await noOverflow('board after needs');
		{ // New ticket (UI-10): a few fields up front, the rest folded under More; the prefix is the board's usual one, not BUG
			await page.keyboard.press('n'); await visible('#editForm', 'new ticket form');
			const front = await page.evaluate(() => [...document.querySelectorAll('#editForm > :is(label,div)')].map((l) => l.querySelector('[id^="f-"]')?.id).filter(Boolean));
			ok(front.join() === 'f-title,f-prefix,f-blocked,f-body', `[${tag}] new ticket: up front ${front}`);
			ok((await page.locator('#editForm #f-status').count()) === 0 && !/status/.test(await page.locator('#fMore > summary').innerText()), `[${tag}] new ticket: no status anywhere (it starts in To do)`);
			ok(await page.evaluate(() => { const o = document.getElementById('f-owner-dd'), p = document.getElementById('f-pseg'); return !!o && !!p && o.closest('.frow') === p.closest('.frow') && Math.abs(o.getBoundingClientRect().bottom - p.getBoundingClientRect().bottom) < 8; }), `[${tag}] new ticket: owner and priority sit on one line`);
			await rowsMatch('new ticket');
			ok(!(await page.locator('#fMore').evaluate((d) => d.open)) && (await page.locator('#fMore #f-done').count()) === 1, `[${tag}] Done when waits under a closed More`);
			{ const used = await page.evaluate(() => fetch('/api/tickets').then((r) => r.json()).then((ts) => { const c = {}; for (const t of (Array.isArray(ts) ? ts : ts.tickets)) { const m = t.id.match(/^(.+)-\d+[a-z]?$/); if (m) c[m[1]] = (c[m[1]] || 0) + 1; } return Object.entries(c).sort((a, b) => b[1] - a[1])[0][0]; }));
				const v = await page.inputValue('#f-prefix'), mem = await page.evaluate(() => localStorage.getItem('qaPrefix.example') ?? localStorage.getItem('qaPrefix.default'));
				ok(v !== 'BUG' && v === (mem ? JSON.parse(mem) : used), `[${tag}] UI-94: prefix defaults to the board's remembered / most used one (${mem || used}), not a made-up one: ${v}`); }
			await noOverflow('new ticket form');
			{ // dropdowns: Owner opens the app's list (click), Esc closes it and gives focus back, the drawer stays; type-ahead; prefix suggestions
				await page.click('#f-owner-dd'); await visible('.dd[open] .ddl li', 'owner list');
				const o = await page.evaluate(() => { const l = document.querySelector('.dd[open] .ddl'), r = l.getBoundingClientRect(); return { n: l.querySelectorAll('li[role=option]').length, owners: document.getElementById('f-owner').options.length, focus: document.activeElement === l, ad: !!l.getAttribute('aria-activedescendant'), sel: l.querySelector('[aria-selected=true]')?.textContent, cur: document.getElementById('f-owner').value, ex: document.getElementById('f-owner-dd').getAttribute('aria-expanded'), inView: r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth }; });
				ok(o.n === o.owners && o.focus && o.ad && o.sel?.startsWith(o.cur) && o.ex === 'true' && o.inView, `[${tag}] owner list: every owner, focus on it, the current one checked, inside the viewport: ${JSON.stringify(o)}`);
				await noOverflow('owner list open');
				await page.keyboard.press('Escape');
				ok(await page.evaluate(() => !document.querySelector('.dd[open]') && document.activeElement?.id === 'f-owner-dd' && !document.getElementById('drawer').hidden), `[${tag}] Esc closes the owner list, focus back on Owner, the form stays`);
				const last = await page.evaluate(() => { const s = document.getElementById('f-owner'); return s.options[s.options.length - 1].text; });
				await page.keyboard.press(last[0].toLowerCase()); // type-ahead from the closed button
				ok(await page.evaluate((t) => document.querySelector('.dd[open] .ddl li.on')?.textContent.startsWith(t), last), `[${tag}] type-ahead "${last[0]}" lands on ${last}`);
				await page.keyboard.press('Enter');
				ok(await page.inputValue('#f-owner') === last && (await page.locator('#f-owner-dd').innerText()).trim() === last, `[${tag}] Enter picks ${last}: the hidden select holds it and the button shows it`);
				await page.click('#f-prefix'); await visible('.dd[open] .ddl li', 'prefix suggestions');
				const all = await page.locator('.dd[open] .ddl li[role=option]').evaluateAll((ls) => ls.map((l) => l.dataset.v));
				ok(all.length >= 2 && !all.includes(''), `[${tag}] prefix suggestions list the board's prefixes: ${all}`);
				await page.fill('#f-prefix', ''); await page.keyboard.type(all[0][0]);
				const f = await page.locator('.dd[open] .ddl li[role=option]:not(.ddnew)').evaluateAll((ls) => ls.map((l) => [l.dataset.v, l.querySelector('mark')?.textContent]));
				ok(f.length && f.every(([v, m]) => v.startsWith(all[0][0]) && m === all[0][0]), `[${tag}] typing "${all[0][0]}" filters and marks: ${JSON.stringify(f)}`);
				await page.keyboard.press('Enter'); ok(await page.inputValue('#f-prefix') === f[0][0], `[${tag}] Enter takes the first suggestion`);
				await page.fill('#f-prefix', ''); await page.keyboard.type('QZ9');
				ok((await page.locator('.dd[open] .ddl li.ddnew').innerText()).includes('New prefix QZ9'), `[${tag}] a new prefix is offered as "+ New prefix"`);
				await page.click('.dd[open] .ddl li.ddnew'); ok(await page.inputValue('#f-prefix') === 'QZ9' && !(await page.locator('.dd[open]').count()), `[${tag}] "+ New prefix" keeps the typed prefix and closes the list`);
				await noOverflow('prefix suggestions');
			}
			await page.keyboard.press('Escape');
		}

		// proposal gate + schema (second board): an agent's ticket parks in Needs you, Accept clears it; the New ticket form lists prefixes with meanings
		const pid = JSON.parse(cliB('create', '--prefix', 'ZP', '--title', 'agent idea', '--agent', 'backend-1', '--json', '{"priority":"P2","done_when":["it works"],"body":"## Why\\nbecause"}')).id;
		await page.goto(base + '?board=zsecond'); await page.waitForSelector('.card', { state: 'attached' }); // a proposal shows on its own board
		await page.waitForFunction(() => document.querySelector('#needsBadge .n')?.textContent === '1');
		ok((await page.locator(`#board .card[data-open="${pid}"]`).count()) === 0, `[${tag}] a proposal is not a Waiting card (UI-45)`);
		ok(/^1 proposal to review/.test(await page.locator('[data-col=pending] [data-needsopen]').innerText()), `[${tag}] Waiting links to the proposal in Needs you`);
		if (w <= 600) await page.click('#tabs [data-tab=pending]'); // phone: one column at a time
		await page.click('[data-col=pending] [data-needsopen]'); // opens the panel, like i
		const prow = `#npList .nr[data-key="zsecond/${pid}"]`;
		await visible(prow, 'proposal row');
		ok(!(await page.locator(prow).innerText()).includes('it works'), `[${tag}] a collapsed proposal row hides Done when (UI-48)`);
		await page.click(`${prow} [data-ntoggle]`); // expanded: Done when and the details
		await page.waitForSelector(`${prow}.open`);
		const ptxt = await page.locator(prow).innerText();
		ok(ptxt.includes('Proposed by backend-1') && ptxt.includes('it works'), `[${tag}] proposal row should name the agent and show done_when: ${ptxt}`);
		await page.click(`${prow} [data-accept]`);
		await page.waitForFunction(() => document.getElementById('needsBadge').hidden);
		ok((await page.evaluate((i) => fetch('/api/b/zsecond/tickets/' + i).then((r) => r.json()), pid)).proposed_by === '', `[${tag}] Accept should clear proposed_by`);
		await page.keyboard.press('Escape');
		{ // UI-27: the drawer's Accept, and a title-only quick add on a schema board (created, with a toast that names what is missing in form words + Open)
			const did = JSON.parse(cliB('create', '--prefix', 'ZP', '--title', 'drawer idea', '--agent', 'backend-1', '--json', '{"priority":"P3","done_when":["ok"],"body":"## Why: because"}')).id;
			await page.goto(base + '?board=zsecond#' + did); await page.reload(); await visible('#drawer [data-accept]', 'Accept in a proposal drawer');
			await noOverflow('proposal drawer');
			await page.click('#drawer [data-accept]');
			await page.waitForFunction(() => !document.querySelector('#drawer [data-accept]') && /Accepted:/.test(document.getElementById('toasts').innerText));
			ok((await page.evaluate((i) => fetch('/api/b/zsecond/tickets/' + i).then((r) => r.json()), did)).proposed_by === '', `[${tag}] the drawer's Accept should clear proposed_by`);
			await page.keyboard.press('Escape');
			if (w <= 600) await page.click('#tabs [data-tab=todo]');
			await page.fill('.qa-t', 'quick idea'); await page.keyboard.press('Enter');
			const qt = page.locator('#toasts .toast:has(button[data-open])').last(); await qt.waitFor();
			const qtx = await qt.innerText();
			ok(/^Created ZQ-\d+\. The board's schema wants Done when, Priority filled in\./.test(qtx) && !qtx.includes('done_when'), `[${tag}] quick add on a schema board: the toast names the missing fields by their form labels: ${qtx}`);
			await noOverflow('schema warnings toast');
			await qt.locator('button[data-open]').click(); await page.waitForFunction(() => /quick idea/.test(document.querySelector('#drawer h2')?.textContent || ''));
			await page.keyboard.press('Escape');
		}
		await page.goto(base + '?board=zsecond'); await page.waitForSelector('.card', { state: 'attached' });
		await page.keyboard.press('n');
		await visible('#f-prefix-dd', 'prefix dropdown on a schema board');
		ok((await page.locator('#fMore #f-done').count()) === 0 && (await page.locator('#editForm > .rq-l #f-done').count()) === 1, `[${tag}] a required field (done_when) is never folded under More`);
		ok(await page.locator('#editForm > .rq-l.rqe').first().evaluate((l) => getComputedStyle(l).borderStyle !== 'dashed'), `[${tag}] an empty required field is not drawn as an empty-state box`);
		await page.click('#fMore > summary'); // Docs, Touches and Tags are not required here: under More
		ok((await page.locator('#f-prefix option').allInnerTexts()).includes('ZP — proposed work'), `[${tag}] prefix options should show their meaning`);
		ok((await page.locator('#editForm .rq-l.rqe').count()) >= 1, `[${tag}] empty required fields should be highlighted`);
		// CORE-77: a title like an open ticket's names that ticket above the form before Save (POST tickets/hints, nothing written)
		const twin = await page.evaluate(() => fetch('/api/b/zsecond/tickets').then((r) => r.json()).then((a) => a.find((t) => t.status !== 'done' && /^\w+ \w+ \w+/.test(t.title))));
		await page.fill('#f-title', twin.title);
		await page.waitForFunction((id) => !document.getElementById('fSim').hidden && document.getElementById('fSim').textContent.includes(id), twin.id, { timeout: 5000 });
		// form pickers: suggest existing docs/tags, but a typed value (a glob, a path that does not exist yet) is kept too
		await page.fill('#f-title', 'picker ticket');
		await page.waitForFunction((id) => !document.getElementById('fSim').textContent.includes(id), twin.id, { timeout: 5000 }); // (an earlier pass's "picker ticket" may be named now)
		await page.fill('#f-docs .pq', 'guide'); await visible('#f-docs .pl li[data-pk="docs/guide.md"]', 'docs suggestion');
		await page.keyboard.press('ArrowDown'); await page.keyboard.press('Enter'); // picks the suggestion
		await page.fill('#f-docs .pq', 'docs/new/**/*.md'); await page.keyboard.press('Enter'); // typed, not in the list
		await page.fill('#f-touches .pq', 'src/not-yet.py,'); // a comma commits
		const longP = 'src/' + 'a'.repeat(120) + '.py'; // a long path chip wraps inside the picker, no overflow
		await page.fill('#f-touches .pq', longP); await page.keyboard.press('Enter');
		await noOverflow('long path chip');
		ok(await page.evaluate(() => { const c = document.querySelector('#f-touches .pc:last-child'), p = document.getElementById('f-touches'); return c.getBoundingClientRect().right <= p.getBoundingClientRect().right + 1; }), `[${tag}] long chip should stay inside the picker`);
		await page.click('#f-touches .pc:last-child [data-pkrm]');
		await page.fill('#f-tags .pq', 'chore'); await page.keyboard.press('Enter');
		await page.fill('#f-tags .pq', 'Fresh Tag'); await page.keyboard.press('Enter');
		await page.fill('#f-docs .pq', 'AGENT_POLICY.md'); // left typed: blur must keep it
		await page.fill('#f-done', 'works');
		// CORE-78 / AI-39: a repo path the text names is a dashed chip (a click adds it to Touches); a docs glob matching nothing is named
		await page.fill('#f-body', '## Why\nFix the steps in docs/guide.md.');
		await visible('#fSugT [data-sugt="docs/guide.md"]', 'suggested touch from the body');
		ok((await page.locator('#fDocW').innerText()).includes('docs/new/**/*.md'), `[${tag}] a docs glob matching nothing should be named under Docs`);
		await page.click('#fSugT [data-sugt="docs/guide.md"]');
		ok((await page.locator('#f-touches .pc').evaluateAll(c => c.map(x => x.dataset.id))).join() === 'src/not-yet.py,docs/guide.md', `[${tag}] the clicked suggestion joins Touches`);
		await noOverflow('form hints');
		await page.fill('#f-guide', 'Work in branch feat/x\n\n  Run lint before each push  '); // guidelines (AI-52): one per line, blank lines dropped
		ok((await page.locator('#f-docs .pc').evaluateAll(c => c.map(x => x.dataset.id))).join() === 'docs/guide.md,docs/new/**/*.md,AGENT_POLICY.md', `[${tag}] docs chips (blur keeps typed text)`);
		ok((await page.locator('#f-tags .pc').evaluateAll(c => c.map(x => x.dataset.id))).join() === 'chore,fresh,tag', `[${tag}] tags chips`);
		await noOverflow('new ticket form on a schema board');
		await page.click('#f-pseg [data-fprio="P2"]');
		let ownerPick; { // dropdowns by keyboard: the schema prefix by type-ahead, the owner by arrows; the hidden <select> holds the value and the ticket is created with it
			await page.click('#f-prefix-dd'); await visible('.dd[open] .ddl li', 'schema prefix list');
			await page.keyboard.type('zq'); await page.keyboard.press('Enter');
			ok(await page.inputValue('#f-prefix') === 'ZQ' && (await page.locator('#f-prefix-dd').innerText()).trim() === 'ZQ', `[${tag}] type-ahead + Enter picks ZQ`);
			const [i, n] = await page.evaluate(() => { const s = document.getElementById('f-owner'); return [s.selectedIndex, s.options.length]; });
			await page.focus('#f-owner-dd'); await page.keyboard.press('ArrowDown');
			ok(await page.evaluate(() => document.activeElement.getAttribute('role') === 'listbox' && !!document.activeElement.getAttribute('aria-activedescendant')), `[${tag}] ArrowDown opens the owner list with focus on it`);
			await page.keyboard.press(i + 1 < n ? 'ArrowDown' : 'ArrowUp'); await page.keyboard.press('Enter');
			ownerPick = await page.evaluate((j) => document.getElementById('f-owner').options[j].value, i + 1 < n ? i + 1 : i - 1);
			ok(await page.inputValue('#f-owner') === ownerPick && await page.evaluate(() => document.activeElement.id) === 'f-owner-dd', `[${tag}] arrows + Enter pick owner ${ownerPick}, focus back on the button`);
		}
		ok((await page.inputValue('#f-priority')) === 'P2' && (await page.locator('#f-pdef').innerText()) === 'should happen', `[${tag}] the priority control sets P2 and shows its meaning`);
		// Blocked by in the form = the drawer's ticket lines: each pick adds a line (id, status, title) under the last, × removes one
		await page.click('#f-blocked .pq'); await page.keyboard.press('Enter'); await page.keyboard.press('Enter');
		const bl = await page.locator('#f-blocked .pcs > li').evaluateAll((ls) => ls.map((l) => [l.dataset.id, !!l.querySelector('.status'), Math.round(l.getBoundingClientRect().top)]));
		ok(bl.length === 2 && bl.every((x) => x[0] && x[1]) && bl[1][2] > bl[0][2], `[${tag}] two blockers = two lines, one under the other: ${JSON.stringify(bl)}`);
		await noOverflow('two blocker lines');
		await page.click(`#f-blocked .pc[data-id="${bl[0][0]}"] [data-pkrm]`);
		ok((await page.locator('#f-blocked .pc').evaluateAll((c) => c.map((x) => x.dataset.id))).join() === bl[1][0], `[${tag}] removing a blocker line leaves the other`);
		await page.press('#f-done', 'Control+Enter'); // UI-10: Ctrl+Enter saves from a textarea
		await page.waitForFunction(() => document.querySelector('#drawer h2')?.textContent !== 'New ticket', null, { timeout: 5000 });
		const made = await page.evaluate(() => fetch('/api/b/zsecond/tickets').then((r) => r.json()).then((a) => a.find((t) => t.title === 'picker ticket')));
		ok(made && made.docs.join() === 'docs/guide.md,docs/new/**/*.md,AGENT_POLICY.md' && made.touches.join() === 'src/not-yet.py,docs/guide.md' && made.tags.join() === 'chore,fresh,tag', `[${tag}] saved lists: ${JSON.stringify(made)}`);
		{ const mine = await page.evaluate(() => fetch('/api/b/zsecond/tickets/' + document.querySelector('#drawer .tid').textContent).then((r) => r.json())); // this pass's ticket
			ok(mine.owner === ownerPick, `[${tag}] the created ticket has the owner picked in the list: ${mine.owner}, want ${ownerPick}`);
			ok(mine.status === 'todo' && mine.priority === 'P2' && mine.blocked_by.join() === bl[1][0], `[${tag}] the new ticket is todo, P2, blocked by the line that stayed: ${mine.status} ${mine.priority} ${mine.blocked_by}`); }
		const madeG = await page.evaluate(() => fetch('/api/b/zsecond/tickets/' + document.querySelector('#drawer .tid').textContent).then((r) => r.json()).then((t) => t.guidelines)); // this pass's ticket (the 390px pass makes a second one)
		ok(JSON.stringify(madeG) === '["Work in branch feat/x","Run lint before each push"]', `[${tag}] saved guidelines: ${JSON.stringify(madeG)}`);
		await page.waitForFunction(() => document.querySelectorAll('#drawer .dw.gl li').length === 2, null, { timeout: 5000 }); // the drawer lists them under Guidelines
		ok((await page.locator('#drawer h3:has(+ .dw.gl)').innerText()) === 'Guidelines', `[${tag}] drawer heading for guidelines`);
		await noOverflow('drawer with guidelines');
		await page.$eval('#drawer [data-edit]', (b) => b.click()); // (the created toast may sit over it at 390px) the edit form shows them one per line and saves a change
		ok((await page.inputValue('#f-guide')) === 'Work in branch feat/x\nRun lint before each push', `[${tag}] edit form guidelines`);
		await page.fill('#f-guide', 'Work in branch feat/y');
		await page.$eval('#editForm button[type=submit]', (b) => b.click());
		await page.waitForFunction(() => document.querySelector('#drawer .dw.gl li')?.textContent === 'Work in branch feat/y', null, { timeout: 5000 });
		await page.keyboard.press('Escape');
		await page.keyboard.press('n'); await visible('#f-prefix-dd', 'new ticket form again');
		ok(await page.inputValue('#f-prefix') === 'ZQ', `[${tag}] the prefix of the last ticket made is remembered (UI-10)`);
		await page.keyboard.press('Escape');

		ok(!errs.length, `[${tag}] browser errors:\n  ` + errs.join('\n  '));
		await ctx.close();
	}
	// 4b. the view lives in the URL: a link restores it, a change rewrites it, junk is ignored
	{
		const ok0 = (c, msg) => { if (!c) throw new Error(msg); };
		const W = async (page, f, what) => page.waitForFunction(f).catch(async () => { throw new Error('url: ' + what + ' (search=' + await page.evaluate(() => location.search) + ')'); });
		const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } });
		const page = await ctx.newPage(); page.setDefaultTimeout(5000);
		const errs = []; watchErrors(page, errs);
		await page.goto(base + '?q=a&priority=P0,P9&view=graph&group=nope&pillar=zzz');
		await W(page, () => !document.getElementById('graphWrap').hidden, 'wait');
		ok0(await page.inputValue('#q') === 'a', 'url: q not restored');
		ok0(await page.locator('#prioSeg [aria-pressed=true]').allTextContents().then((a) => a.join() === 'P0'), 'url: priority not restored / junk P9 kept');
		ok0(!(await page.evaluate(() => location.search)).includes('nope'), 'url: junk value survived the rewrite');
		await page.click('#depSeg [data-dep=FREE]');
		await W(page, () => location.search.includes('dep=FREE'), 'wait');
		await page.click('#viewSeg [data-view=board]');
		await W(page, () => !location.search.includes('view=') && !location.search.includes('dep='), 'wait');
		await page.fill('#q', '');
		await page.click('#fpanel > summary');
		await page.click('#prioSeg [data-prio=P0]');
		await W(page, () => location.search === '?board=example', 'wait'); // UI-131: a link with only view params gets its board named, so a reload stays on it
		ok0(!errs.length, 'url: browser errors ' + errs.join('; '));
		await ctx.close();
	}
	// 4b2. URL-defined filters at 390px, light and dark (UI-25): every param survives load (?parent= used to be dropped before /tickets arrived), pills wrap
	// with no overflow and are 44px on touch, the Filters panel opens under its button, shows every row (no inner scroll that cuts a row) and stays put while a chip adds a pill
	for (const theme of ['light', 'dark']) {
		const ok0 = (c, msg) => { if (!c) throw new Error(`url 390/${theme}: ${msg}`); };
		const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, colorScheme: theme, hasTouch: true, isMobile: true });
		await ctx.addInitScript((t) => { try { localStorage.setItem('theme', JSON.stringify(t)); } catch {} }, theme);
		const page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page;
		const errs = []; watchErrors(page, errs);
		await page.goto(base + '?parent=DOC-1&layout=list');
		await page.waitForSelector('#board .lrow');
		const rows = await page.evaluate(() => [...document.querySelectorAll('#board .lrow')].map((r) => r.dataset.open));
		ok0(rows.length === 2 && new URL(page.url()).searchParams.get('parent') === 'DOC-1', `?parent=DOC-1 should keep the filter and list the 2 parts, got ${rows} (${page.url()})`);
		const Q = { q: 'part', owner: 'Claude', priority: 'P0,P1', agent: 'frontend', parent: 'DOC-1', comp: 'web-ui', milestone: 'v0.1', show: 'paths' };
		await page.goto(base + '?' + new URLSearchParams(Q)); await page.waitForSelector('#board');
		await page.waitForFunction(() => !document.getElementById('compSeg').hidden); // /architecture has arrived: the Component pill has its title
		const sp = new URL(page.url()).searchParams;
		ok0(Object.entries(Q).every(([k, v]) => sp.get(k) === v), `a param was dropped on load: ${page.url()}`);
		const pills = await page.evaluate(() => [...document.querySelectorAll('#pills .pill')].map((e) => { const r = e.getBoundingClientRect(); return [e.textContent, Math.round(r.left), Math.round(r.right), Math.round(r.height)]; }));
		ok0(pills.length === 8 && pills.some(([t]) => t === 'Parent: DOC-1'), `8 pills incl. Parent: DOC-1 expected, got ${JSON.stringify(pills)}`);
		ok0(pills.every(([, l, r, h]) => l >= 0 && r <= 390 && h >= 44), `pills must sit on screen and be 44px on touch: ${JSON.stringify(pills)}`);
		ok0(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'horizontal overflow with every filter set');
		await page.tap('#fpanel > summary'); await page.waitForSelector('#fpanel .fbody');
		const box = () => page.evaluate(() => { const r = document.querySelector('#fpanel .fbody').getBoundingClientRect(), s = document.querySelector('#fpanel > summary').getBoundingClientRect(); return { top: Math.round(r.top), bottom: Math.round(r.bottom), left: Math.round(r.left), right: Math.round(r.right), under: Math.round(r.top - s.bottom) }; });
		await page.waitForFunction(() => document.querySelector('#fpanel .fbody').getAnimations().every((a) => a.playState !== 'running'));
		const b0 = await box();
		ok0(b0.under >= 0 && b0.under <= 12 && b0.left >= 0 && b0.right <= 390, `Filters panel should open under its button: ${JSON.stringify(b0)}`);
		ok0(await page.evaluate(() => { const f = document.querySelector('#fpanel .fbody'); return f.scrollHeight <= f.clientHeight + 1; }), 'the Filters panel must not scroll inside (a scrolled panel cut its top row in half)');
		await page.tap('#prioSeg [data-prio="P2"]'); await page.waitForFunction(() => new URL(location.href).searchParams.get('priority') === 'P0,P1,P2');
		ok0(await page.evaluate(() => document.getElementById('fpanel').open), 'a chip tap should leave the panel open');
		const b1 = await box(); ok0(b1.top === b0.top && b1.bottom === b0.bottom, `the panel moved when a chip added a pill: ${JSON.stringify(b0)} -> ${JSON.stringify(b1)}`);
		await page.locator('#fpanel .fbody #ownerSeg [data-owner="ALL"]').tap(); // a chip further down the panel: the tap scrolls it into view
		await page.keyboard.press('Escape');
		ok0(!(await page.evaluate(() => document.getElementById('fpanel').open)), 'Esc should close the Filters panel');
		await page.tap('#pills [data-parent="ALL"]');
		await page.waitForFunction(() => !new URL(location.href).searchParams.has('parent') && !new URL(location.href).searchParams.has('owner'));
		ok0(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'horizontal overflow after removing pills');
		if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/url-filters-390-${theme}.png` });
		ok0(!errs.length, 'browser errors ' + errs.join('; '));
		await ctx.close();
	}
	// 4c. phone chrome: Next up starts collapsed at every width (a stored choice wins), touch targets >= 44px, desktop sizes unchanged
	{
		const ok0 = (c, msg) => { if (!c) throw new Error('mobile: ' + msg); };
		const heights = (page) => page.evaluate(() => ['.btn', '.chip', '#bsum', '.vico', '.tab'].flatMap((s) => [...document.querySelectorAll(s)].filter((e) => e.offsetParent).map((e) => { const r = e.getBoundingClientRect(); return [s, Math.round(r.width), Math.round(r.height)]; })));
		const D = await browser.newContext({ viewport: { width: 1400, height: 900 } }), dp = await D.newPage(); dp.setDefaultTimeout(5000);
		await dp.goto(home); await dp.waitForSelector('#nextBtn:not([hidden])');
		ok0(await dp.evaluate(() => document.getElementById('nextUp').classList.contains('m-c')), 'desktop Next up should also start collapsed with empty storage');
		const dh = await heights(dp); ok0(dh.some(([s, , h]) => s === '.btn' && h < 44), 'desktop .btn grew to 44px');
		await D.close();
		const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true }), page = await ctx.newPage(); page.setDefaultTimeout(5000);
		const errs = []; watchErrors(page, errs);
		await page.goto(home); await page.waitForSelector('#nextBtn:not([hidden])');
		ok0(await page.evaluate(() => document.getElementById('nextUp').classList.contains('m-c')), 'Next up should start collapsed at 390 with empty storage');
		await page.click('#nextBtn'); // the toggle sits in the bar (UI-47); a stored choice wins on reload
		await page.reload(); await page.waitForSelector('#nextBtn:not([hidden])');
		ok0(await page.evaluate(() => !document.getElementById('nextUp').classList.contains('m-c')), 'stored choice (top) should beat the collapsed default');
		const small = (await heights(page)).filter(([, w, h]) => h < 44 || w < 44);
		ok0(!small.length, 'targets under 44px on touch: ' + JSON.stringify(small.slice(0, 5)));
		ok0(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'horizontal overflow on touch');
		{ const top = (pg) => pg.evaluate(() => Math.round(document.querySelector('#board .card').getBoundingClientRect().top + scrollY)), M = await browser.newContext({ viewport: { width: 390, height: 844 } }), mp = await M.newPage(); // first card: <= 330px with a mouse and on touch (UI-12; UI-REFERENCE.md "Phone chrome")
			await mp.goto(home); await mp.waitForSelector('#board .card'); const mt = await top(mp); await M.close();
			ok0(mt <= 330, `first card at 390 with a mouse starts ${mt}px down (max 330)`);
			const T2 = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true }), tp = await T2.newPage(); await tp.goto(home); await tp.waitForSelector('#board .card'); const ct = await top(tp); await T2.close(); // fresh storage: this page above stored Next up open
			ok0(ct <= 330, `first card at 390 on touch starts ${ct}px down (max 330)`); }
		ok0(!errs.length, errs.join('; '));
		await ctx.close();
	}
	// 5. motion: a ticket moved behind the page's back slides (WAAPI) and ends in its new column with no leftover transform; under reduced motion nothing animates and everything still works
	for (const reducedMotion of ['no-preference', 'reduce']) {
		const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 }, reducedMotion });
		const page = await ctx.newPage(); page.setDefaultTimeout(8000);
		const errs = []; page.on('pageerror', (e) => errs.push(e.message));
		await page.addInitScript(() => { window.__anim = 0; const o = Element.prototype.animate; Element.prototype.animate = function (...a) { window.__anim++; return o.apply(this, a); }; });
		await page.goto(home); await page.waitForSelector('.card', { state: 'attached' });
		const created = JSON.parse(cli('create', '--prefix', 'MV', '--title', 'mover', '--json', '{"owner":"Claude","pillar":"API"}').toString());
		const id = created.id; await page.waitForSelector(`.col.todo .card[data-open="${id}"]`);
		await page.evaluate(() => { window.__anim = 0; });
		cli('update', id, '--json', '{"status":"doing"}');
		await page.waitForSelector(`.col.doing .card[data-open="${id}"]`);
		await page.waitForTimeout(500);
		const end = await page.evaluate((i) => { const w = document.querySelector(`.card[data-open="${i}"]`).closest('.cw'); return { tf: getComputedStyle(w).transform, running: w.getAnimations().length, anim: window.__anim }; }, id);
		ok(end.tf === 'none' && end.running === 0, `[motion/${reducedMotion}] moved card should rest in its column without a transform: ${JSON.stringify(end)}`);
		ok(reducedMotion === 'reduce' ? end.anim === 0 : end.anim > 0, `[motion/${reducedMotion}] expected ${reducedMotion === 'reduce' ? 'no' : 'some'} animation, saw ${end.anim}`);
		await page.click('[data-view="graph"]'); await page.waitForSelector('#graph', { state: 'visible' });
		const ind = await page.evaluate(() => { const b = document.querySelector('#viewSeg [aria-pressed=true]'), i = document.querySelector('#viewSeg .ind'), r = b.getBoundingClientRect(), q = i.getBoundingClientRect(); return b.dataset.view === 'graph' && Math.abs(r.left - q.left) < 2 && Math.abs(r.width - q.width) < 2; });
		ok(ind, `[motion/${reducedMotion}] view indicator should sit behind the pressed view`);
		await page.keyboard.press('g'); await page.waitForSelector('.card', { state: 'visible' });
		ok(!errs.length, `[motion/${reducedMotion}] page errors: ${errs.join('; ')}`);
		await ctx.close();
	}
	// 6. chat proposals that reference each other: "#1" waits until card 1 is created, then resolves to its id
	{
		const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } });
		const page = await ctx.newPage(); page.setDefaultTimeout(8000);
		const errs = []; page.on('pageerror', (e) => errs.push(e.message));
		await page.route('**/api/chat', (r) => r.request().method() === 'POST'
			? r.fulfill({ json: { reply: 'plan', tools: [], refs: [], proposals: [{ title: 'Alpha' }, { title: 'Beta', blocked_by: ['#1'] }] } })
			: r.fulfill({ json: { enabled: true, model: 'x' } }));
		await page.goto(home); await page.waitForSelector('.card', { state: 'attached' });
		await page.click('#chatBtn'); await page.fill('#cin', 'plan it'); await page.keyboard.press('Enter');
		await page.waitForSelector('[data-prop="1:1"][data-act="create"]');
		ok(await page.locator('[data-prop="1:1"][data-act="create"]').isDisabled(), '[chat] card 2 should wait for card 1');
		await page.click('[data-prop="1:0"][data-act="create"]'); await page.waitForSelector('[data-prop="1:1"][data-act="create"]:not([disabled])');
		await page.click('[data-prop="1:1"][data-act="create"]'); await page.waitForFunction(() => document.querySelectorAll('.prop .pm').length && [...document.querySelectorAll('.prop')].every((e) => /Created/.test(e.textContent)));
		const ids = await page.evaluate(() => [...document.querySelectorAll('.prop')].map((e) => e.textContent.match(/Created (\S+)/)[1])), b = await (await fetch(base + 'api/tickets/' + ids[1])).json();
		ok(JSON.stringify(b.blocked_by) === JSON.stringify([ids[0]]), `[chat] Beta should be blocked_by ${ids[0]}: ${JSON.stringify(b.blocked_by)}`);
		ok(!errs.length, `[chat] page errors: ${errs.join('; ')}`);
		await ctx.close();
	}
	// 6a. the chat and the ticket drawer never stack (UI-58): opening one closes the other, in both orders; Esc closes it and focus comes back
	for (const [w, h] of [[1400, 900], [390, 844]]) {
		const ctx = await browser.newContext({ viewport: { width: w, height: h } });
		const page = await ctx.newPage(); page.setDefaultTimeout(8000);
		const errs = []; page.on('pageerror', (e) => errs.push(e.message));
		await page.route('**/api/chat', (r) => r.request().method() === 'POST'
			? r.fulfill({ json: { reply: 'Look at API-1 first.', tools: [], refs: [], proposals: [] } })
			: r.fulfill({ json: { enabled: true, model: 'x' } }));
		await page.goto(home); await page.waitForSelector('#board .card', { state: 'attached' });
		const vis = (id) => page.evaluate((i) => !document.getElementById(i).hidden, id);
		// ticket first, then Ask (the palette's Ask about this board)
		await page.evaluate(() => document.querySelector('#board .card[data-open="API-1"]').click()); await page.waitForSelector('#drawer:not([hidden])');
		if (w > 600) { await page.keyboard.press('Control+k'); await page.fill('#cmdQ', 'ask claude'); await page.keyboard.press('Enter'); } // the palette's Ask about this board (keywords still match 'claude')
		else await page.evaluate(() => document.querySelector('#drawer [data-ask-about]').click()); // the drawer's own Ask about this (in its overflow menu)
		await page.waitForSelector('#chat:not([hidden])');
		ok(!(await vis('drawer')), `[chat/${w}] opening the chat should close the ticket drawer`);
		await page.waitForFunction(() => document.activeElement.id === 'cin').catch(() => ok(false, `[chat/${w}] the chat should take the focus`)); // openChat focuses after its first GET /api/chat
		await page.keyboard.press('Escape'); await page.waitForSelector('#chat', { state: 'hidden' });
		ok(!(await vis('drawer')), `[chat/${w}] Esc should close the chat and open nothing else`);
		ok(await page.evaluate(() => { const a = document.activeElement; return a && a !== document.body && !a.closest('#chat') && a.offsetParent !== null; }), `[chat/${w}] focus should come back to the page after Esc`);
		// chat first, then a ticket (a #ID link in the reply)
		if (w > 600) await page.click('#chatBtn'); else { await page.click('#mSum'); await page.click('#mbody [data-more="chat"]'); } // UI-12: Ask AI is in ⋯ on a phone
		await page.fill('#cin', 'what first?'); await page.keyboard.press('Enter');
		await page.waitForSelector('#clog .idlink[data-open="API-1"]'); await page.click('#clog .idlink[data-open="API-1"]'); await page.waitForSelector('#drawer:not([hidden])');
		ok(!(await vis('chat')), `[chat/${w}] opening a ticket should close the chat`);
		ok(await page.evaluate(() => !document.body.classList.contains('chat-open')), `[chat/${w}] the board should not keep room for a closed chat`);
		await page.keyboard.press('Escape'); await page.waitForSelector('#drawer', { state: 'hidden' });
		ok(await page.evaluate((x) => document.activeElement.id === x, w > 600 ? 'chatBtn' : 'mSum'), `[chat/${w}] focus should return to Ask (on a phone: its ⋯ menu) after the drawer it opened closes: ${await page.evaluate(() => document.activeElement.id || document.activeElement.tagName)}`);
		ok(!(await vis('chat')) && !(await vis('drawer')), `[chat/${w}] nothing should be left open`);
		ok(await page.evaluate(() => document.scrollingElement.scrollWidth <= innerWidth), `[chat/${w}] horizontal overflow`);
		ok(!errs.length, `[chat/${w}] page errors: ${errs.join('; ')}`);
		await ctx.close();
	}
	// 6b. "I am" + Mine, on a board with 2 human owners (the example board has one: the setting is hidden there)
	await mkdir(join(root, 'zteam/tickets'), { recursive: true });
	await writeFile(join(root, 'zteam/tickets/unblockd.json'), JSON.stringify({ id: 'zteam', title: 'Team board', owners: [{ name: 'Dana', kind: 'human' }, { name: 'Omri', kind: 'human' }, { name: 'Claude', kind: 'agent' }], default_owner: 'Dana', review: true }));
	const cliT = (...a) => execFileSync('python3', ['-m', 'unblockd.cli', '--dir', join(root, 'zteam/tickets'), ...a], { cwd: repo, stdio: 'pipe' }).toString();
	cliT('create', '--prefix', 'ZT', '--title', 'dana owns', '--json', '{"owner":"Dana"}');
	const zt2 = JSON.parse(cliT('create', '--prefix', 'ZT', '--title', 'agent for dana', '--json', '{"owner":"Claude"}')).id;
	cliT('claim', '--agent', 'backend-1', '--id', zt2, '--principal', 'Dana');
	cliT('create', '--prefix', 'ZT', '--title', 'omri owns', '--json', '{"owner":"Omri"}');
	for (const [w, h] of [[1400, 900], [390, 844]]) for (const theme of ['light']) { // a setting, not a look: dark is covered by the quick dark passes
		const tag = `i-am/${w}px/${theme}`;
		const ctx = await browser.newContext({ viewport: { width: w, height: h }, colorScheme: theme });
		await ctx.addInitScript((t) => { try { localStorage.setItem('theme', JSON.stringify(t)); } catch {} }, theme);
		const page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page;
		const errs = [];
		watchErrors(page, errs);
		const ok = (c, msg) => { if (!c) throw new Error(`[${tag}] ${msg}` + (errs.length ? '\n  browser errors so far:\n  ' + errs.join('\n  ') : '')); };
		const noOver = async (what) => { const sw = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]); ok(sw[0] <= sw[1], `${what}: horizontal overflow ${sw[0]} > ${sw[1]}`); };
		const cards = () => page.evaluate(() => [...document.querySelectorAll('#board .card')].map((e) => e.dataset.open).sort());
		await page.goto(home); await page.waitForSelector('.card', { state: 'attached' }); // the example board: one human, nothing to choose
		const setSum = async () => { if (w > 600) return page.click('#spanel > summary'); if (await page.evaluate(() => document.getElementById('spanel').open)) { await page.keyboard.press('Escape'); return; } await page.click('#mSum'); await page.click('#mbody [data-more="settings"]'); }; // UI-12: Settings is in ⋯ on a phone
		await setSum();
		ok(await page.locator('#setMe').isHidden(), 'the I am setting should be hidden with one human owner');
		await setSum();
		const qid = JSON.parse(cliT('create', '--prefix', 'ZT', '--title', 'question for the team', '--json', '{"owner":"Claude"}')).id;
		cliT('claim', '--agent', 'backend-1', '--id', qid); cliT('ask', qid, '--agent', 'backend-1', '--question', 'Which way?');
		const rvid = JSON.parse(cliT('create', '--prefix', 'ZT', '--title', 'agent work to review', '--json', '{"owner":"Claude"}')).id; // finished by an agent for Omri: Dana will approve it
		cliT('claim', '--agent', 'backend-1', '--id', rvid, '--principal', 'Omri'); cliT('complete', rvid, '--agent', 'backend-1', '--summary', 'did it', '--principal', 'Omri');
		await page.goto(base + '?board=zteam'); await page.waitForSelector('.card', { state: 'attached' });
		ok(await page.locator('#mineSeg').isHidden(), 'Mine should be hidden until I am is set');
		await setSum();
		await page.waitForSelector('#setMe:not([hidden])');
		await noOver('settings with I am');
		await page.click('#setMe [data-pref="me:Dana"]');
		await setSum();
		const all = await cards(); ok(all.length >= 4, `expected all tickets, got ${all}`);
		await page.click('#fpanel > summary'); await page.click('#mineSeg [data-mine="1"]');
		await page.waitForSelector('#pills [data-mine="0"]');
		const mine = await cards();
		ok(mine.length === 2 && mine.includes(zt2) && mine.includes('ZT-1'), `Mine should be what Dana owns or an agent works on for Dana: ${mine}`);
		ok(new URL(page.url()).searchParams.get('me') === '1', `URL should carry me=1: ${page.url()}`);
		await page.click('#fpanel > summary');
		await page.goto(page.url()); await page.waitForSelector('.card', { state: 'attached' }); // round trip: the link reproduces the view
		await page.waitForSelector('#pills [data-mine="0"]');
		ok(JSON.stringify(await cards()) === JSON.stringify(mine), 'reloading the link should show the same Mine view');
		await noOver('Mine view');
		if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/me-${w}-${theme}.png` });
		await page.click('#pills [data-mine="0"]'); // the pill removes it
		await page.waitForFunction(() => !new URL(location.href).searchParams.has('me') && !document.querySelector('#pills [data-mine]'));
		ok((await cards()).length === all.length, 'removing the pill should show everything again');
		await page.click('#needsBadge'); // answer from the Needs panel: the note is signed with the I am name
		const qrow = `#npList .nr[data-key="zteam/${qid}"]`;
		await page.fill(`${qrow} input[data-draft]`, 'This way'); await page.keyboard.press('Enter');
		await page.waitForFunction((k) => !document.querySelector(`#npList .nr[data-key="${k}"]`), `zteam/${qid}`);
		const ans = await page.evaluate((i) => fetch('/api/b/zteam/tickets/' + i).then((r) => r.json()), qid);
		ok(ans.notes.some((n) => n.by === 'Dana' && n.kind === 'answer' && n.q === 'Which way?' && n.text === 'This way'), `the answer should be signed Dana: ${JSON.stringify(ans.notes)}`);
		// approve in the Needs panel: the approver is recorded and the drawer says so
		const vrow = `#npList .nr[data-key="zteam/${rvid}"]`;
		await page.click(`${vrow} .nttl`); await page.click(`${vrow} [data-approve]`);
		await page.waitForFunction((k) => !document.querySelector(`#npList .nr[data-key="${k}"]`), `zteam/${rvid}`);
		const appr = await page.evaluate((i) => fetch('/api/b/zteam/tickets/' + i).then((r) => r.json()), rvid);
		ok(appr.status === 'done' && appr.result.approved_by === 'Dana' && appr.result.principal === 'Omri', `approve should record Dana: ${JSON.stringify(appr.result)}`);
		await page.keyboard.press('Escape');
		await page.evaluate((i) => document.querySelector(`#board .card[data-open="${i}"]`).click(), rvid); await page.waitForSelector('#drawer .rbox'); // the Done tab may be hidden at 390px
		ok((await page.innerText('#drawer .rbox')).includes('Done by backend-1 for Omri · approved by Dana'), `drawer Result line: ${await page.innerText('#drawer .rbox')}`);
		ok((await page.getAttribute(`#board .card[data-open="${rvid}"]`, 'title')).endsWith(' · Done by backend-1 for Omri · approved by Dana'), 'done card tooltip: title, then who did it');
		await noOver('drawer with approver');
		if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/approved-${w}-${theme}.png` });
		await page.keyboard.press('Escape');
		ok(!errs.length, 'browser errors:\n  ' + errs.join('\n  '));
		await ctx.close();
	}
	// 7. editing the architecture from the Map, on a board with no architecture folder (the empty state): add components, connect, edit, remove + Undo, delete
	await mkdir(join(root, 'zempty/tickets'), { recursive: true });
	await writeFile(join(root, 'zempty/tickets/unblockd.json'), JSON.stringify({ id: 'zempty', title: 'Empty board' }));
	{ // UI-94: a board with no tickets and nothing remembered: the New ticket form's prefix is empty with a placeholder, marked required, and saving asks for it
		const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } }), page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page;
		await page.goto(base + '?board=zempty'); await page.waitForSelector('#board .empty');
		await page.keyboard.press('n'); await page.waitForSelector('#f-prefix');
		const p = await page.evaluate(() => { const i = document.getElementById('f-prefix'); return { v: i.value, ph: i.placeholder, req: i.required, mark: !!i.closest('label').querySelector('.rq'), amber: i.closest('label').classList.contains('rqe') }; });
		ok(p.v === '' && /BUG/.test(p.ph) && p.req && p.mark && p.amber, `UI-94: empty board: prefix empty with a placeholder, marked required: ${JSON.stringify(p)}`);
		await page.fill('#f-title', 'first one'); await page.keyboard.press('Control+Enter');
		ok(await page.evaluate(() => !document.getElementById('f-prefix').checkValidity() && !!document.getElementById('editForm')), 'UI-94: saving without a prefix is stopped by the form');
		ok((await page.evaluate(() => fetch('/api/b/zempty/tickets').then((r) => r.json()).then((ts) => (Array.isArray(ts) ? ts : ts.tickets).length))) === 0, 'UI-94: nothing was created without a prefix');
		await ctx.close();
	}
	const cliE = (...a) => execFileSync('python3', ['-m', 'unblockd.cli', '--dir', join(root, 'zempty/tickets'), ...a], { cwd: repo, stdio: 'pipe' }).toString();
	const docsE = join(root, 'zempty/docs/arch'), note = (k) => readFile(join(docsE, k + '.md'), 'utf8').catch(() => null);
	cliE('create', '--prefix', 'T', '--title', 'uses web');
	const tp = join(root, 'zempty/tickets/T-1.json'), tj = JSON.parse(await readFile(tp, 'utf8'));
	await writeFile(tp, JSON.stringify({ ...tj, components: ['web'] })); // an open ticket that lists the component Web (written by hand: the note does not exist yet)
	for (const [w, h] of [[1400, 900], [390, 844]]) {
		const tag = `arch-edit/${w}px`, wide = w > 700;
		await rm(join(root, 'zempty/docs'), { recursive: true, force: true });
		const ctx = await browser.newContext({ viewport: { width: w, height: h }, colorScheme: 'dark' });
		await ctx.addInitScript(() => { try { localStorage.setItem('theme', JSON.stringify('dark')); } catch {} });
		const page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page;
		const errs = [];
		watchErrors(page, errs, /status of 400/); // the refusals this part provokes (duplicate key, delete while a ticket lists it) are 400s on purpose
		const ok = (c, msg) => { if (!c) throw new Error(`[${tag}] ${msg}` + (errs.length ? '\n  browser errors so far:\n  ' + errs.join('\n  ') : '')); };
		const noOver = async (what) => { const sw = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]); ok(sw[0] <= sw[1], `${what}: horizontal overflow ${sw[0]} > ${sw[1]}`); };
		const vis = (sel) => page.locator(sel).first().waitFor({ state: 'visible' });
		const submit = (form) => page.click(`#drawer [data-aform=${form}] button[type=submit]`);
		const addComp = async (title, key, summary = '', paths = '') => {
			await page.fill('#drawer [data-draft="an:title"]', title);
			if (key) await page.fill('#drawer [data-draft="an:key"]', key);
			await page.fill('#drawer [data-draft="an:summary"]', summary); await page.fill('#drawer [data-draft="an:paths"]', paths);
			await submit('new');
		};
		await page.goto(base + '?board=zempty');
		await page.click('#viewSeg [data-view="map"]');
		await vis('#mapMsg [data-anew]');
		ok(/no component notes yet/.test(await page.innerText('#mapMsg')) && (await page.locator('#mapIn .mc, #mapList .mc').count()) === 0, 'empty state: the button above the how-to, no cards');
		await noOver('empty state');
		// first component: the key follows the title until it is edited by hand
		await page.click('#mapMsg [data-anew]'); await vis('#drawer [data-aform=new]');
		await page.fill('#drawer [data-draft="an:title"]', 'Photo Store');
		ok(await page.inputValue('#drawer [data-draft="an:key"]') === 'photo-store', 'key derived from the title');
		await page.fill('#drawer [data-draft="an:key"]', 'photos'); await page.fill('#drawer [data-draft="an:title"]', 'Photo Storage');
		ok(await page.inputValue('#drawer [data-draft="an:key"]') === 'photos', 'a key edited by hand stays');
		await noOver('new component form');
		await addComp('Photo Storage', '', 'Stores uploaded photos.', 'src/photos/**\ninfra/s3.tf');
		await page.waitForFunction(() => document.getElementById('dTitle')?.innerText === 'Photo Storage' && document.querySelector('#mapWrap .mc'));
		ok(await note('photos') === '---\npaths: src/photos/**, infra/s3.tf\n---\n# Photo Storage\n\nStores uploaded photos.\n', 'the note is written as a plain markdown file');
		ok(await page.evaluate(() => document.activeElement?.dataset.mc) === 'photos', 'focus stays on the edited component');
		// a second one: a refused key shows inline; "a" (wide) or the toolbar opens the form
		await page.click('#drawer [data-close]');
		await page.click('#mTools [data-anew]'); await vis('#drawer [data-aform=new]');
		await addComp('Dup', 'photos');
		await page.waitForSelector('#drawer .msg.err');
		ok(/already exists/.test(await page.innerText('#drawer .msg.err')) && (await page.inputValue('#drawer [data-draft="an:title"]')) === 'Dup', 'duplicate key: refused inline, the draft stays');
		await page.click('#drawer [data-close]');
		if (wide) { await page.keyboard.press('a'); await vis('#drawer [data-aform=new]'); ok(await page.inputValue('#drawer [data-draft="an:title"]') === 'Dup', 'a draft survives closing the form'); }
		else { await page.click('#mTools [data-anew]'); await vis('#drawer [data-aform=new]'); }
		await addComp('Web', 'web', 'The page.', 'web/**');
		await page.waitForFunction(() => document.getElementById('dTitle')?.innerText === 'Web');
		ok(await page.locator('#mapWrap .mc').count() >= 2, 'two components drawn');
		// a connection, with the "save without a contract?" question once
		await page.click('#drawer [data-aadd]');
		await page.fill('#c-to .pq', 'photo'); await page.click('#c-to .pl li[data-pk]');
		await noOver('add connection form');
		await submit('conn'); await vis('#drawer .cwarn');
		ok((await note('web')).indexOf('Connections') < 0, 'nothing written while the question is open');
		await page.fill('#drawer [data-draft="ac:web:text"]', 'direct presigned PUT; never proxy bytes');
		ok(await page.locator('#drawer .cwarn').count() === 0, 'typing a contract clears the question');
		await submit('conn'); await vis('#drawer [data-cedit]');
		ok((await note('web')).endsWith('## Connections\n- [Photo Storage](photos.md) — direct presigned PUT; never proxy bytes\n'), 'the edge is one canonical line in the note');
		if (wide) ok(await page.locator('#mapSvg .eg').count() === 1, 'the edge is drawn');
		// edit the contract: Esc cancels (and does not close the panel), Enter saves
		await page.click('#drawer [data-cedit]'); await vis('#drawer .cedit input');
		await page.fill('#drawer .cedit input', 'thrown away'); await page.keyboard.press('Escape');
		ok(await page.locator('#drawer .cedit').count() === 0 && await page.locator('#drawer').isVisible() && /direct presigned/.test(await page.innerText('#drawer .mcl')), 'Esc cancels the line edit and keeps the panel');
		await page.click('#drawer [data-cedit]'); await page.fill('#drawer .cedit input', 'presigned PUT only'); await page.keyboard.press('Enter');
		await page.waitForFunction(() => /presigned PUT only/.test(document.querySelector('#drawer .mcl')?.innerText || ''));
		ok((await note('web')).includes('— presigned PUT only\n'), 'Enter saves the contract');
		// remove + Undo
		await page.click('#drawer [data-crm]'); await vis('.toast button');
		ok(!(await note('web')).includes('photos.md') && await page.locator('#drawer .mcl').count() === 0, 'remove: the line is gone');
		await page.click('.toast button');
		await page.waitForFunction(() => /presigned PUT only/.test(document.querySelector('#drawer .mcl')?.innerText || ''));
		ok((await note('web')).includes('- [Photo Storage](photos.md) — presigned PUT only\n'), 'Undo puts the same line back');
		// title + summary: hand-written prose around the managed parts stays
		await writeFile(join(docsE, 'web.md'), (await note('web')) + '\n## Notes\nWritten by hand, keep me.\n');
		await page.click('#drawer [data-aedit]'); await vis('#drawer [data-aform=edit]');
		await page.fill('#drawer [data-draft="ae:web:title"]', 'Web UI'); await page.fill('#drawer [data-draft="ae:web:summary"]', 'The single page.');
		await noOver('edit form');
		if (wide) { // the poll re-renders the panel: half-typed text and the caret stay
			await page.fill('#drawer [data-draft="ae:web:title"]', 'Web UI draft'); cliE('create', '--prefix', 'T', '--title', 'poll trigger');
			await backOnTab(page); // what the 4 s poll does, now
			ok(await page.inputValue('#drawer [data-draft="ae:web:title"]') === 'Web UI draft' && await page.evaluate(() => document.activeElement?.dataset.draft) === 'ae:web:title', 'a draft survives the 4 s poll');
			await page.fill('#drawer [data-draft="ae:web:title"]', 'Web UI');
		}
		await submit('edit');
		await page.waitForFunction(() => document.getElementById('dTitle')?.innerText === 'Web UI');
		const web = await note('web');
		ok(web.startsWith('---\npaths: web/**\n---\n# Web UI\n\nThe single page.\n\n## Connections\n- [Photo Storage]') && web.endsWith('\n## Notes\nWritten by hand, keep me.\n'), 'only title and summary changed in the note');
		// delete: refused while an open ticket lists it, then allowed
		await page.click('#drawer .ovf > summary'); await page.click('#drawer [data-adel]');
		ok(/removes 1 connection/.test(await page.innerText('#drawer .adel')), 'delete asks, and says how many connections go');
		await page.click('#drawer [data-adelgo]'); await page.waitForSelector('#drawer .adel .msg.err .idlink[data-open="T-1"]');
		ok(await note('web') !== null, 'refused: the note stays');
		await page.click('#drawer [data-acancel=del]');
		await page.evaluate(() => fetch('/api/b/zempty/tickets/T-1', { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: '{"status":"done"}' }));
		await page.click('#drawer .ovf > summary'); await page.click('#drawer [data-adel]'); await page.click('#drawer [data-adelgo]');
		await page.waitForFunction(() => !document.querySelector('#mapWrap [data-mc="web"]'));
		ok(await note('web') === null && await note('photos') !== null, 'delete removes the note');
		await noOver('after delete');
		await page.evaluate(() => fetch('/api/b/zempty/tickets/T-1', { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: '{"status":"todo"}' }));
		ok(!errs.length, 'browser errors:\n  ' + errs.join('\n  '));
		await ctx.close();
	}
	// 7b. loading states: slow /tickets and /api/needs (held until released) show skeleton bars, never "No tickets yet" or "Nothing needs you";
	// a slow write you started shows the top bar; a failed /api/needs says so
	// one thing that needs you, whatever the blocks before left on the board: the badge then shows that this answer was painted
	const oneNeed = (page) => page.route(/\/api\/needs\?board=example$/, (r) => r.fulfill({ json: [{ id: 'example', title: 'Example', items: [{ id: 'API-2', kind: 'stuck', title: 'REST endpoints', priority: 'P1', score: 1, unblocks: 0, since: '2026-01-01T00:00:00', waiting_on: '', missing_blockers: [], stale_days: 9, done_when: [], guidelines: [] }] }] }));
	{ // independent requests go out together and each part paints when its own answer lands: Docs opens while /tickets and /api/boards are still held, and asks for its data once
		const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } }), page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page; const errs = [], asked = []; watchErrors(page, errs);
		page.on('request', (r) => { const m = /\/api\/(?:b\/[^/]+\/)?(\w+)(\?|$)/.exec(r.url()); if (m) asked.push(m[1]); });
		const tg = await gate(page, '**/tickets'), bg = await gate(page, '**/api/boards'); await oneNeed(page);
		await page.goto(base + '?board=example&view=docs'); await page.waitForSelector('#dT .dn'); await page.waitForSelector('#needsBadge:not([hidden])');
		ok(tg.held === 1 && bg.held === 1, `Docs should not wait for the tickets or the board list (${tg.held}, ${bg.held})`);
		await tg.off(); await bg.off(); await page.waitForTimeout(100);
		ok(asked.filter((x) => x === 'knowledge').length <= 5 && !asked.includes('git') && !asked.includes('digest'), `Docs asked for what only the Board shows, or for its data too often: ${asked}`); // 5 = from the server's memory, its check, the suggestions, and both checked once more after the tickets (a change may have landed between)
		ok(!errs.length, 'browser errors:\n  ' + errs.join('\n  ')); await ctx.close();
	}
	{ // the first Map click: the architecture is asked for once the board is up (never while the tickets are on their way), and a click meanwhile joins that request
		const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } }), page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page; const errs = []; watchErrors(page, errs);
		const tg = await gate(page, '**/tickets'), ag = await gate(page, '**/architecture'); await oneNeed(page);
		await page.goto(base + '?board=example&view=board'); await page.waitForSelector('#needsBadge:not([hidden])'); ok(!ag.held, 'the architecture must not be asked for before the board is painted');
		await tg.off(); await page.waitForSelector('#board .card'); for (let i = 0; !ag.held && i < 40; i++) await page.waitForTimeout(50);
		ok(ag.held === 1, `the architecture should be asked for right after the first paint (${ag.held} requests)`);
		await page.click('#viewSeg [data-view="map"]'); await page.waitForTimeout(150); ok(ag.held === 1, `a Map click should join the request under way (${ag.held} requests)`);
		await ag.off(); await page.waitForSelector('#mapCards .mc'); ok(!errs.length, 'browser errors:\n  ' + errs.join('\n  ')); await ctx.close();
	}
	for (const [view, kind, shown] of [['docs', 'knowledge', '#dT .dn'], ['map', 'architecture', '#mapCards .mc']]) { // a page that opens on Docs or Map asks with the tickets: a change that only the tickets answer has must reach the view without another change
		const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } }), page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page; const errs = []; let asked = 0; watchErrors(page, errs);
		const send = (m, u, b) => fetch(`${base}api/b/example/tickets${u}`, { method: m, headers: { 'Content-Type': 'application/json' }, body: b && JSON.stringify(b) });
		ok((await send('POST', '', { id: 'DOC-90', title: 'Landed before' })).ok, 'create DOC-90');
		page.on('request', (r) => { if (r.url().replace('?suggest=0', '').endsWith('/' + kind)) asked++; });
		const tg = await gate(page, '**/tickets');
		await page.goto(base + `?board=example&view=${view}`); await page.waitForSelector(shown); await page.waitForTimeout(400); const was = asked;
		ok((await send('PATCH', '/DOC-90', { title: 'Landed between', touches: ['store/x.py'] })).ok, 'change DOC-90');
		await tg.off();
		if (view === 'docs') await page.waitForFunction(() => /Landed between/.test(document.getElementById('dT').textContent));
		else await page.waitForFunction(() => /\d/.test(document.querySelector('#mapCards [data-mc="store"] .n')?.textContent || ''));
		await page.waitForTimeout(300); ok(asked === was + 1, `${view}: one more /${kind} request, got ${asked - was}`);
		await send('DELETE', '/DOC-90'); ok(!errs.length, 'browser errors:\n  ' + errs.join('\n  ')); await ctx.close();
	}
	{ // what a page shows must be the server's answer of now, and a write must never be lost or overwrite somebody else's
		const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } }), page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page; const errs = []; watchErrors(page, errs, /status of 409/);
		const B2 = `${base}api/b/zsecond/tickets`, send = (m, u, b) => fetch(B2 + u, { method: m, headers: { 'Content-Type': 'application/json' }, body: b && JSON.stringify(b) }).then((r) => r.json()), cfg = join(root, 'zsecond/tickets/unblockd.json'), was = await readFile(cfg, 'utf8');
		const title = () => page.evaluate(() => document.querySelector('#board .card[data-open="ZZ-90"] .ttl')?.textContent), view = (v) => page.click(`#viewSeg [data-view="${v}"]`), on = (b) => page.waitForFunction((x) => document.querySelector('#bbody [aria-current=true]')?.dataset.bd === x && document.querySelector('#board .card'), b);
		const to = (b) => page.evaluate((x) => document.querySelector(`#bbody [data-bd="${x}"]`).click(), b);
		await fetch(B2); await fetch(`${base}api/b/zsecond/meta`); // the server has answered this board before
		await send('POST', '', { id: 'ZZ-90', title: 'Just made' });
		await page.goto(base + '?board=zsecond#ZZ-90'); await page.waitForFunction(() => /Just made/.test(document.querySelector('#drawer:not([hidden])')?.textContent || '')); // a link to a ticket made a moment ago opens it
		await writeFile(cfg, JSON.stringify({ ...JSON.parse(was), pillars: [...JSON.parse(was).pillars, { key: 'NEWP', name: 'New area' }] }));
		await page.goto(base + '?board=zsecond&pillar=NEWP'); await page.waitForFunction(() => document.getElementById('appTitle').textContent && !document.querySelector('#board .ld')); await page.waitForTimeout(200);
		ok(/pillar=NEWP/.test(page.url()), 'a filter link to an area added a moment ago keeps its filter: ' + page.url()); await writeFile(cfg, was);
		{ // the first /tickets answer arrives after a newer poll: dropped
			let open, n = 0; const shut = new Promise((r) => { open = r; });
			const h = async (r) => { if (n++) return r.continue(); const res = await r.fetch(); await shut; await r.fulfill({ response: res }); };
			await page.route('**/tickets', h); await page.goto(base + '?board=zsecond&view=board'); while (!n) await page.waitForTimeout(20); await page.waitForTimeout(200);
			await send('PATCH', '/ZZ-90', { title: 'Newer' }); await page.waitForFunction(() => document.querySelector('#board .card[data-open="ZZ-90"] .ttl')?.textContent === 'Newer', null, { timeout: 9000 });
			open(); await page.waitForTimeout(300); ok(await title() === 'Newer', 'an older /tickets answer overwrote a newer one: ' + await title()); await page.unroute('**/tickets', h);
		}
		{ // the edit form on a ticket that changed: refused once, the draft stays, the next Save works
			await page.click('#board .card[data-open="ZZ-90"]'); await page.click('[data-edit]'); await page.fill('#f-body', 'my draft'); await send('PATCH', '/ZZ-90', { priority: 'P1' });
			const save = () => page.evaluate(() => document.getElementById('editForm').requestSubmit());
			await save(); await page.waitForSelector('#fMsg.err'); await page.waitForSelector('#toasts .toast:has-text("Changed by someone else")'); ok(await page.inputValue('#f-body') === 'my draft', 'the draft is gone after a 409');
			await save(); await page.waitForFunction(() => !document.getElementById('editForm')); const t = await send('GET', '/ZZ-90'); ok(t.body === 'my draft', 'the second Save did not land: ' + t.body); await page.keyboard.press('Escape');
		}
		{ // a list edit from an old list is refused, works the second time, and its Undo leaves a later edit alone
			await send('PATCH', '/ZZ-90', { tags: ['one'] }); await backOnTab(page); await page.waitForTimeout(300);
			await page.click('#board .card[data-open="ZZ-90"]', { modifiers: ['Control'] }); await send('PATCH', '/ZZ-90', { tags: ['one', 'theirs'] });
			const tag = () => page.evaluate(() => { const i = document.querySelector('#bulk [data-bulk="tags"]'); i.value = 'mine'; i.dispatchEvent(new Event('change', { bubbles: true })); }), tags = async () => (await send('GET', '/ZZ-90')).tags.join();
			await tag(); await page.waitForSelector('#toasts .toast:has-text("changed since")'); ok(await tags() === 'one,theirs', 'a tag was added over somebody else\'s: ' + await tags());
			await tag(); await page.waitForSelector('#toasts .toast:has-text("1 updated")'); ok(await tags() === 'one,theirs,mine', 'the second try: ' + await tags());
			await send('PATCH', '/ZZ-90', { tags: ['later'] }); await page.click('#toasts .toast:has-text("1 updated") button'); await page.waitForSelector('#toasts .toast:has-text("Couldn\'t undo")'); ok(await tags() === 'later', 'Undo overwrote a later edit: ' + await tags());
		}
		{ // a write shows from its own reply, while /tickets is still on its way; a poll asked before the write does not put the old value back
			await send('PATCH', '/ZZ-90', { priority: 'P3' }); await page.reload(); await page.waitForSelector('#board .card[data-open="ZZ-90"]'); await page.waitForTimeout(300);
			const prio = () => page.evaluate(() => /P\d/.exec(document.querySelector('#board .card[data-open="ZZ-90"]').innerHTML)?.[0]); let open, n = 0; const shut = new Promise((r) => { open = r; });
			const h = async (r) => { n++; const res = await r.fetch(); await shut; await r.fulfill({ response: res }); }; // every /tickets answer: read now, delivered later
			await page.route('**/tickets', h); await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange'))); while (!n) await page.waitForTimeout(20); await page.waitForTimeout(200);
			await page.focus('#board .card[data-open="ZZ-90"]'); await page.keyboard.press('p'); await page.keyboard.press('1'); await page.waitForFunction(() => /P1/.test(document.querySelector('#board .card[data-open="ZZ-90"]')?.innerHTML), null, { timeout: 2000 }).catch(() => ok(false, 'the card does not show the write before /tickets answers'));
			open(); await page.waitForTimeout(400); ok(await prio() === 'P1', 'a poll asked before the write put the old value back: ' + await prio()); await page.unroute('**/tickets', h);
		}
		await to('example'); await on('example'); await page.goBack(); await on('zsecond'); await page.goForward(); await on('example'); ok(/board=example/.test(page.url()), 'Back / Forward between visited boards: ' + page.url());
		{ // switched while Docs was open: the branch notice is asked for as soon as the Board opens
			await view('docs'); await page.waitForSelector('#dT .dn'); await to('zsecond'); await page.waitForFunction(() => document.querySelector('#bbody [aria-current=true]')?.dataset.bd === 'zsecond'); await page.waitForTimeout(300);
			await Promise.all([page.waitForRequest(/\/zsecond\/git$/, { timeout: 2000 }), view('board')]);
		}
		await send('DELETE', '/ZZ-90'); ok(!errs.length, 'browser errors:\n  ' + errs.join('\n  ')); await ctx.close();
	}
	{ // a refresh that lands between pressing and letting go of a filter pill must not eat the click (the pills were rebuilt on every refresh)
		const ctx = await browser.newContext({ viewport: { width: 390, height: 844 } }), page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page; const errs = []; watchErrors(page, errs);
		await page.goto(base + '?board=zsecond&priority=P2'); await page.waitForSelector('#pills .pill', { state: 'attached' }); await page.waitForLoadState('networkidle');
		const at = await page.locator('#pills .pill').first().boundingBox(); await page.mouse.move(at.x + at.width / 2, at.y + at.height / 2); await page.mouse.down();
		const t = JSON.parse(cliB('create', '--prefix', 'ZZ', '--title', 'a refresh lands', '--json', '{"priority":"P2"}')).id; await backOnTab(page); await page.waitForSelector(`#board .card[data-open="${t}"]`, { state: 'attached' }); await page.mouse.up();
		await page.waitForFunction(() => !document.querySelector('#pills .pill') && !/[?&]priority=/.test(location.search), null, { timeout: 1500 }).catch(() => ok(false, 'a refresh in the middle of a click on a filter pill ate the click'));
		await fetch(`${base}api/b/zsecond/tickets/${t}`, { method: 'DELETE' }); ok(!errs.length, 'browser errors:\n  ' + errs.join('\n  ')); await ctx.close();
	}
	{ // the board list from the server's memory is behind an archive / unarchive made elsewhere: the strict list puts the write controls right
		for (const [kept, now] of [['archived', 'active'], ['active', 'archived']]) {
			const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } }), page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page;
			const row = { id: 'example', title: 'Example', tickets: 1, open: 1, ready: 1, needs: 0 }; let asked = 0;
			await page.route(/\/api\/boards$/, (r) => { asked++; const snap = r.request().headers()['x-unblockd-snapshot']; return r.fulfill({ json: [{ ...row, state: snap ? kept : now }], headers: snap ? { 'X-Unblockd-Snapshot': '1' } : {} }); });
			await page.goto(base + '?board=example'); await page.waitForSelector('#board .card', { state: 'attached' });
			await page.waitForFunction((ro) => document.body.classList.contains('no-write') === ro && document.getElementById('arcBan').hidden === !ro, now === 'archived');
			await page.waitForTimeout(100); ok(asked >= 2 && await page.evaluate(() => document.body.classList.contains('no-write')) === (now === 'archived'), `kept ${kept}, now ${now}: the controls follow the strict list`); await ctx.close();
		}
	}
	{ // Docs paints before the suggestions are known, says it is looking, then fills them in; a failure leaves Docs working
		const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } }), page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page; const errs = []; watchErrors(page, errs, /status of 500/);
		const k = await fetch(`${base}api/b/example/knowledge`).then((r) => r.json()), id = k.tickets[0].id; let fail = false, open, shut = new Promise((r) => { open = r; });
		await page.route(/\/knowledge\?suggest=0$/, (r) => r.fulfill({ json: { ...k, no_docs: [id], suggest: null } }));
		await page.route(/\/knowledge\?suggest=only$/, async (r) => { await shut; await (fail ? r.fulfill({ status: 500, json: { error: 'no' } }) : r.fulfill({ json: { suggest: { [id]: [{ path: 'README.md', size: 10, score: 5, why: [{ kind: 'file', name: 'x.py', where: 'heading', count: 1 }] }] } } })); });
		await page.goto(base + '?board=example&view=docs'); await page.waitForSelector('#dProb .dchk'); await page.click(`[data-dsel="t:${id}"]`); await page.waitForSelector('.dsug:has-text("Checking")');
		open(); await page.waitForSelector(`.dsug [data-dadd="${id}"]`); ok(!await page.locator('#dProb .dchk').count() && await page.locator('[data-dprob="suggest"]').count() === 1, 'the suggestions replace the "looking" note');
		{ // both are asked for together: suggestions that land first wait for Docs, then show with it
			let go; const held = new Promise((r) => { go = r; }), h = async (r) => { await held; await r.fallback(); }; await page.route(/\/knowledge\?suggest=0$/, h);
			const only = page.waitForResponse(/suggest=only$/); await page.reload(); await only; await page.waitForTimeout(150); ok(!await page.locator('#dT .dn').count(), 'suggestions alone must not draw Docs');
			go(); await page.waitForSelector('[data-dprob="suggest"]'); ok(!await page.locator('.dchk').count(), 'suggestions that came first are not looked for again'); await page.unroute(/\/knowledge\?suggest=0$/, h);
		}
		fail = true; await page.reload(); await page.waitForSelector('#dT .dn'); await page.waitForSelector('.dchk:has-text("Could not check")'); ok(await page.locator('#dT .dn').count() > 1 && !await page.locator('.dempty').count(), 'Docs still works when the suggestions fail, and says so');
		ok(!errs.length, 'browser errors:\n  ' + errs.join('\n  ')); await ctx.close();
	}
	for (const [w, h] of [[1400, 900], [390, 844]]) {
		const tag = `loading/${w}px`, ctx = await browser.newContext({ viewport: { width: w, height: h } }), page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page;
		const errs = []; watchErrors(page, errs, /status of 500/);
		const ok = (c, msg) => { if (!c) throw new Error(`[${tag}] ${msg}` + (errs.length ? '\n  browser errors:\n  ' + errs.join('\n  ') : '')); };
		const hold = () => { let go; const p = new Promise((r) => { go = r; }); return { p, go }; };
		const tk = hold(), nd = hold();
		await page.route(/\/api\/tickets$/, async (r) => { await tk.p; await r.continue(); });
		await page.route(/\/api\/needs(\?|$)/, async (r) => { await nd.p; await r.continue(); });
		await page.goto(home);
		await page.waitForSelector('#board .bload .ld');
		ok(!/No tickets yet/.test(await page.innerText('#board')), 'the board says loading, not "No tickets yet", before the first answer');
		const sw = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]); ok(sw[0] <= sw[1], `loading board: overflow ${sw}`);
		tk.go(); await page.waitForSelector('#board .card', { state: 'attached' });
		await page.keyboard.press('i'); await page.waitForSelector('#npList .ld');
		ok(await page.locator('#npEmpty').isHidden(), 'Needs you says it is checking, not "Nothing needs you", before /api/needs answers');
		if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/loading-needs-${w}.png` });
		nd.go(); await page.waitForFunction(() => !document.querySelector('#npList .ld'));
		ok(await page.locator('#npList .nr').count() > 0 || await page.locator('#npEmpty').isVisible(), 'after the answer: rows or the empty sentence');
		await page.keyboard.press('Escape');
		if (w === 1400) { // a slow write you started: the top bar, then gone; polls never show it
			ok(await page.locator('#topbar').isHidden(), 'no top bar while idle');
			const slow = hold();
			await page.route(/\/api\/tickets\/[^/]+$/, async (r) => { if (r.request().method() === 'PATCH') await slow.p; await r.continue(); });
			const id = await page.getAttribute('#board [data-col="todo"] .card', 'data-open');
			await page.evaluate(() => { const d = document.querySelector('#board [data-col="todo"] .cw details.mv'); d.open = true; });
			await page.click(`.cw:has([data-open="${id}"]) [data-moveto="doing"]`, { force: true });
			await page.waitForSelector('#topbar:not([hidden])');
			slow.go(); await page.waitForSelector('#topbar', { state: 'hidden' });
			await page.unroute(/\/api\/tickets\/[^/]+$/);
			await page.evaluate((i) => fetch(`/api/tickets/${i}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: '{"status":"todo"}' }), id);
			// a failed /api/needs: the panel says so instead of loading forever
			await page.unroute(/\/api\/needs(\?|$)/); await ctx.route(/\/api\/needs(\?|$)/, (r) => r.fulfill({ status: 500, body: '{"error":"x"}' })); // on the context: the new page gets it too
			const fresh = await ctx.newPage(); lastPage = fresh; fresh.on('pageerror', (e) => errs.push(e.message));
			await fresh.goto(home); await fresh.waitForSelector('#board .card', { state: 'attached' });
			await fresh.keyboard.press('i'); await fresh.waitForSelector('#npList .msg.err');
			ok(/tries again every 15 seconds/.test(await fresh.innerText('#npList')), 'a failed check says so and that it retries');
			await fresh.close(); lastPage = page;
		}
		ok(!errs.length, 'browser errors:\n  ' + errs.join('\n  '));
		await ctx.close();
	}
	// 8. branch evidence (branches.py writes tickets/.unblockd/branches.json; written by hand here): a todo ticket with a pushed branch
	// reads as In progress with the branch line, the drawer lists the branch and its ticket edit, the checkout notice says it is behind,
	// Move to > To do dismisses the branch, Dismiss hides the notice
	await mkdir(join(root, 'zgit/tickets/.unblockd'), { recursive: true });
	await writeFile(join(root, 'zgit/tickets/unblockd.json'), JSON.stringify({ id: 'zgit', title: 'Git board' }));
	const cliG = (...a) => execFileSync('python3', ['-m', 'unblockd.cli', '--dir', join(root, 'zgit/tickets'), ...a], { cwd: repo, stdio: 'pipe' }).toString();
	cliG('create', '--prefix', 'G', '--title', 'pushed from a cloud session'); cliG('create', '--prefix', 'G', '--title', 'nobody on it');
	const brJ = join(root, 'zgit/tickets/.unblockd/branches.json'), now = new Date().toISOString().slice(0, 19) + '+00:00';
	const long = 'feat/g-1-' + 'a-very-long-branch-name-that-must-wrap-'.repeat(2);
	await writeFile(brJ, JSON.stringify({ source: 'origin', remote: 'https://example.com/o/r', base: 'main', error: null,
		checkout: { branch: 'main', upstream: 'main', behind: 226, ahead: 1, missing: ['G-7', 'G-8', 'G-9', 'G-10'], missing_count: 267 },
		branches: [{ name: long, sha: 'a'.repeat(40), at: now, author: 'Cloud Worker', commits: 3, tickets: { 'G-1': ['name', 'file'] }, edits: { 'G-1': { status: 'doing', notes: 2 } } },
			{ name: 'refactor', sha: 'b'.repeat(40), at: now, author: 'Cloud Worker', commits: 1, tickets: { 'G-2': ['commit'] }, edits: {} }] }));
	for (const [w, h] of [[1400, 900], [390, 844]]) {
		await rm(join(root, 'zgit/tickets/.unblockd/branches_ignored.json'), { force: true }); // the wide pass dismissed G-1's branch
		const tag = `branches/${w}px`, ctx = await browser.newContext({ viewport: { width: w, height: h } }), page = await ctx.newPage(); page.setDefaultTimeout(5000); lastPage = page;
		const errs = []; watchErrors(page, errs);
		const ok = (c, msg) => { if (!c) throw new Error(`[${tag}] ${msg}` + (errs.length ? '\n  browser errors:\n  ' + errs.join('\n  ') : '')); };
		const noOver = async (what) => { const sw = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]); ok(sw[0] <= sw[1], `${what}: horizontal overflow ${sw[0]} > ${sw[1]}`); };
		await page.goto(base + '?board=zgit'); await page.waitForSelector('#board .card[data-open="G-1"]', { state: 'attached' });
		ok(await page.locator('#board [data-col="doing"] .card[data-open="G-1"] .liv.br').count() === 1, 'a todo ticket with a pushed branch is In progress, with the branch line');
		ok(await page.locator('#board [data-col="todo"] .card[data-open="G-2"]').count() === 1 && await page.locator('.card[data-open="G-2"] .liv.br').count() === 0, 'a commit mention alone leaves it in To do');
		await page.waitForSelector('#gitNote:not([hidden])');
		const gn = await page.innerText('#gitNote');
		ok(/226 commits behind origin/.test(gn) && /1 local commit not pushed/.test(gn) && /267 tickets on origin are missing here \(G-7, G-8, G-9…\)/.test(gn), `checkout notice: ${gn}`);
		await noOver('board with the notice');
		await page.evaluate(() => document.querySelector('#board .card[data-open="G-1"]').click()); await page.waitForSelector('#drawer .brl');
		const dr = await page.innerText('#drawer .brl');
		ok(dr.includes('3 commits') && dr.includes('Cloud Worker') && /In progress with 2 new notes/.test(dr) && /once the branch is merged/.test(dr), `drawer Branches: ${dr}`);
		ok(/On branch feat\/g-1-/.test(await page.innerText('#drawer .srow')), 'drawer says why it shows as In progress');
		await noOver('drawer with a long branch name');
		if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/branches-${w}.png` });
		await page.keyboard.press('Escape');
		if (w === 1400) { // Move to > To do: the branch stops counting for it (a new commit would count again)
			await page.click('.card[data-open="G-1"] ~ details.mv > summary', { force: true }).catch(() => page.evaluate(() => document.querySelector('.cw:has([data-open="G-1"]) details.mv').open = true));
			await page.evaluate(() => document.querySelector('.cw:has([data-open="G-1"]) [data-moveto="todo"]').click());
			await page.waitForSelector('#board [data-col="todo"] .card[data-open="G-1"]', { state: 'attached' });
			ok(/no longer marks it in progress/.test(await page.innerText('#toasts')), 'the toast says what moving it back did');
			ok(JSON.parse(await readFile(join(root, 'zgit/tickets/.unblockd/branches_ignored.json'), 'utf8'))['G-1'].length === 1, 'dismissed tip recorded as runtime state');
			ok(JSON.parse(await readFile(join(root, 'zgit/tickets/G-1.json'), 'utf8')).status === 'todo', 'the ticket file still says todo');
		}
		await page.click('#gitNote [data-gitdismiss]'); ok(await page.locator('#gitNote').isHidden(), 'Dismiss hides the notice');
		await Promise.all([page.waitForResponse((r) => /\/git$/.test(r.url())), page.reload()]);
		await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => setTimeout(r))));
		ok(await page.locator('#gitNote').isHidden(), 'and it stays hidden until the numbers change');
		if (w === 1400) { // origin exists but can't be read (a private repo, no token): the notice says so instead of showing nothing
			const keep = await readFile(brJ, 'utf8');
			await writeFile(brJ, JSON.stringify({ source: 'local', remote: 'https://example.com/o/private', base: 'main', checkout: null, branches: [],
				error: "could not read origin, showing this checkout's branches only: git clone: Authentication failed" }));
			await Promise.all([page.waitForResponse((r) => /\/git$/.test(r.url())), page.reload()]);
			await page.waitForSelector('#gitNote:not([hidden])');
			ok(/can't read https:\/\/example.com\/o\/private/.test(await page.innerText('#gitNote')) && /Authentication failed/.test(await page.innerText('#gitNote')), 'unreadable origin: the notice says why and what to set');
			await writeFile(brJ, keep);
		}
		{ // UI-81: slow storage notice. This machine is a native disk, so GET meta measures it fast (no notice); a slow Docker Desktop mount is simulated by rewriting meta's storage
			const native = await page.evaluate(() => fetch('/api/b/zgit/meta').then((r) => r.json()).then((m) => m.storage));
			ok(native && native.slow === false && 'passes' in native && await page.locator('#storeNote').isHidden(), `native board: no slow storage notice (${JSON.stringify(native)})`);
			const offM = await stub(page, '**/meta', async (r) => { const res = await real(r); const j = await res.json(); j.storage = { per_file_ms: 0.6, passes: 3, slow: true }; await rewrite(r, res, j); });
			await page.reload(); await page.waitForSelector('#storeNote:not([hidden])', { state: 'attached' });
			if (w <= 600) ok(await page.locator('#storeNote').isHidden(), 'a phone hides the slow storage notice (cards first)');
			else {
				const sn = await page.innerText('#storeNote');
				ok(/Slow storage: this board's files are on a Docker Desktop mount, about 75x slower to read\. For faster pages run unblockd natively or keep the project inside WSL\. How/.test(sn), `slow storage notice wording: ${sn}`);
				ok(/docs\/reference\.md#docker-desktop/.test(await page.getAttribute('#storeNote a', 'href')), 'the notice links the deploy notes');
				await noOver('board with the slow storage notice');
				await page.click('#storeNote [data-storedismiss]'); ok(await page.locator('#storeNote').isHidden(), 'Dismiss hides the slow storage notice');
				await page.reload(); await page.waitForSelector('#board .card', { state: 'attached' });
				ok(await page.locator('#storeNote').isHidden(), 'the slow storage notice stays dismissed for this board');
			}
			await offM(); await page.evaluate(() => localStorage.removeItem('unblockd.storeSeen.zgit'));
		}
		ok(!errs.length, 'browser errors:\n  ' + errs.join('\n  '));
		await ctx.close();
	}
	{ // UI-131: the board overview (the landing page), the always-open board menu, and sign-in. This server runs with sign-in off and has no
		// /api/me (an older server answers 404 the same way): the overview path runs for real. Sign-in on is the contract's routes, stubbed in the page.
		const shots = process.env.UI131_SHOTS; // a folder: screenshots of each screen (light 1400, dark 1400, 390)
		for (const [w, h, theme] of [[1400, 900, 'light'], [1400, 900, 'dark'], [390, 844, 'light']]) {
			const tag = `UI-131 ${w}px/${theme}`, errs = [];
			const ctx = await browser.newContext({ viewport: { width: w, height: h }, colorScheme: theme });
			await ctx.addInitScript((t) => { try { localStorage.setItem('theme', JSON.stringify(t)); } catch {} }, theme);
			const page = await ctx.newPage(); lastPage = page;
			watchErrors(page, errs, /status of (401|403|429)/); // the sign-in refusals and the viewer's 403 are provoked on purpose
			const noOver = async (what) => { const sw = await page.evaluate(() => document.documentElement.scrollWidth); ok(sw <= w, `[${tag}] ${what}: horizontal overflow ${sw} > ${w}`); };
			const shot = async (name) => { if (!shots) return; await page.waitForFunction(() => document.getAnimations().every((a) => a.playState !== 'running' || a.effect?.getTiming().iterations === Infinity)); await page.screenshot({ path: `${shots}/${name}-${w}-${theme}.png` }); }; // after the arrive animations
			const frame = () => page.evaluate(() => new Promise((r) => requestAnimationFrame(() => setTimeout(r, 30))));

			// sign-in OFF: 2+ boards and a bare address = the overview; a card opens its board (?board= pushed), Back returns, the logo and the board menu lead back
			await page.goto(base);
			await page.waitForSelector('#ovw:not([hidden]) .ovc .ovo');
			const ov = await page.evaluate(() => ({ cards: [...document.querySelectorAll('#ovGrid .ovo')].map((b) => b.dataset.bd), counts: document.querySelector('#ovGrid .ovn')?.innerText, add: !!document.querySelector('#ovGrid .ovc.add'), role: document.querySelectorAll('#ovGrid .role').length, acct: document.getElementById('upanel').hidden, title: document.getElementById('appTitle').textContent, bar: getComputedStyle(document.getElementById('bar')).display, tickets: performance.getEntriesByType('resource').filter((e) => /\/tickets$/.test(e.name)).length }));
			ok(ov.cards.includes('example') && ov.cards.includes('zsecond') && /open/.test(ov.counts) && /ready/.test(ov.counts) && ov.add && !ov.role && ov.acct && ov.title === 'All boards' && ov.bar === 'none' && !ov.tickets, `[${tag}] the overview: one card per board with counts, a New board card, no role or account (sign-in off), no board loaded: ${JSON.stringify(ov)}`);
			await noOver('overview'); await shot('overview');
			await page.click('#ovGrid .ovo[data-bd="zsecond"]');
			await page.waitForURL(/[?&]board=zsecond/); await page.waitForSelector('#board .card', { state: 'attached' });
			ok(await page.locator('#ovw').isHidden() && (await page.locator('#appTitle').innerText()) === 'Second board', `[${tag}] a card opens its board`);
			await page.goBack(); await page.waitForSelector('#ovw:not([hidden])');
			ok(!/board=/.test(page.url()) && (await page.locator('#appTitle').innerText()) === 'All boards', `[${tag}] Back returns to the overview: ${page.url()}`);
			await page.goForward(); await page.waitForFunction(() => document.getElementById('ovw').hidden && document.getElementById('appTitle').textContent === 'Second board');
			await page.click('#bsum'); await page.waitForSelector('#bbody [data-bd="__all"]');
			ok(await page.locator('#bbody [data-bd="__new"]').count() === 1, `[${tag}] the board menu ends with All boards and New board…`);
			await page.click('#bbody [data-bd="__all"]'); await page.waitForSelector('#ovw:not([hidden])');
			ok(/[?&]boards=all/.test(page.url()) && await page.locator('#ovGrid .ovc.cur .ovo[data-bd="zsecond"]').count() === 1, `[${tag}] All boards: the overview, the board you came from marked`);
			await page.goBack(); await page.waitForFunction(() => document.getElementById('ovw').hidden && document.getElementById('appTitle').textContent === 'Second board');
			await page.click('#logo'); await page.waitForSelector('#ovw:not([hidden])'); // the logo opens it too
			await page.keyboard.press('Control+k'); await page.waitForSelector('#cmdk:not([hidden])');
			ok(/Open Example|Open/.test(await page.locator('#cmdL').innerText()) && !/New ticket/.test(await page.locator('#cmdL').innerText()), `[${tag}] the palette on the overview offers boards, not board commands`);
			await page.keyboard.press('Escape');
			{ // New board from the overview: the drawer's form, POST /api/boards (stubbed: no folder is made), then the new board's page
				let body = null;
				const off = await stub(page, '**/api/boards', async (r) => { if (r.request().method() !== 'POST') return r.fallback(); body = r.request().postDataJSON(); await r.fulfill({ status: 201, json: { id: 'zsecond', title: 'Second board' } }); });
				await page.click('#ovGrid .ovc.add'); await page.waitForSelector('#drawer:not([hidden]) #boardForm');
				await page.fill('#b-id', 'Bad Id'); await page.click('#boardForm [type=submit]');
				ok(/a-z 0-9/.test(await page.locator('#bMsg').innerText()), `[${tag}] a bad board id is refused in the form, how to fix it said`);
				await page.fill('#b-id', 'payments'); await page.fill('#b-title', 'Payments');
				await Promise.all([page.waitForURL(/[?&]board=zsecond/), page.click('#boardForm [type=submit]')]);
				ok(body?.id === 'payments' && body?.title === 'Payments', `[${tag}] Create board posts id and title: ${JSON.stringify(body)}`);
				await off();
			}
			{ // 0 boards: the overview is the create form. 1 board: straight in, and the board menu is still a button with New board (it used to be inert)
				const off0 = await stub(page, '**/api/boards', async (r) => r.request().method() === 'GET' ? r.fulfill({ json: [] }) : r.fallback());
				await page.goto(base); await page.waitForSelector('#ovGrid .ovfirst #boardForm');
				ok(/Create your first board/.test(await page.locator('#ovGrid').innerText()), `[${tag}] no boards: the overview says so and holds the form`);
				await noOver('overview, no boards'); await shot('overview-empty');
				await off0();
				const off1 = await stub(page, '**/api/boards', async (r) => { if (r.request().method() !== 'GET') return r.fallback(); const res = await real(r); await rewrite(r, res, (await res.json()).filter((b) => b.id === 'example')); });
				await page.goto(base); await page.waitForSelector('#board .card', { state: 'attached' });
				ok(await page.locator('#ovw').isHidden() && !(await page.locator('#bsum').evaluate((e) => e.inert)), `[${tag}] one board: straight in, the title is still a button`);
				await page.click('#bsum'); await page.waitForSelector('#bbody [data-bd="__new"]');
				ok(await page.locator('#bbody [data-bd="__all"]').count() === 1, `[${tag}] one board: the menu has All boards and New board…`);
				await page.keyboard.press('Escape'); await off1();
			}

			// sign-in ON (stubbed): the contract's /api/me, /api/session, keys, users and members
			const S = { on: false, must: false, admin: true, keys: [], users: [{ name: 'dana', display: 'Dana Levi', server_admin: true, disabled: false, must_change: false, created: '2026-12-21', boards: { example: 'admin' } }], members: [{ user: 'dana', display: 'Dana Levi', role: 'admin' }], early: [] };
			const meJ = () => ({ users_on: true, user: 'dana', display: 'Dana Levi', server_admin: S.admin, must_change: S.must, can_create_boards: S.admin,
				boards: { example: { role: 'admin', can: ['ticket.edit', 'chat', 'board.config', 'members', 'ticket.delete'] }, zsecond: { role: 'viewer', can: ['read'] } } });
			const J = (r, status, json) => r.fulfill({ status, json });
			await page.goto('about:blank'); // leave the page above first: what it still asks for in the background is not the signed-out page asking
			await page.route('**/api/**', (r) => { // anything the stubs below don't answer: 401 before sign-in (and noted), 403 while a new password is due, else the real server
				const u = new URL(r.request().url()).pathname;
				if (!S.on) { S.early.push(u); return J(r, 401, { error: 'sign in, or use a personal key (unblockd keys add)', code: 'signin' }); }
				if (S.must) return J(r, 403, { error: 'choose a new password first', code: 'must_change' });
				return r.fallback();
			});
			await page.route('**/api/boards', async (r) => { if (!S.on || r.request().method() !== 'GET') return r.fallback(); const res = await real(r); await rewrite(r, res, (await res.json()).filter((b) => ['example', 'zsecond'].includes(b.id)).map((b) => ({ ...b, needs: b.id === 'example' ? 2 : 0, role: b.id === 'example' ? 'admin' : 'viewer' }))); });
			await page.route('**/api/me', (r) => S.on ? J(r, 200, meJ()) : J(r, 401, { error: 'sign in', code: 'signin' }));
			await page.route('**/api/session', (r) => {
				if (r.request().method() === 'DELETE') { S.on = false; return J(r, 200, {}); }
				const b = r.request().postDataJSON();
				if (b.password === 'slow') return J(r, 429, { error: 'too many tries', retry_after_s: 2 });
				if (b.name !== 'dana' || b.password !== 'right-password') return J(r, 401, { error: 'wrong name or password', code: 'signin' });
				S.on = true; S.must = true; return J(r, 200, { user: 'dana', must_change: true });
			});
			await page.route('**/api/me/password', (r) => { S.must = false; return J(r, 200, {}); });
			await page.route('**/api/me/keys**', (r) => {
				const m = r.request().method();
				if (m === 'GET') return J(r, 200, S.keys);
				if (m === 'POST') { const k = { id: 'ab12cd34', label: r.request().postDataJSON().label, kind: 'personal', created: new Date().toISOString(), last_used: null }; S.keys.push(k); return J(r, 201, { id: k.id, label: k.label, secret: 'ubk_ab12cd34_s3cretS3cretS3cretS3cretS3cretS3c' }); }
				S.keys = S.keys.filter((k) => !r.request().url().endsWith('/' + k.id)); return J(r, 200, {});
			});
			await page.route('**/api/users**', (r) => {
				const m = r.request().method(), n = decodeURIComponent(new URL(r.request().url()).pathname.split('/')[3] || '');
				if (m === 'GET') return J(r, 200, S.users);
				if (m === 'POST') { const b = r.request().postDataJSON(); S.users.push({ name: b.name, display: b.display || b.name, server_admin: !!b.server_admin, disabled: false, must_change: true, created: '2026-12-21', boards: {} }); return J(r, 201, { name: b.name, password: 'one-time-Pw-1234' }); }
				const u = S.users.find((x) => x.name === n), b = r.request().postDataJSON(); Object.assign(u, b.disabled != null ? { disabled: b.disabled } : {}, b.server_admin != null ? { server_admin: b.server_admin } : {});
				return J(r, 200, { ...u, ...(b.reset_password ? { password: 'one-time-Pw-5678' } : {}) });
			});
			await page.route('**/api/b/*/members**', (r) => {
				const m = r.request().method(), u = decodeURIComponent(new URL(r.request().url()).pathname.split('/')[5] || '');
				if (m === 'GET') return J(r, 200, S.members);
				if (m === 'PUT') { const x = S.members.find((y) => y.user === u); if (x) x.role = r.request().postDataJSON().role; else S.members.push({ user: u, display: u, role: r.request().postDataJSON().role }); return J(r, 200, {}); }
				S.members = S.members.filter((y) => y.user !== u); return J(r, 200, {});
			});
			await page.route('**/api/b/zsecond/tickets/*', (r) => r.request().method() === 'PATCH' ? J(r, 403, { error: 'you are a viewer on zsecond; ask an admin of zsecond to make you a member' }) : r.fallback());

			await page.goto(base);
			await page.waitForSelector('#gate:not([hidden]) #signinForm');
			ok(await page.locator('.wrap').isHidden() && JSON.stringify(S.early) === '[]', `[${tag}] sign-in on, no session: only the sign-in screen, no board request: ${S.early}`);
			await noOver('sign-in'); await shot('signin');
			await page.fill('#g-name', 'dana'); await page.fill('#g-pw', 'nope-nope'); await page.click('#gGo');
			await page.waitForFunction(() => /wrong name or password/.test(document.getElementById('gMsg').textContent));
			await page.fill('#g-pw', 'slow'); await page.click('#gGo');
			await page.waitForFunction(() => /Try again in \d+ s/.test(document.getElementById('gMsg').textContent) && document.getElementById('gGo').disabled);
			await page.waitForFunction(() => !document.getElementById('gGo').disabled, null, { timeout: 5000 }); // retry_after_s 2: the button comes back
			await page.fill('#g-pw', 'right-password'); await page.click('#gGo');
			await page.waitForSelector('#gate #gpwForm');
			ok(/Choose a new password/.test(await page.locator('#gate h1').innerText()) && /at least 10 characters/.test(await page.locator('#gate').innerText()), `[${tag}] must_change: the new-password screen with its rule`);
			await noOver('new password'); await shot('change-password');
			await page.fill('#gpw-old', 'right-password'); await page.fill('#gpw-new', 'short'); await page.fill('#gpw-rep', 'short'); await page.click('#gpwForm [type=submit]');
			ok(/at least 10 characters/.test(await page.locator('#gpwForm .msg').innerText()), `[${tag}] a short new password is refused in the form`);
			await page.fill('#gpw-new', 'a-much-longer-one'); await page.fill('#gpw-rep', 'a-much-longer-one'); await page.click('#gpwForm [type=submit]');
			await page.waitForSelector('#ovw:not([hidden]) .ovo[data-bd="example"]');
			const on = await page.evaluate(() => ({ gate: document.getElementById('gate').hidden, roles: [...document.querySelectorAll('#ovGrid .role')].map((r) => r.textContent), needs: document.querySelector('#ovGrid .ovc .nd')?.innerText, add: !!document.querySelector('#ovGrid .ovc.add'), acct: !document.getElementById('upanel').hidden, sub: document.getElementById('ovSub').textContent }));
			ok(on.gate && on.roles.join() === 'Admin,Viewer' && /2\s*needs you|2\s*need you/.test(on.needs || '') && on.add && on.acct && /signed in as Dana Levi/.test(on.sub), `[${tag}] after sign-in: the overview with roles, Needs-you counts, New board, the account menu: ${JSON.stringify(on)}`);
			await noOver('overview, signed in'); await shot('overview-signed-in');
			// the account menu: Change password, Personal keys (the secret shown once), Users (server admin), Sign out
			await page.click('#uSum'); await page.waitForSelector('#upanel[open] #ubody [data-acct="keys"]');
			ok((await page.locator('#ubody').innerText()).match(/Change password[\s\S]*Personal keys[\s\S]*Users[\s\S]*Sign out/), `[${tag}] the account menu lists its items`);
			await noOver('account menu'); await shot('account-menu');
			await page.click('#ubody [data-acct="keys"]'); await page.waitForSelector('#drawer #keyForm');
			await page.fill('#k-label', 'laptop CLI'); await page.click('#keyForm [type=submit]');
			await page.waitForSelector('#drawer .reveal #rvIn');
			ok((await page.inputValue('#rvIn')).startsWith('ubk_ab12cd34_') && /won’t be shown again/.test(await page.locator('#drawer .reveal').innerText()) && /laptop CLI/.test(await page.locator('#drawer .ulist').innerText()), `[${tag}] a new key: shown once with Copy, listed`);
			await noOver('personal keys'); await shot('keys');
			await page.click('#drawer [data-krevoke]'); ok(/Click again/.test(await page.locator('#drawer [data-krevoke]').innerText()), `[${tag}] Revoke asks for a second click`);
			await page.click('#drawer [data-krevoke]'); await page.waitForFunction(() => !document.querySelector('#drawer [data-krevoke]') && !document.querySelector('#drawer .reveal'));
			await page.keyboard.press('Escape'); await page.waitForSelector('#drawer', { state: 'hidden' });
			await page.click('#uSum'); await page.click('#ubody [data-acct="users"]'); await page.waitForSelector('#drawer .ulist li');
			await page.fill('#u-name', 'sam'); await page.fill('#u-disp', 'Sam Cohen'); await page.click('#userForm [type=submit]');
			await page.waitForFunction(() => document.getElementById('rvIn')?.value === 'one-time-Pw-1234' && /Sam Cohen/.test(document.querySelector('#drawer .ulist').innerText));
			await page.click('#drawer [data-udis="sam"]'); await page.waitForFunction(() => /Disabled/.test(document.querySelector('#drawer .ulist').innerText) && /sam is disabled/.test(document.getElementById('toasts').innerText));
			ok(!(await page.locator('#drawer [data-udis="dana"]').count()), `[${tag}] Users: you can't disable yourself`);
			await noOver('Users'); await shot('users');
			await page.keyboard.press('Escape'); await page.waitForSelector('#drawer', { state: 'hidden' });
			// open a board from the overview, Back returns; Members… in the board menu (board admins)
			await page.click('#ovGrid .ovo[data-bd="example"]'); await page.waitForURL(/[?&]board=example/); await page.waitForSelector('#board .card', { state: 'attached' });
			ok(!(await page.evaluate(() => document.body.classList.contains('no-write'))) && await page.locator('#newBtn').isVisible() === (w > 600 || true), `[${tag}] an admin keeps every control`);
			await page.click('#bsum'); await page.click('#bbody [data-bd="__members"]'); await page.waitForSelector('#drawer .ulist li');
			await page.fill('#m-user', 'sam'); await page.click('#memForm [type=submit]');
			await page.waitForFunction(() => /sam/.test(document.querySelector('#drawer .ulist').innerText) && /sam is a member now/.test(document.getElementById('mMsg').textContent));
			await noOver('Members'); await shot('members');
			await page.keyboard.press('Escape'); await page.waitForSelector('#drawer', { state: 'hidden' });
			await page.goBack(); await page.waitForSelector('#ovw:not([hidden])');
			// a viewer: the write controls are hidden, and a write that still gets through (a keyboard verb) toasts the server's 403
			await page.click('#ovGrid .ovo[data-bd="zsecond"]'); await page.waitForURL(/[?&]board=zsecond/);
			S.admin = false; await page.reload(); await page.waitForSelector('#board .card', { state: 'attached' }); // no longer a server admin (who is admin everywhere): a viewer here
			const ro = await page.evaluate(() => ({ cls: document.body.className, newBtn: getComputedStyle(document.getElementById('newBtn')).display, chat: getComputedStyle(document.getElementById('chatBtn')).display, mv: [...document.querySelectorAll('#board details.mv')].filter((d) => getComputedStyle(d).display !== 'none').length, qa: [...document.querySelectorAll('.qa')].filter((d) => getComputedStyle(d).display !== 'none').length }));
			ok(/no-write/.test(ro.cls) && ro.newBtn === 'none' && ro.chat === 'none' && !ro.mv && !ro.qa, `[${tag}] a viewer sees no New ticket, Ask AI, Move to or quick add: ${JSON.stringify(ro)}`);
			if (w <= 600) await page.click('#tabs [data-tab="todo"]'); // a phone shows one column at a time
			await page.click('#board [data-col="todo"] .card[data-open]'); await page.waitForSelector('#drawer:not([hidden]) #dTitle'); // the peek drawer: its status buttons are hidden too, the 4 key still reaches the server
			ok(!(await page.locator('#drawer [data-setstatus]').filter({ visible: true }).count()), `[${tag}] a viewer's drawer has no status buttons`);
			await page.keyboard.press('4');
			await page.waitForFunction(() => /you are a viewer on zsecond/.test(document.getElementById('toasts').innerText));
			await noOver('viewer board'); await shot('viewer');
			await page.keyboard.press('Escape'); await page.waitForSelector('#drawer', { state: 'hidden' });
			// sign out: the sign-in screen again
			await page.click('#uSum'); await page.click('#ubody [data-acct="out"]');
			await page.waitForSelector('#gate:not([hidden]) #signinForm');
			ok(!S.on, `[${tag}] Sign out ended the session`);
			ok(!errs.length, `[${tag}] browser errors:\n  ` + errs.join('\n  '));
			await ctx.close();
		}
	}
	{ // CORE-170: archive, delete (24 h to restore) and restore boards. GET /api/boards and PATCH /api/boards/<id> are stubbed with the contract's
		// shapes: example active, zsecond archived, zold deleting (a listing-only board). Sign-in off first (every action offered), then roles.
		const shots = process.env.LC_SHOTS; // a folder: <view>-<theme>-<width>.png
		const PA = '2026-12-23T21:40:00Z';
		for (const [w, h, theme] of [[1400, 900, 'light'], [1400, 900, 'dark'], [390, 844, 'light']]) {
			const tag = `CORE-170 ${w}px/${theme}`, errs = [];
			const ctx = await browser.newContext({ viewport: { width: w, height: h }, colorScheme: theme });
			await ctx.addInitScript((t) => { try { localStorage.setItem('theme', JSON.stringify(t)); } catch {} }, theme);
			const page = await ctx.newPage(); lastPage = page;
			watchErrors(page, errs, /status of 400/); // the env-listed refusal is provoked on purpose
			const noOver = async (what) => { const sw = await page.evaluate(() => document.documentElement.scrollWidth); ok(sw <= w, `[${tag}] ${what}: horizontal overflow ${sw} > ${w}`); };
			const shot = async (name) => { if (!shots) return; await page.waitForFunction(() => document.getAnimations().every((a) => a.playState !== 'running' || a.effect?.getTiming().iterations === Infinity)); await page.screenshot({ path: `${shots}/${name}-${theme}-${w}.png` }); };
			const ST = { example: 'active', zsecond: 'archived', zold: 'deleting' }, sent = [], S = { refuse: false, me: null };
			const J = (r, status, json) => r.fulfill({ status, json });
			await page.route('**/api/boards', async (r) => { if (r.request().method() !== 'GET') return r.fallback(); const res = await real(r);
				const l = (await res.json()).filter((b) => ['example', 'zsecond'].includes(b.id)).concat([{ id: 'zold', title: 'Old experiments', tickets: 3, open: 2, ready: 0 }]);
				await rewrite(r, res, l.map((b) => ({ ...b, state: ST[b.id], ...(ST[b.id] === 'deleting' ? { purge_after: PA } : {}) })).filter((b) => !S.me || b.state !== 'deleting')); });
			await page.route('**/api/boards/*', (r) => { const id = decodeURIComponent(new URL(r.request().url()).pathname.split('/').pop()), st = r.request().postDataJSON().state; sent.push(`${id}:${st}`);
				if (S.refuse) return J(r, 400, { error: `board ${id} comes from TICKETS_DIR / UNBLOCKD_BOARDS: remove it from that list and restart the server` });
				ST[id] = st; return J(r, 200, { id, state: st, ...(st === 'deleting' ? { purge_after: PA } : {}) }); });
			await page.route('**/api/me', (r) => S.me ? J(r, 200, S.me) : r.fallback());
			const until = await page.evaluate((p) => { const d = new Date(p); return d.toLocaleDateString([], { weekday: 'short' }) + ' ' + d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }); }, PA); // the viewer's local time

			// the overview: active cards, then Archived (muted, still opens), then Deleted (restore until <local time> + Restore); a poll changes nothing
			await page.goto(base); await page.waitForSelector('#ovGrid .ovdel li');
			const ov = await page.evaluate(() => ({ act: [...document.querySelectorAll('#ovGrid .ovc:not(.arc):not(.add) .ovo')].map((b) => b.dataset.bd), arc: [...document.querySelectorAll('#ovGrid .ovc.arc .ovo')].map((b) => b.dataset.bd), secs: [...document.querySelectorAll('#ovGrid .ovsec')].map((s) => s.firstChild.textContent.trim()), del: document.querySelector('#ovGrid .ovdel').innerText, sub: document.getElementById('ovSub').textContent, menu: [...document.querySelectorAll('#bbody [data-bd]')].map((b) => b.dataset.bd) }));
			ok(ov.act.join() === 'example' && ov.arc.join() === 'zsecond' && ov.secs.join() === 'Archived,Deleted' && ov.del.includes('Old experiments') && ov.del.includes('restore until ' + until) && /Restore/.test(ov.del) && /^2 boards/.test(ov.sub), `[${tag}] the overview's sections: ${JSON.stringify(ov)} (want restore until ${until})`);
			ok(!ov.menu.includes('zsecond') && !ov.menu.includes('zold'), `[${tag}] the board menu lists neither archived nor deleting boards: ${ov.menu}`);
			const poll = () => Promise.all([page.waitForResponse((r) => /\/api\/boards$/.test(r.url())), page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))]).then(() => page.evaluate(() => new Promise((r) => requestAnimationFrame(() => setTimeout(r))))); // the overview's poll, now
			const html0 = await page.locator('#ovGrid').innerHTML(); await poll(); ok(html0 === await page.locator('#ovGrid').innerHTML(), `[${tag}] an idle poll leaves the overview as it was (the time is fixed, not counting down)`);
			await noOver('overview with Archived + Deleted'); await shot('overview');
			// a card's ⋯: Archive / Delete on an active board, Unarchive / Delete on an archived one; the deleting row has none
			await page.click('#ovGrid .ovc:has(.ovo[data-bd="zsecond"]) .ovf>summary');
			ok((await page.locator('#ovGrid .ovc:has(.ovo[data-bd="zsecond"]) .ovm').innerText()).replace(/\s+/g, ' ').trim() === 'Unarchive board Delete board…', `[${tag}] an archived card's ⋯ offers Unarchive and Delete`);
			await page.click('#ovGrid .ovc:has(.ovo[data-bd="example"]) .ovf>summary'); // opening one closes the other (MENUS)
			ok(await page.locator('#ovGrid .ovf[open]').count() === 1 && (await page.locator('#ovGrid .ovf[open] .ovm').innerText()).replace(/\s+/g, ' ').trim() === 'Archive board… Delete board…', `[${tag}] an active card's ⋯ offers Archive and Delete, one menu open at a time`);
			{ const bx = await page.locator('#ovGrid .ovf[open]>summary').boundingBox(); ok(bx.width >= 36 && bx.height >= 36, `[${tag}] the ⋯ button is a full control: ${JSON.stringify(bx)}`); }
			await noOver('card menu'); await shot('card-menu');
			// Delete: the drawer form says what happens and until when; a refusal shows there in the server's words; then hidden, toast with Undo
			await page.click('#ovGrid .ovf[open] [data-bact="delete"]'); await page.waitForSelector('#drawer:not([hidden]) [data-bgo="delete"]');
			const dc = await page.evaluate(() => ({ t: document.getElementById('dTitle').textContent, p: document.querySelector('#drawer .scrnote').innerText, f: document.activeElement.textContent }));
			const goCls = await page.locator('#drawer [data-bgo]').getAttribute('class');
			ok(dc.t === 'Delete Example project?' && /Hidden now for everyone/.test(dc.p) && /Restore it until \w+/.test(dc.p) && /\.unblockd-trash/.test(dc.p) && /danger/.test(goCls) && (await page.locator('#drawer [data-bgo]').innerText()) === 'Delete board' && dc.f === 'Cancel', `[${tag}] the delete confirm: ${JSON.stringify(dc)} ${goCls}`);
			await noOver('delete confirm'); await shot('delete-confirm');
			S.refuse = true; await page.click('#drawer [data-bgo]');
			await page.waitForFunction(() => /TICKETS_DIR/.test(document.getElementById('bgMsg').textContent));
			ok(!(await page.locator('#drawer').isHidden()) && !(await page.locator('#drawer [data-bgo]').isDisabled()), `[${tag}] a refused delete stays in the form, the button usable again`);
			S.refuse = false; await page.click('#drawer [data-bgo]');
			await page.waitForSelector('#drawer', { state: 'hidden' });
			await page.waitForFunction((u) => document.getElementById('toasts').innerText.includes('Deleted Example project: restore until ' + u), until);
			ok(sent.slice(-1)[0] === 'example:deleting' && (await page.locator('#ovGrid .ovdel').innerText()).includes('Example project') && !(await page.locator('#ovGrid .ovc .ovo[data-bd="example"]').count()), `[${tag}] Delete board: PATCH deleting, the board moves to Deleted: ${sent}`);
			await page.click('#toasts button:has-text("Undo")');
			await page.waitForSelector('#ovGrid .ovc:not(.arc) .ovo[data-bd="example"]');
			ok(sent.slice(-1)[0] === 'example:active' && /Restored Example project/.test(await page.locator('#toasts').innerText()), `[${tag}] Undo restores it: ${sent}`);
			// Restore from the Deleted section, and Unarchive from an archived card (with Undo back to archived)
			await page.click('#ovGrid [data-brestore="zold"]'); await page.waitForFunction(() => !document.querySelector('#ovGrid [data-brestore="zold"]'));
			ok(sent.slice(-1)[0] === 'zold:active' && !(await page.locator('#ovGrid .ovdel').count()) && (await page.locator('#ovGrid .ovsec').allInnerTexts()).join().indexOf('Deleted') < 0, `[${tag}] Restore: back with the active boards, the empty Deleted section is gone`);
			await page.click('#ovGrid .ovc:has(.ovo[data-bd="zsecond"]) .ovf>summary'); await page.click('#ovGrid .ovf[open] [data-bact="unarchive"]');
			await page.waitForFunction(() => /Unarchived Second board/.test(document.getElementById('toasts').innerText) && !document.querySelector('#ovGrid .ovc.arc'));
			await page.click('#toasts button:has-text("Undo")'); await page.waitForSelector('#ovGrid .ovc.arc .ovo[data-bd="zsecond"]');
			ok(sent.slice(-2).join() === 'zsecond:active,zsecond:archived', `[${tag}] Unarchive, then Undo archives it again: ${sent}`);
			ST.zold = 'deleting'; await poll(); await page.waitForSelector('#ovGrid [data-brestore="zold"]');
			await page.evaluate(() => document.getElementById('toasts').replaceChildren()); // the screenshots below show only their own toast

			// inside a board: the board menu's items; Archive asks first, then the banner and no write controls; Unarchive from the banner
			await page.click('#ovGrid .ovo[data-bd="example"]'); await page.waitForURL(/[?&]board=example/); await page.waitForSelector('#board .card', { state: 'attached' });
			ok(await page.locator('#arcBan').isHidden(), `[${tag}] an active board has no archived banner`);
			await page.click('#bsum'); await page.waitForSelector('#bbody [data-bact]');
			ok((await page.locator('#bbody [data-bact]').allInnerTexts()).join() === 'Archive board…,Delete board…' && await page.locator('#bbody .bi.dz[data-bact="delete"]').count() === 1, `[${tag}] the board menu ends with Archive board… and Delete board… (danger)`);
			await noOver('board menu'); await shot('board-menu');
			await page.click('#bbody [data-bact="archive"]'); await page.waitForSelector('#drawer:not([hidden]) [data-bgo="archive"]');
			ok(/Read-only and moved to Archived; unarchive any time/.test(await page.locator('#drawer .scrnote').innerText()) && (await page.locator('#drawer [data-bgo]').innerText()) === 'Archive board', `[${tag}] the archive confirm says what it does`);
			await noOver('archive confirm'); await shot('archive-confirm');
			await page.click('#drawer [data-bgo]'); await page.waitForSelector('#arcBan:not([hidden])');
			const ro = await page.evaluate(() => ({ ban: document.getElementById('arcBan').innerText, cls: document.body.className, newBtn: getComputedStyle(document.getElementById('newBtn')).display, qa: [...document.querySelectorAll('.qa')].filter((d) => getComputedStyle(d).display !== 'none').length, mv: [...document.querySelectorAll('#board details.mv')].filter((d) => getComputedStyle(d).display !== 'none').length }));
			ok(/Archived: read-only/.test(ro.ban) && /Unarchive/.test(ro.ban) && /no-write/.test(ro.cls) && /no-admin/.test(ro.cls) && ro.newBtn === 'none' && !ro.qa && !ro.mv && !/no-chat/.test(ro.cls) && sent.slice(-1)[0] === 'example:archived', `[${tag}] an archived board: the banner, no write controls (Ask AI stays): ${JSON.stringify(ro)}`);
			await page.keyboard.press('n'); await page.waitForTimeout(100); ok(await page.locator('#drawer').isHidden(), `[${tag}] n opens no New ticket form on an archived board`);
			await page.click('#bsum'); ok((await page.locator('#bbody [data-bact]').allInnerTexts()).join() === 'Unarchive board,Delete board…' && /archived, read-only/.test(await page.locator('#bbody [aria-current=true]').innerText()), `[${tag}] the board menu: Unarchive, and the open archived board stays listed`); await page.keyboard.press('Escape');
			await noOver('archived board'); await shot('archived-banner');
			await page.click('#arcBan [data-bact="unarchive"]'); await page.waitForSelector('#arcBan', { state: 'hidden' });
			ok(!(await page.evaluate(() => document.body.classList.contains('no-write'))) && sent.slice(-1)[0] === 'example:active', `[${tag}] Unarchive from the banner gives the controls back`);
			// deleting the open board: the overview (Back does not return to the deleted board), a toast with Undo
			await page.click('#bsum'); await page.click('#bbody [data-bact="delete"]'); await page.waitForSelector('#drawer [data-bgo="delete"]'); await page.click('#drawer [data-bgo]');
			await page.waitForSelector('#ovw:not([hidden])');
			ok(/[?&]boards=all/.test(page.url()) && (await page.locator('#toasts').innerText()).includes('Deleted Example project: restore until ' + until) && await page.locator('#ovGrid [data-brestore="example"]').count() === 1, `[${tag}] deleting the open board leads to the overview, with Restore in reach: ${page.url()}`);
			await page.click('#toasts button:has-text("Undo")'); await page.waitForSelector('#ovGrid .ovc:not(.arc) .ovo[data-bd="example"]');

			// roles (sign-in on, stubbed /api/me): a board admin gets the items; a member gets no ⋯ and an archived board's banner without Unarchive
			S.me = { users_on: true, user: 'dana', display: 'Dana', server_admin: false, can_create_boards: false, boards: { example: { role: 'admin', can: ['ticket.edit', 'chat', 'board.config', 'members', 'ticket.delete', 'board.archive', 'board.delete'] }, zsecond: { role: 'member', can: ['ticket.edit', 'chat'] } } };
			await page.goto(base + '?boards=all'); await page.waitForSelector('#ovGrid .ovc.arc .ovo[data-bd="zsecond"]');
			ok(await page.locator('#ovGrid .ovc:has(.ovo[data-bd="example"]) .ovf').count() === 1 && !(await page.locator('#ovGrid .ovc:has(.ovo[data-bd="zsecond"]) .ovf').count()) && !(await page.locator('#ovGrid .ovdel').count()), `[${tag}] a member gets no ⋯ on that board; deleting boards are not listed to them`);
			await page.click('#ovGrid .ovo[data-bd="zsecond"]'); await page.waitForSelector('#arcBan:not([hidden])');
			ok(!(await page.locator('#arcBan [data-bact]').count()) && await page.evaluate(() => document.body.classList.contains('no-write')), `[${tag}] a member inside an archived board: read-only, no Unarchive`);
			await page.click('#bsum'); ok(!(await page.locator('#bbody [data-bact]').count()), `[${tag}] a member's board menu has no Archive / Delete`); await page.keyboard.press('Escape');
			await noOver('member on an archived board');
			ok(!errs.length, `[${tag}] browser errors:\n  ` + errs.join('\n  '));
			await ctx.close();
		}
	}
	await cleanup();
	console.log(`UI smoke OK: board/graph/docs/map/drawer/filters/settings/agents/toast, overview + sign-in (UI-131), archive + delete boards (CORE-170) x 1400+390px (full flow light, quick pass dark), no errors, no overflow (${((Date.now() - t0) / 1000).toFixed(1)}s)`);
} catch (e) { await die(process.env.DEBUG ? e.stack : e.message + '\n  at ' + ((e.stack || '').match(/ui_smoke\.mjs:\d+/g) || ['?']).join(' <- ')); } // the test line(s), so a CI failure says where
