// Whole-app look audit (not a test, not in CI): walks every screen of a RUNNING server and lists
// controls side by side that differ in height or look (flat vs raised), and placeholders cut off.
// Use with .claude/skills/unblockd-design/APP-AUDIT.md, which lists what a person still checks by eye.
// AUDIT_URL=http://localhost:8822/?board=<id> NODE_PATH=$(npm root -g) node tests/ui_audit.mjs
// (PW_CHANNEL=msedge|chrome = installed browser). Prints findings per screen and width; always exits 0.
import { createRequire } from 'node:module';

const PW = createRequire(import.meta.url)('playwright'); // require, not import: ESM ignores NODE_PATH
const URL_ = process.env.AUDIT_URL || 'http://localhost:8822/';

// runs in the page: pairs of controls next to each other (gap <= 20 px, overlapping rows)
const detect = () => {
	const out = [], seen = new Set();
	const vis = (e) => { const r = e.getBoundingClientRect(), s = getComputedStyle(e); if (!(r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && (e.offsetParent !== null || s.position === 'fixed'))) return false; const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2); return !!top && (e.contains(top) || top.contains(e) || e.closest('label')?.contains(top)); }; // on top: not under the drawer or a panel
	const sel = 'input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=range]):not(.ddsel), select:not(.ddsel), .ddb, .segc, button.btn, summary.btn';
	const cs = [...document.querySelectorAll(sel)].filter(vis).filter((e) => !e.closest('.ddl, .cw') && !(e.parentElement?.closest('.segc')));
	const name = (e) => (e.id ? '#' + e.id : e.tagName.toLowerCase() + '.' + [...e.classList].join('.')) + ' "' + (e.getAttribute('aria-label') || e.placeholder || e.textContent || '').trim().slice(0, 20) + '"';
	const flat = (e) => getComputedStyle(e).boxShadow === 'none';
	const field = (e) => e.matches('input, select, .ddb') && e !== document.activeElement; // a segmented control is a grey track by design; focus raises a box
	for (const a of cs) for (const b of cs) {
		if (a === b) continue;
		const A = a.getBoundingClientRect(), B = b.getBoundingClientRect();
		if (B.left < A.right - 1 || B.left - A.right > 20) continue; // b sits right after a
		if (Math.min(A.bottom, B.bottom) - Math.max(A.top, B.top) < Math.min(A.height, B.height) * 0.5) continue; // same line
		const k = name(a) + ' | ' + name(b); if (seen.has(k)) continue; seen.add(k);
		if (Math.abs(A.height - B.height) > 1.5) out.push(`height ${A.height.toFixed(0)} vs ${B.height.toFixed(0)}: ${k}`);
		if (field(a) && field(b) && flat(a) !== flat(b)) out.push(`look ${flat(a) ? 'flat' : 'raised'} vs ${flat(b) ? 'flat' : 'raised'}: ${k}`);
	}
	for (const i of document.querySelectorAll('input[placeholder]')) if (vis(i) && !i.value) { i.value = i.placeholder; const cut = i.scrollWidth > i.clientWidth + 1; i.value = ''; if (cut) out.push(`hint cut off: ${name(i)}`); }
	return out;
};

const browser = await PW.chromium.launch(process.env.PW_CHANNEL ? { channel: process.env.PW_CHANNEL } : {});
const found = new Map(); // finding -> screens it shows on
for (const w of [1400, 390]) for (const theme of ['light', 'dark']) {
	const page = await browser.newPage({ viewport: { width: w, height: 900 }, colorScheme: theme });
	page.setDefaultTimeout(4000);
	const errs = []; page.on('pageerror', (e) => errs.push(e.message));
	await page.goto(URL_); await page.waitForTimeout(2000);
	const esc = async () => { for (let i = 0; i < 3; i++) { await page.keyboard.press('Escape'); await page.waitForTimeout(120); } };
	const card = () => page.locator('.card:visible').first();
	const screens = [
		['board', async () => {}],
		['list layout', async () => page.keyboard.press('l'), async () => page.keyboard.press('l')],
		['filters', async () => page.click('#fpanel > summary')],
		['bulk bar', async () => { const c = page.locator('.card:visible'); await c.nth(0).click({ modifiers: ['Control'] }); await c.nth(1).click({ modifiers: ['Control'] }); }],
		['quick add', async () => page.locator('.qa input:visible').first().click()],
		['drawer', async () => card().click()],
		['edit form', async () => { await card().click(); await page.waitForTimeout(400); await page.click('#drawer [data-edit]'); }],
		['new ticket', async () => page.keyboard.press('n')],
		['needs you', async () => page.keyboard.press('i')],
		['chat', async () => page.keyboard.press('c')],
		['command palette', async () => page.keyboard.press('Control+k')],
		['graph', async () => page.keyboard.press('g'), async () => page.keyboard.press('g')],
		['docs', async () => page.keyboard.press('d'), async () => page.keyboard.press('d')],
		['map', async () => page.keyboard.press('m'), async () => page.keyboard.press('m')],
		['map: add component', async () => { await page.keyboard.press('m'); await page.waitForTimeout(500); await page.keyboard.press('a'); }, async () => page.keyboard.press('m')],
		['roadmap', async () => page.keyboard.press('r'), async () => page.keyboard.press('r')],
	];
	for (const [label, open, close] of screens) {
		const where = `${w}px ${theme} ${label}`;
		try { await open(); await page.waitForTimeout(500); for (const f of await page.evaluate(detect)) found.set(f, [...(found.get(f) || []), where]); }
		catch (e) { found.set(`could not open ${label}: ${e.message.split('\n')[0]}`, [where]); }
		await esc(); if (close) { await close(); await page.waitForTimeout(300); }
	}
	for (const e of errs) found.set('page error: ' + e, [`${w}px ${theme}`]);
	await page.close();
}
await browser.close();
if (!found.size) console.log('UI audit: nothing found.');
for (const [f, where] of found) console.log(`- ${f}\n    on ${where.length} screen(s), first: ${where[0]}`);
