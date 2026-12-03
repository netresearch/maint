/**
 * Runs axe-core against every built page, in a real browser.
 *
 * scripts/check_accessibility.py covers what is decidable from markup alone.
 * The defects it cannot see — colour contrast above all, because that needs
 * resolved CSS and a compositing model — are what this file is for. It found
 * 213 contrast failures on the live dashboard that the static gate passed,
 * which is the reason this exists. axe is a JavaScript engine, so this one gate
 * is Node even though the rest of the build is Python.
 *
 * The site has over 300 pages built from four templates, and auditing every one
 * would add roughly twenty minutes to each deploy for no new information: the
 * markup of two repository pages differs in its data, not in its colour pairs.
 * So this audits one page per route shape and prints what it skipped — a gate
 * that silently covers a subset reads as if it covered everything.
 *
 *   node scripts/axe-audit.mjs [output-dir]
 *
 * Exits non-zero on any violation at the configured conformance level. Serves
 * dist/ over loopback because Astro emits absolute asset paths, which file://
 * cannot resolve — an unstyled page has no contrast failures and would pass for
 * the wrong reason.
 */

import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { readdirSync, statSync, readFileSync } from 'node:fs';
import { join, extname, relative, sep } from 'node:path';
import { createRequire } from 'node:module';
import puppeteer from 'puppeteer';
import { checkSiteShell } from './check_site_shell.mjs';

const require = createRequire(import.meta.url);
const axePath = require.resolve('axe-core/axe.min.js');

const DIST = process.argv[2] ?? 'build';
// Serve the real project prefix, including absolute assets on the error page.
const BASE_PATH = new URL(process.env.SITE_URL ?? 'https://netresearch.github.io/maint/').pathname.replace(/\/$/, '');

// WCAG 2.1 AA, which is what the pages claim. 'best-practice' is deliberately
// not included: it flags stylistic preferences, and a gate that fails on those
// gets disabled instead of fixed.
const TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.webp': 'image/webp',
  '.woff2': 'font/woff2',
  '.xml': 'application/xml; charset=utf-8',
  '.txt': 'text/plain; charset=utf-8',
};

/**
 * Every servable file below the output directory, as URL path → absolute file.
 *
 * The tree is indexed once and the request handler only looks paths up. Nothing
 * is joined with, or stat'ed from, a request path: a URL cannot name a file the
 * index does not already hold, so `..` has nothing to escape into.
 */
function indexFiles(dir, base = dir, into = new Map()) {
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) {
      indexFiles(full, base, into);
    } else {
      const url = `/${relative(base, full).split(sep).join('/')}`;
      into.set(url, full);
      if (entry === 'index.html') into.set(url.replace(/index\.html$/, ''), full);
    }
  }
  return into;
}

/**
 * The routes a visitor can open: every directory with an index.html, plus every
 * other .html file. Named pages matter — a discovery that looks for index.html
 * alone silently skips whole sections and still reports success.
 */
function htmlRoutes(files) {
  return [...files.keys()]
    .filter((url) => url.endsWith('/') || (url.endsWith('.html') && !url.endsWith('/index.html')))
    .filter((url) => {
      // A meta-refresh stub carries no content and the browser leaves it at
      // once; auditing it measures whatever it redirected to, a second time.
      const html = readFileSync(files.get(url), 'utf-8');
      return !/<meta[^>]+http-equiv=["']refresh["']/i.test(html);
    })
    .sort((a, b) => a.localeCompare(b));
}

/**
 * The route shape a page belongs to. Segments that name one repository, one
 * date or one document collapse to '*': those pages are the same template with
 * different data, and auditing all of them costs deploy time to re-find what
 * the first one already found.
 */
function routeShape(route) {
  return route
    .replace(/(\/(?:repo|snapshot|adr)\/)[^/]+(\/|$)/g, '$1*$2')
    .replace(/\/[^/]+\.html$/, '/*.html');
}

/** One representative route per shape, and how many that left out. */
function sampleRoutes(routes) {
  const groups = new Map();
  for (const route of routes) {
    const shape = routeShape(route);
    if (!groups.has(shape)) groups.set(shape, []);
    groups.get(shape).push(route);
  }
  return [...groups.entries()].map(([shape, members]) => ({
    shape,
    route: members[0],
    skipped: members.length - 1,
  }));
}

function serve(files) {
  const server = createServer(async (req, res) => {
    const pathname = new URL(req.url, 'http://localhost').pathname;
    const file = pathname.startsWith(`${BASE_PATH}/`) ? files.get(pathname.slice(BASE_PATH.length)) : undefined;
    if (!file) {
      res.writeHead(404).end('not found');
      return;
    }
    res.writeHead(200, { 'content-type': MIME[extname(file)] ?? 'application/octet-stream' });
    res.end(await readFile(file));
  });
  return new Promise((resolve_) => {
    server.listen(0, '127.0.0.1', () => resolve_({ server, port: server.address().port }));
  });
}

/**
 * Both colour schemes. The dark palette is a separate set of colour pairs, so a
 * light-only audit says nothing about it — and the pages ship dark mode.
 */
const SCHEMES = ['light', 'dark'];

async function localAnchorIssues(page) {
  if (!(await page.$('#method'))) return [];
  const summary = await page.$('.nr-pagebar details > summary');
  if (summary) await summary.click();
  await page.click('[data-nr-page-menu] a[href$="#method"]');
  const visible = await page.evaluate(() => {
    const heading = document.querySelector('#method h2');
    const rect = heading.getBoundingClientRect();
    const hit = document.elementFromPoint(rect.left + Math.min(50, rect.width / 2), rect.top + rect.height / 2);
    return rect.top >= document.querySelector('[data-nr-shell]').getBoundingClientRect().bottom && heading.contains(hit);
  });
  return visible ? [] : ['Local Methodology link places its heading behind the sticky header'];
}

async function chartPaletteIssues(page) {
  return page.evaluate(() => {
    const color = getComputedStyle(document.documentElement).getPropertyValue('--fg').trim();
    const charts = [...document.querySelectorAll('canvas')].map((canvas) => window.Chart?.getChart(canvas)).filter(Boolean);
    return charts.flatMap((chart) => {
      const failures = [];
      if (chart.options.plugins.legend.labels.color !== color) failures.push('Chart legend did not follow the shared theme event');
      for (const axis of Object.values(chart.options.scales)) {
        if (axis.ticks.color !== color) failures.push('Chart axis did not follow the shared theme event');
      }
      for (const dataset of chart.data.datasets) {
        if (dataset.themeColor === 'foreground' && dataset.backgroundColor !== color) failures.push('Chart foreground did not follow the shared theme event');
      }
      return failures;
    });
  });
}

/** Prints one violation. Extracted so main() stays readable. */
function report({ route, scheme, violation }) {
  console.error(`\n✗ ${route} [${scheme}] — ${violation.id} (${violation.impact})`);
  console.error(`  ${violation.help}`);
  console.error(`  ${violation.helpUrl}`);
  for (const node of violation.nodes.slice(0, 4)) {
    console.error(`    ${node.target.join(' ')}`);
    for (const line of (node.failureSummary ?? '').split('\n').filter(Boolean).slice(1)) {
      console.error(`      ${line}`);
    }
  }
  if (violation.nodes.length > 4) {
    console.error(`    … and ${violation.nodes.length - 4} more element(s)`);
  }
}

/** Incomplete nodes are undecided and need an identifiable manual check. */
function reportIncomplete(route, scheme, result) {
  for (const node of result.nodes) {
    console.log(JSON.stringify({
      status: 'manual-review-required', route, scheme, rule: result.id,
      target: node.target, failureSummary: node.failureSummary ?? null,
      messages: [...(node.any ?? []), ...(node.all ?? []), ...(node.none ?? [])]
        .map((check) => check.message).filter(Boolean),
    }));
  }
}

/** A viewport change and its measurements are one sequential browser step. */
async function responsiveIssues(page, width) {
  const issues = [];
  await page.setViewport({ width, height: 844 });
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const state = await page.evaluate(() => ({
    scroll: document.documentElement.scrollWidth,
    body: getComputedStyle(document.body).fontFamily,
    heading: getComputedStyle(document.querySelector('h1')).fontFamily,
    // The shared landing-page title family sets its own font.
    sharedTitle: Boolean(document.querySelector('h1')?.closest('.nr-hero')),
  }));
  if (state.scroll > width + 1) issues.push(`${width}px: document grows to ${state.scroll}px`);
  if (!state.body.includes('Open Sans') || !state.heading.includes(state.sharedTitle ? 'Manrope' : 'Raleway')) issues.push('Brand fonts not applied');
  return issues;
}

/** Audits one page and returns the failures found on it. */
async function auditPage(browser, port, route, scheme) {
  const page = await browser.newPage();

  // A page whose stylesheet 404s has no contrast failures at all, so a silent
  // asset error turns this gate into a rubber stamp. Any request that does not
  // succeed is therefore a failure in its own right.
  const broken = [];
  page.on('response', (response) => {
    if (response.status() >= 400) broken.push(`${response.status()} ${response.url()}`);
  });

  await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value: scheme }]);
  await page.setViewport({ width: 1280, height: 900 });
  await page.goto(`http://127.0.0.1:${port}${BASE_PATH}${route}`, { waitUntil: 'networkidle0' });
  await page.addScriptTag({ path: axePath });

  const results = await page.evaluate(
    async (tags) => await window.axe.run(document, { runOnly: { type: 'tag', values: tags } }),
    TAGS,
  );
  const found = results.violations.map((violation) => ({ route, scheme, violation }));
  const enhanced = await page.evaluate(async () => window.axe.run(document, {
    runOnly: { type: 'rule', values: ['color-contrast-enhanced'] },
  }));
  found.push(...enhanced.violations.map((violation) => ({ route, scheme, violation })));
  // The same tab is resized, so these two steps must not run concurrently.
  const issues = [
    ...(await responsiveIssues(page, 390)),
    ...(await responsiveIssues(page, 320)),
    ...(await checkSiteShell(page, scheme, chartPaletteIssues)),
    ...(await localAnchorIssues(page)),
  ];
  if (issues.length) found.push({ route, scheme, violation: {
    id: 'responsive-brand-regression', impact: 'serious',
    help: 'Localise table scrolling and keep the document inside the viewport',
    helpUrl: 'https://www.w3.org/WAI/WCAG22/Understanding/reflow.html',
    nodes: issues.map((target) => ({ target: [target], failureSummary: '' })),
  } });
  for (const result of [...results.incomplete, ...enhanced.incomplete]) {
    reportIncomplete(route, scheme, result);
  }
  await page.close();
  if (broken.length) {
    found.unshift({
      route,
      scheme,
      violation: {
        id: 'asset-not-served',
        impact: 'critical',
        help: 'Every asset the page requests must be served — an unstyled page passes for the wrong reason',
        helpUrl: 'https://github.com/netresearch/maint/blob/main/scripts/axe-audit.mjs',
        nodes: broken.map((entry) => ({ target: [entry], failureSummary: '' })),
      },
    });
  }
  return found;
}

async function main() {
  const files = indexFiles(DIST);
  const routes = htmlRoutes(files);
  if (routes.length === 0) throw new Error(`no pages found in ${DIST} — run scripts/render_site.py first`);
  const { server, port } = await serve(files);

  // A gate that silently covers a subset reads as if it covered everything.
  const sampled = sampleRoutes(routes);
  for (const { shape, route, skipped } of sampled) {
    if (skipped) {
      console.log(`  ${shape} → auditing ${route} (${skipped} further page(s) of this shape not audited)`);
    }
  }

  const browser = await puppeteer.launch({
    args: ['--no-sandbox', '--disable-dev-shm-usage'],
  });

  const failures = [];
  let checked = 0;

  for (const { route } of sampled) {
    for (const scheme of SCHEMES) {
      failures.push(...(await auditPage(browser, port, route, scheme)));
      checked += 1;
    }
  }

  await browser.close();
  server.close();

  for (const failure of failures) report(failure);

  if (failures.length) {
    console.error(
      `\naxe: ${failures.length} violation(s) across ${checked} page renders (${sampled.length} route shapes × ${SCHEMES.length} colour schemes, sampled from ${routes.length} pages)`,
    );
    process.exit(1);
  }

  console.log(
    `axe: no automated WCAG 2.2 AA / enhanced-contrast violations or responsive brand regressions in ${checked} page renders (${sampled.length} route shapes × ${SCHEMES.length} colour schemes, sampled from ${routes.length} pages); incomplete checks require manual review`,
  );
}

await main();
