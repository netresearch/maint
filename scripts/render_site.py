#!/usr/bin/env python3
"""Render the impact dashboard as static HTML.

The dashboard used to ship an empty shell and build every number in the browser.
Search engines, text browsers and answer engines therefore saw "Loading…" where
the figures should be, and nothing on the page was citable.

This renderer turns the collector's JSON into finished HTML:

  index.html                    English dashboard
  de/index.html                 German dashboard
  repo/<name>/index.html        per-repository detail, one stable URL each
  de/repo/<name>/index.html
  snapshot/<date>/index.html    immutable archive of one collection run
  de/snapshot/<date>/index.html
  data/repositories.csv         the repository table, for reuse
  data/data-dictionary.json     what every field means
  sitemap.xml, robots.txt, CITATION.cff

JavaScript is left with sorting, filtering and the charts. It never introduces a
figure the HTML does not already contain.

Input:  OUTPUT_DIR/data/latest.json, history.json, snapshots/*.json
Output: OUTPUT_DIR/
"""

from __future__ import annotations

import csv
import html
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import yaml
from jinja2 import Environment, FileSystemLoader
from snapshot_archive import archive_key, write_snapshot

ROOT = Path(__file__).resolve().parent.parent
SHELL_SOURCE = ROOT / "shared" / "site-shell"
sys.path.insert(0, str(SHELL_SOURCE))
from site_shell import render_header, render_page_navigation

DASHBOARD = ROOT / "dashboard"
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "build"))
SITE_URL = os.environ.get("SITE_URL", "https://lufox-digital.github.io/maint/")
COMPANY_URL = "https://www.lufox.de/"
COMPANY_NAME = "Lufox Digital GmbH"

LANGS = ("en", "de")

UTC_SUFFIX = "+00:00"
SCHEMA_TYPE = "@type"
SCHEMA_GRAPH = "@graph"
INDEX_HTML = "index.html"
TWO_UP = "../../"

# Short pill labels, shared by both languages: these are technology names.
SHORT_LABELS = {
    "typo3-extension": "TYPO3",
    "skill": "Skill",
    "go-project": "Go",
    "commerce": "Commerce",
    "ansible": "Ansible",
    "tool": "Tool",
}

LIFETIME_KPIS = [
    "stars", "forks", "contributors", "external_contributors", "dependents_repos",
    "issues", "prs_merged", "releases", "commits", "packagist_downloads", "ghcr_downloads",
]
RECENT_KPIS = [
    "commits_30d", "issues_opened_30d", "prs_opened_30d", "prs_merged_30d",
    "releases_30d", "packagist_downloads_30d", "ghcr_downloads_30d",
]
CATEGORY_STATS = [
    "stars", "forks", "contributors", "external_contributors",
    "releases", "packagist_downloads", "ghcr_downloads", "dependents_repos",
]

# Weights behind the estimated downstream reach. Kept here and rendered on the
# page so the number is never presented without the arithmetic that made it.
REACH_WEIGHTS = [
    {"key": "external_contributors", "weight": 3},
    {"key": "issues", "weight": 1},
    {"key": "prs_merged", "weight": 1},
    {"key": "forks", "weight": 2},
    {"key": "dependents_repos", "weight": 2},
]

# How many archived snapshots to link from the dashboard. Older ones stay
# reachable at their URLs; only the list is trimmed.
SNAPSHOT_LINKS = 30

CONTACT_BASE = {"de": "https://www.lufox.de/kontakt/", "en": "https://www.lufox.de/en/contact/"}


def contact_url(position: str, lang: str) -> str:
    return CONTACT_BASE[lang] + "?" + urlencode({
        "utm_source": "github-pages",
        "utm_medium": "referral",
        "utm_campaign": "impact-dashboard",
        "utm_content": position,
    })


def number(value, locale: str) -> str:
    """Locale-aware thousands grouping, rendered server-side."""
    if value is None:
        return "—"
    try:
        grouped = f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value)
    return grouped.replace(",", ".") if locale.startswith("de") else grouped


def dash(value, locale: str) -> str:
    """A missing measurement renders as an em dash, never as zero."""
    return "—" if value is None else number(value, locale)


def format_date(iso: str | None, locale: str) -> str:
    if not iso:
        return "—"
    stamp = datetime.fromisoformat(iso.replace("Z", UTC_SUFFIX))
    if locale.startswith("de"):
        return stamp.strftime("%d.%m.%Y")
    return stamp.strftime("%d %B %Y")


def format_datetime(iso: str, locale: str) -> str:
    stamp = datetime.fromisoformat(iso.replace("Z", UTC_SUFFIX))
    if locale.startswith("de"):
        return stamp.strftime("%d.%m.%Y, %H:%M UTC")
    return stamp.strftime("%d %B %Y, %H:%M UTC")


def load_translations() -> dict[str, dict]:
    out = {}
    for lang in LANGS:
        with (DASHBOARD / "i18n" / f"{lang}.yaml").open(encoding="utf-8") as handle:
            out[lang] = yaml.safe_load(handle)
    return out


def reach_for(repo: dict) -> int:
    """Recompute from the snapshot so older data renders the same way."""
    existing = repo.get("estimated_downstream_reach")
    if isinstance(existing, int):
        return existing
    if isinstance(repo.get("blast_radius"), int):
        return repo["blast_radius"]
    life = repo.get("lifetime", {})
    return (
        life.get("external_contributors", 0) * 3
        + life.get("issues_open", 0)
        + life.get("issues_closed", 0)
        + life.get("prs_merged", 0)
        + life.get("forks", 0) * 2
        + life.get("dependents_repos", 0) * 2
    )


def pill_class(category: str) -> str:
    return {
        "typo3-extension": "typo3",
        "skill": "skill",
        "go-project": "go",
        "commerce": "commerce",
        "ansible": "ansible",
        "tool": "tool",
    }.get(category, "tool")


def active_repos(snapshot: dict) -> list[dict]:
    return [r for r in snapshot.get("repos", []) if not r.get("archived")]


def build_repo_rows(snapshot: dict, lang: str) -> list[dict]:
    rows = []
    for repo in active_repos(snapshot):
        life = repo.get("lifetime", {})
        traffic = repo.get("traffic_14d") or {}
        rows.append({
            "name": repo["name"],
            "category": repo.get("category", "tool"),
            "pill": pill_class(repo.get("category", "tool")),
            "pill_label": SHORT_LABELS.get(repo.get("category"), repo.get("category", "?")),
            # Both languages link relative to their own root, so the path is
            # the same either way.
            "detail_href": f"repo/{repo['name']}/",
            "stars": life.get("stars", 0),
            "forks": life.get("forks", 0),
            "contributors": life.get("contributors", 0),
            "external_contributors": life.get("external_contributors", 0),
            "issues_total": life.get("issues_open", 0) + life.get("issues_closed", 0),
            "prs_merged": life.get("prs_merged", 0),
            "releases": life.get("releases", 0),
            "commits_30d": (repo.get("recent_30d") or {}).get("commits", 0),
            "packagist_downloads": life.get("packagist_downloads", 0),
            "ghcr_downloads": life.get("ghcr_downloads", 0),
            "dependents_repos": life.get("dependents_repos", 0),
            "clones_14d": traffic.get("clones_total") if repo.get("traffic_14d") else None,
            "views_14d": traffic.get("views_total") if repo.get("traffic_14d") else None,
            "reach": reach_for(repo),
        })
    rows.sort(key=lambda r: r["stars"], reverse=True)
    return rows


def build_category_groups(snapshot: dict) -> list[dict]:
    meta = snapshot.get("categories", {})
    groups = []
    for key, info in meta.items():
        repos = [r for r in active_repos(snapshot) if r.get("category") == key]
        if not repos:
            continue
        groups.append({
            "key": key,
            "label": info.get("label", key) if isinstance(info, dict) else key,
            "pill": pill_class(key),
            "count": len(repos),
            "stats": [
                {"key": stat, "value": sum((r.get("lifetime") or {}).get(stat, 0) for r in repos)}
                for stat in CATEGORY_STATS
            ],
        })
    groups.sort(key=lambda g: g["count"], reverse=True)
    return groups


def build_history_rows(history: dict) -> list[dict]:
    rows = []
    for entry in (history.get("daily") or [])[-90:]:
        totals = entry.get("totals") or {}
        rows.append({
            "date": entry.get("date"),
            "stars": totals.get("stars", 0),
            "forks": totals.get("forks", 0),
            "contributors": totals.get("contributors", 0),
            "commits_30d": totals.get("commits_30d", 0),
            "prs_merged_30d": totals.get("prs_merged_30d", 0),
            "releases_30d": totals.get("releases_30d", 0),
        })
    return rows


def citation_text(t: dict, url: str, generated_at: str) -> str:
    """Cite the data date, not the build date.

    An "accessed today" stamp baked into static HTML would state the build date
    while looking like the reader's. The snapshot date is the fact that matters
    and it does not change, which is what makes a snapshot URL citable.
    """
    stamp = datetime.fromisoformat(generated_at.replace("Z", UTC_SUFFIX))
    return (
        f"{t['cite']['publisher']} ({stamp.year}). {t['hero']['title']} "
        f"[dataset]. {t['snapshot']['as_of']} {stamp.strftime('%Y-%m-%d')}. {url}"
    )


def json_ld_for(t: dict, snapshot: dict, canonical: str) -> str:
    date = archive_key(snapshot)
    archive = f"{SITE_URL}{'de/' if t['lang'] == 'de' else ''}snapshot/{date}/"
    organisation = {
        SCHEMA_TYPE: "Organization",
        "@id": f"{SITE_URL}#organization",
        "name": COMPANY_NAME,
        "url": COMPANY_URL,
    }
    dataset = {
        SCHEMA_TYPE: "Dataset",
        "@id": f"{archive}#dataset",
        "name": t["hero"]["title"],
        "description": t["meta"]["description"],
        "url": archive,
        "inLanguage": t["html_lang"],
        "dateModified": snapshot["generated_at"],
        "creator": {"@id": f"{SITE_URL}#organization"},
        "publisher": {"@id": f"{SITE_URL}#organization"},
        "license": "https://creativecommons.org/licenses/by/4.0/",
        "measurementTechnique": " ".join(t["provenance"]["sources"]),
        "isAccessibleForFree": True,
        "distribution": [
            {
                SCHEMA_TYPE: "DataDownload",
                "name": t["downloads"]["latest_json"],
                "encodingFormat": "application/json",
                "contentUrl": f"{SITE_URL}data/snapshots/{date}.json",
            },
        ],
    }
    breadcrumb = {
        SCHEMA_TYPE: "BreadcrumbList",
        "itemListElement": [
            {SCHEMA_TYPE: "ListItem", "position": 1, "name": t["hero"]["title"], "item": canonical},
        ],
    }
    graph = [organisation, dataset, breadcrumb]
    payload = json.dumps({"@context": "https://schema.org", SCHEMA_GRAPH: graph}, ensure_ascii=False)
    # A literal "<" would let a value close the script element early.
    return payload.replace("<", "\\u003c")


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class SnapshotActions(HTMLParser):
    """Locate legacy actions without serialising the rest of an archive again."""

    def __init__(self, markup: str):
        super().__init__(convert_charrefs=False)
        self.markup = markup
        self.line_offsets = [0] + [index + 1 for index, char in enumerate(markup) if char == "\n"]
        self.canonical = None
        self.open_elements = {}
        self.elements = []

    def source_offset(self) -> int:
        line, column = self.getpos()
        return self.line_offsets[line - 1] + column

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "link" and attrs.get("rel") == "canonical":
            self.canonical = attrs.get("href")
        targets = {
            "script": attrs.get("type") == "application/ld+json",
            "button": attrs.get("id") == "copy-citation",
            "a": re.search(r"data/snapshots/\d{4}-\d{2}-\d{2}\.json$", attrs.get("href") or ""),
        }
        if targets.get(tag):
            start = self.source_offset()
            self.open_elements[tag] = (start, start + len(self.get_starttag_text()), attrs)

    def handle_endtag(self, tag):
        opened = self.open_elements.pop(tag, None)
        if opened:
            start, body_start, attrs = opened
            body_end = self.source_offset()
            end = self.markup.index(">", body_end) + 1
            self.elements.append((tag, start, body_start, body_end, end, attrs))


def migrate_dataset_metadata(body: str, t: dict) -> str:
    payload = json.loads(body)
    nodes = payload.get(SCHEMA_GRAPH, [payload]) if isinstance(payload, dict) else payload
    changed = False
    for node in nodes:
        if node.get(SCHEMA_TYPE) != "Dataset":
            continue
        downloads = node.get("distribution", [])
        if isinstance(downloads, dict):
            downloads = [downloads]
        if not any(item.get("contentUrl", "").endswith(("/data/latest.json", "/data/repositories.csv", "/data/history.json")) for item in downloads):
            continue
        url = node["url"].split("#", 1)[0]
        node["@id"] = f"{url}#dataset"
        node["distribution"] = [{
            SCHEMA_TYPE: "DataDownload", "name": t["hero"]["title"],
            "encodingFormat": "text/html", "contentUrl": url,
        }]
        changed = True
    if not changed:
        return body
    return json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")


def migrate_legacy_snapshot_html(markup: str, t: dict) -> str:
    """Repair metadata/actions while preserving the archived figures verbatim.

    Old daily JSON could be overwritten by the former collector. Its archived
    HTML is the surviving immutable record, so do not claim a mutable JSON/CSV
    download represents those historical figures.
    """
    parser = SnapshotActions(markup)
    parser.feed(markup)
    replacements = [
        (body_start, body_end, migrate_dataset_metadata(markup[body_start:body_end], t))
        for tag, _, body_start, body_end, _, _ in parser.elements
        if tag == "script"
    ]
    legacy_metadata = any(markup[start:end] != replacement for start, end, replacement in replacements)
    for tag, start, body_start, body_end, end, attrs in parser.elements:
        if tag == "button":
            replacements.append((body_start, body_end, html.escape(t["cite"]["copy"])))
        elif tag == "a" and parser.canonical and legacy_metadata:
            attrs.update(href=parser.canonical, download=None)
            attributes = "".join(
                f' {key}="{html.escape(value, quote=True)}"' if value is not None else f" {key}"
                for key, value in attrs.items()
            )
            label = "HTML-Archiv" if t["lang"] == "de" else "HTML archive"
            replacements.append((start, end, f"<a{attributes}>{label}</a>"))
    # Replace from the end so earlier source offsets remain valid.
    for start, end, replacement in sorted(replacements, reverse=True):
        markup = markup[:start] + replacement + markup[end:]
    return markup


def html_archive_date(node: dict, canonical: str) -> datetime | None:
    """An HTML distribution can be the only surviving record of an old run."""
    if node.get(SCHEMA_TYPE) != "Dataset":
        return None
    downloads = node.get("distribution", [])
    if isinstance(downloads, dict):
        downloads = [downloads]
    if any(item.get("encodingFormat") == "text/html" and item.get("contentUrl") == canonical for item in downloads):
        return datetime.fromisoformat(node["dateModified"].replace("Z", UTC_SUFFIX))
    return None


def preserved_snapshot_date(markup: str, t: dict) -> datetime | None:
    markup = migrate_legacy_snapshot_html(markup, t)
    parser = SnapshotActions(markup)
    parser.feed(markup)
    for tag, _, body_start, body_end, _, _ in parser.elements:
        if tag != "script":
            continue
        payload = json.loads(markup[body_start:body_end])
        nodes = payload.get(SCHEMA_GRAPH, [payload]) if isinstance(payload, dict) else payload
        for node in nodes:
            collected = html_archive_date(node, parser.canonical)
            if collected:
                return collected
    return None


def snapshot_discovery(prefix: str, snapshot_dates: list[str], run_dates: dict, t: dict) -> list[str]:
    dates = dict(run_dates)
    for alias in snapshot_dates:
        if alias in dates:
            continue
        page = OUTPUT_DIR / prefix / "snapshot" / alias / INDEX_HTML
        if not page.exists():
            continue
        collected = preserved_snapshot_date(page.read_text(encoding="utf-8"), t)
        if collected:
            dates[alias] = collected
    return sorted(dates, key=lambda key: (dates[key], key), reverse=True)


def write_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "name", "category", "stars", "forks", "contributors", "external_contributors",
        "issues_total", "prs_merged", "releases", "commits_30d", "packagist_downloads",
        "ghcr_downloads", "dependents_repos", "clones_14d", "views_14d", "reach",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


DICTIONARY = {
    "license": "https://creativecommons.org/licenses/by/4.0/",
    "attribution": COMPANY_NAME,
    "fields": {
        "stars": {"kind": "point-in-time", "meaning": "GitHub stargazers at collection time."},
        "forks": {"kind": "point-in-time", "meaning": "GitHub forks at collection time."},
        "contributors": {"kind": "cumulative", "meaning": "Distinct accounts with a merged commit."},
        "external_contributors": {"kind": "cumulative", "meaning": "Contributors who are not members of the organisation."},
        "issues_open": {"kind": "point-in-time", "meaning": "Open issues, pull requests excluded."},
        "issues_closed": {"kind": "cumulative", "meaning": "Closed issues, pull requests excluded."},
        "prs_merged": {"kind": "cumulative", "meaning": "Merged pull requests."},
        "releases": {"kind": "cumulative", "meaning": "Published releases."},
        "release_downloads": {"kind": "cumulative", "meaning": "Downloads of release assets."},
        "commits": {"kind": "cumulative", "meaning": "Commits on the default branch."},
        "packagist_downloads": {"kind": "cumulative", "meaning": "Total installs reported by Packagist."},
        "ghcr_downloads": {"kind": "cumulative", "meaning": "Container pulls reported by GHCR; best effort."},
        "dependents_repos": {"kind": "point-in-time", "meaning": "Public repositories GitHub's dependency graph reports as depending on this project. A lower bound."},
        "traffic_14d": {"kind": "rolling-14-day", "meaning": "Views and clones. Absent when no token with repository scope was available; absence is not zero."},
        "recent_30d": {"kind": "rolling-30-day", "meaning": "Rolling window ending at generation time. Not a calendar month."},
        "estimated_downstream_reach": {
            "kind": "derived-estimate",
            "meaning": "external_contributors*3 + issues_open + issues_closed + prs_merged + forks*2 + dependents_repos*2.",
            "caveat": "Weights are a judgement call, not a measurement. Use for ordering, not for decisions.",
        },
        "blast_radius": {
            "kind": "deprecated-alias",
            "meaning": "Former name of estimated_downstream_reach. Kept for one release cycle; use the new field.",
        },
    },
}


def migrate_snapshot_shell(markup: str, header: str, base: str, bootstrap: str, lang: str) -> str:
    """Replace only historical site chrome; archived content remains verbatim."""
    marker = r"<!-- site-shell:start -->[\s\S]*?<!-- site-shell:end -->"
    if re.search(marker, markup):
        markup = re.sub(marker, lambda _: header, markup, count=1)
    else:
        markup, count = re.subn(r'<header class="site-header">[\s\S]*?</header>', lambda _: header, markup, count=1)
        if count != 1:
            raise ValueError("Archived snapshot has no recognised site header")
    bootstrap_marker = r"<!-- site-shell:bootstrap -->[\s\S]*?<!-- site-shell:bootstrap-end -->"
    if re.search(bootstrap_marker, markup):
        markup = re.sub(bootstrap_marker, lambda _: bootstrap, markup, count=1)
    else:
        # This is the initializer emitted by the previous base template only.
        markup = re.sub(r"<script>\s*try \{ var theme = localStorage.getItem\('nr-theme'\);[\s\S]*?</script>", "", markup, count=1)
        markup, heads = re.subn(r"<head(?:\s[^>]*)?>", lambda match: match[0] + "\n" + bootstrap, markup, count=1, flags=re.I)
        if heads != 1:
            raise ValueError("Archived snapshot has no document head for the shared bootstrap")
    stylesheet = f'{base}assets/site-shell/site-shell.css'
    if f'href="{stylesheet}"' not in markup:
        markup = markup.replace("</head>", f'<link rel="stylesheet" href="{stylesheet}">\n</head>', 1)
    script = f'{base}assets/site-shell/site-shell.js'
    if f'src="{script}"' not in markup:
        markup = markup.replace("</body>", f'<script src="{script}" defer></script>\n</body>', 1)
    markup = re.sub(r'<footer\b[^>]*>[\s\S]*?</footer>', lambda match: migrate_footer(match[0], lang), markup)
    return markup


# Footer destinations of archived pages. Archives written before the Lufox
# rename link the company, contact and legal pages on www.netresearch.de;
# early English archives also use the German paths.
LEGACY_COMPANY_HOSTS = ("https://www.netresearch.de/", COMPANY_URL)
FOOTER_TARGETS = {
    "contact": {"de": "kontakt/", "en": "en/contact/"},
    "imprint": {"de": "impressum/", "en": "en/imprint/"},
    "privacy": {"de": "datenschutz/", "en": "en/data-protection/"},
}
LEGACY_FOOTER_PATHS = (
    ("kontakt/", "contact"), ("en/contact/", "contact"),
    ("impressum/", "imprint"), ("en/imprint/", "imprint"),
    ("datenschutz/", "privacy"), ("en/privacy-policy/", "privacy"), ("en/data-protection/", "privacy"),
)


def footer_destination(path: str, lang: str) -> str | None:
    """The current company URL for a legacy footer path, or None to leave the link alone."""
    if not path:
        return COMPANY_URL
    for legacy, purpose in LEGACY_FOOTER_PATHS:
        if path.startswith(legacy):
            return COMPANY_URL + FOOTER_TARGETS[purpose][lang] + path[len(legacy):]
    return None


def migrate_footer(footer: str, lang: str) -> str:
    """Point archived footer links at the current company site in the page's language.

    Footer chrome only: the archived figures, citation and metadata stay as they were.
    """
    hosts = "|".join(re.escape(host) for host in LEGACY_COMPANY_HOSTS)

    def relink(link):
        tag, url, path = link[0], link[1], link[2]
        destination = footer_destination(path, lang)
        if destination is None:
            return tag
        tag = tag.replace(f'href="{url}"', f'href="{destination}"')
        return tag.replace('lang="de"', 'lang="en"') if lang == "en" else tag

    footer = re.sub(r'<a\b[^>]*href="((?:' + hosts + r')([^"\n]*))"[^>]*>', relink, footer)
    return footer.replace("Netresearch DTT GmbH", COMPANY_NAME)


def main() -> None:
    data_dir = OUTPUT_DIR / "data"
    snapshot = json.loads((data_dir / "latest.json").read_text(encoding="utf-8"))
    # The citation must resolve even when the renderer is run independently.
    current_archive = write_snapshot(data_dir, snapshot)
    run_dates = {}
    # Freeze the input names before write_snapshot creates keyed copies.
    for archived_file in sorted((data_dir / "snapshots").glob("*.json")):
        archived_snapshot = json.loads(archived_file.read_text(encoding="utf-8"))
        key = write_snapshot(data_dir, archived_snapshot)
        run_dates[key] = datetime.fromisoformat(archived_snapshot["generated_at"].replace("Z", UTC_SUFFIX))
    history_path = data_dir / "history.json"
    history = json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else {"daily": []}

    translations = load_translations()
    env = Environment(# nosemgrep: python.flask.security.xss.audit.direct-use-of-jinja2.direct-use-of-jinja2
        loader=FileSystemLoader(DASHBOARD / "templates"),
        # Autoescape everything. An extension allow-list would miss ".html.j2",
        # and every deliberate raw-HTML injection is marked |safe at its use site.
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["number"] = number
    env.filters["dash"] = dash
    bootstrap = (SHELL_SOURCE / "theme-bootstrap.js").read_text(encoding="utf-8")
    bootstrap_markup = f"<!-- site-shell:bootstrap -->\n<script>{bootstrap}</script>\n<!-- site-shell:bootstrap-end -->"
    env.globals["shell_bootstrap_markup"] = bootstrap_markup

    def header_html(t, base, home, canonical, other_href):
        language_urls = {t["lang"]: canonical, t["other_lang"]: other_href}
        return env.get_template("site_header.html.j2").render(
            global_header=render_header({
                "lang": t["lang"], "assetBase": f"{base}assets/site-shell",
                "languageUrls": language_urls, "active": "impact",
                "contactHref": contact_url("header", t["lang"]),
            }), page_navigation=render_page_navigation({
                "lang": t["lang"], "title": "Open Source Impact", "titleHref": home,
                "links": [{"href": f"{home}#{anchor}", "label": t["nav"][label]} for anchor, label in
                          [("snapshot", "snapshot"), ("provenance", "provenance"), ("method", "method"),
                           ("repositories", "repos"), ("downloads", "downloads")]],
            }), t=t, home=home,
        )

    env.globals["header_html"] = header_html

    totals = snapshot.get("totals", {})
    repos = snapshot.get("repos", [])
    archived = [r for r in repos if r.get("archived")]
    active = active_repos(snapshot)
    history_rows = build_history_rows(history)
    category_groups_cache = {}
    snapshot_discovery_cache = {}

    snapshot_dates = sorted(
        (p.stem for p in (data_dir / "snapshots").glob("*.json")), reverse=True
    ) if (data_dir / "snapshots").exists() else []

    for lang in LANGS:
        t = translations[lang]
        locale = t["locale"]
        prefix = "" if lang == "en" else "de/"
        home_url = f"{SITE_URL}{prefix}"
        # JSON aliases can be deduplicated, but an old HTML alias may preserve
        # earlier figures that the overwritten daily JSON no longer contains.
        snapshot_runs = snapshot_discovery(prefix, snapshot_dates, run_dates, t)
        snapshot_discovery_cache[lang] = snapshot_runs

        alternates = [
            {"hreflang": "en", "href": SITE_URL},
            {"hreflang": "de", "href": f"{SITE_URL}de/"},
            {"hreflang": "x-default", "href": SITE_URL},
        ]

        common = {
            "t": t,
            "locale": locale,
            "snapshot": snapshot,
            "site_url": SITE_URL,
            "current_year": datetime.now(timezone.utc).year,
            "generated_display": format_datetime(snapshot["generated_at"], locale),
            "active_repos": len(active),
            "archived_repos": len(archived),
            "contact": {
                "hero": contact_url("hero", lang),
                "footer": contact_url("footer", lang),
                "repo": contact_url("repo", lang),
            },
        }

        category_groups = build_category_groups(snapshot)
        category_groups_cache[lang] = category_groups
        repo_rows = build_repo_rows(snapshot, lang)

        # ── Dashboard ────────────────────────────────────────────────────────
        write(
            OUTPUT_DIR / prefix / INDEX_HTML,
            env.get_template("index.html.j2").render(
                **common,
                page_title=t["meta"]["title"],
                page_description=t["meta"]["description"],
                canonical=home_url,
                alternates=alternates,
                base="" if lang == "en" else "../",
                home="./",
                other_href=SITE_URL if lang == "de" else f"{SITE_URL}de/",
                json_ld=json_ld_for(t, snapshot, home_url),
                kpis={
                    "lifetime": [(k, totals.get(k)) for k in LIFETIME_KPIS],
                    "recent_30d": [(k, totals.get(k)) for k in RECENT_KPIS],
                },
                reach_components=REACH_WEIGHTS,
                category_groups=category_groups,
                history_rows=history_rows,
                history_from=history_rows[0]["date"] if history_rows else None,
                history_from_display=format_date(history_rows[0]["date"], locale) if history_rows else None,
                repo_rows=repo_rows,
                snapshot_links=[
                    {"date": date, "href": f"snapshot/{date}/"}
                    for date in snapshot_runs[:SNAPSHOT_LINKS]
                ],
                citation=citation_text(t, f"{home_url}snapshot/{current_archive}/", snapshot["generated_at"]),
            ),
        )

        # ── Repository detail pages ──────────────────────────────────────────
        for repo in active:
            life = repo.get("lifetime", {})
            recent = repo.get("recent_30d", {})
            repo_url = f"{home_url}repo/{repo['name']}/"
            repo_view = {**repo, "estimated_downstream_reach": reach_for(repo)}
            write(
                OUTPUT_DIR / prefix / "repo" / repo["name"] / INDEX_HTML,
                env.get_template("repo.html.j2").render(
                    **common,
                    page_title=f"{repo['name']} {t['repo']['heading_suffix']} — {t['hero']['title']}",
                    page_description=repo.get("description") or t["meta"]["description"],
                    canonical=repo_url,
                    alternates=[
                        {"hreflang": "en", "href": f"{SITE_URL}repo/{repo['name']}/"},
                        {"hreflang": "de", "href": f"{SITE_URL}de/repo/{repo['name']}/"},
                        {"hreflang": "x-default", "href": f"{SITE_URL}repo/{repo['name']}/"},
                    ],
                    base=TWO_UP if lang == "en" else TWO_UP + "../",
                    # Two levels up is the language root in both languages.
                    home=TWO_UP,
                    other_href=(
                        f"{SITE_URL}repo/{repo['name']}/" if lang == "de"
                        else f"{SITE_URL}de/repo/{repo['name']}/"
                    ),
                    json_ld=json_ld_for(t, snapshot, repo_url),
                    repo=repo_view,
                    pill=pill_class(repo.get("category", "tool")),
                    pill_label=SHORT_LABELS.get(repo.get("category"), repo.get("category", "?")),
                    product_page=repo.get("homepage") or None,
                    release_published=format_date(
                        (repo.get("latest_release") or {}).get("published_at"), locale
                    ) if repo.get("latest_release") else None,
                    lifetime_kpis=[
                        (k, life.get(k, 0)) for k in
                        ["stars", "forks", "contributors", "external_contributors",
                         "prs_merged", "releases", "commits", "packagist_downloads",
                         "ghcr_downloads", "dependents_repos"]
                    ],
                    recent_kpis=[
                        ("commits_30d", recent.get("commits", 0)),
                        ("issues_opened_30d", recent.get("issues_opened", 0)),
                        ("prs_opened_30d", recent.get("prs_opened", 0)),
                        ("prs_merged_30d", recent.get("prs_merged", 0)),
                        ("releases_30d", recent.get("releases", 0)),
                        ("packagist_downloads_30d", recent.get("packagist_downloads", 0)),
                        ("ghcr_downloads_30d", recent.get("ghcr_downloads", 0)),
                    ],
                ),
            )

        # ── Immutable snapshot pages ─────────────────────────────────────────
        for date in snapshot_dates:
            target = OUTPUT_DIR / prefix / "snapshot" / date / INDEX_HTML
            if target.exists():
                # Written once. Regenerating would break the promise that a cited
                # snapshot URL still shows the figures it showed when cited.
                original = target.read_text(encoding="utf-8")
                migrated = migrate_legacy_snapshot_html(original, t)
                if migrated != original:
                    write(target, migrated)
                continue
            archived_snapshot = json.loads(
                (data_dir / "snapshots" / f"{date}.json").read_text(encoding="utf-8")
            )
            archived_totals = archived_snapshot.get("totals", {})
            snapshot_url = f"{home_url}snapshot/{date}/"
            write(
                target,
                env.get_template("snapshot.html.j2").render(
                    **{**common, "snapshot": archived_snapshot,
                       "generated_display": format_datetime(archived_snapshot["generated_at"], locale),
                       "active_repos": len(active_repos(archived_snapshot))},
                    page_title=f"{t['hero']['title']} · {date}",
                    page_description=t["meta"]["description"],
                    canonical=snapshot_url,
                    alternates=[
                        {"hreflang": "en", "href": f"{SITE_URL}snapshot/{date}/"},
                        {"hreflang": "de", "href": f"{SITE_URL}de/snapshot/{date}/"},
                        {"hreflang": "x-default", "href": f"{SITE_URL}snapshot/{date}/"},
                    ],
                    base=TWO_UP if lang == "en" else TWO_UP + "../",
                    # Two levels up is the language root in both languages.
                    home=TWO_UP,
                    other_href=(
                        f"{SITE_URL}snapshot/{date}/" if lang == "de"
                        else f"{SITE_URL}de/snapshot/{date}/"
                    ),
                    json_ld=json_ld_for(t, archived_snapshot, snapshot_url),
                    snapshot_date=date,
                    kpis={
                        "lifetime": [(k, archived_totals.get(k)) for k in LIFETIME_KPIS],
                        "recent_30d": [(k, archived_totals.get(k)) for k in RECENT_KPIS],
                    },
                    citation=citation_text(t, snapshot_url, archived_snapshot["generated_at"]),
                ),
            )

    # Existing archive HTML is deliberately not regenerated from today's data.
    # Migrate its shell separately, including aliases with no surviving JSON.
    for lang in LANGS:
        prefix = "" if lang == "en" else "de/"
        base = TWO_UP if lang == "en" else TWO_UP + "../"
        for target in (OUTPUT_DIR / prefix / "snapshot").glob("*/index.html"):
            key = target.parent.name
            current = f"{SITE_URL}{prefix}snapshot/{key}/"
            other_prefix = "de/" if lang == "en" else ""
            counterpart = OUTPUT_DIR / other_prefix / "snapshot" / key / INDEX_HTML
            other = f"{SITE_URL}{other_prefix}snapshot/{key}/" if counterpart.is_file() else f"{SITE_URL}{other_prefix}"
            original = target.read_text(encoding="utf-8")
            migrated = migrate_snapshot_shell(original, header_html(translations[lang], base, TWO_UP, current, other), base, bootstrap_markup, lang)
            if migrated != original:
                write(target, migrated)

    error_url = f"{SITE_URL}404.html"
    error_assets = f"{urlsplit(SITE_URL).path.rstrip('/')}/assets"
    write(OUTPUT_DIR / "404.html", env.get_template("not_found.html.j2").render(
        site_title="Open Source Impact", asset_base=error_assets,
        home_en=SITE_URL, home_de=f"{SITE_URL}de/",
        contact=contact_url("error-footer", "en"), shell_bootstrap=bootstrap,
        global_header=render_header({
            "lang": "en", "assetBase": f"{error_assets}/site-shell",
            "languageUrls": {"de": f"{error_url}#deutsch", "en": f"{error_url}#english"},
            "contactHref": contact_url("error-header", "en"),
        }),
    ))

    # ── Data products ────────────────────────────────────────────────────────
    write_csv(build_repo_rows(snapshot, "en"), data_dir / "repositories.csv")
    write(
        data_dir / "data-dictionary.json",
        json.dumps({**DICTIONARY, "generated_at": snapshot["generated_at"]}, indent=2, ensure_ascii=False) + "\n",
    )

    # ── Assets ───────────────────────────────────────────────────────────────
    assets_src = DASHBOARD / "assets"
    assets_dst = OUTPUT_DIR / "assets"
    if assets_dst.exists():
        shutil.rmtree(assets_dst)
    shutil.copytree(assets_src, assets_dst)
    (assets_dst / "site-shell").mkdir()
    for name in ("site-shell.css", "site-shell.js", "lufox-symbol-only.svg"):
        shutil.copyfile(SHELL_SOURCE / name, assets_dst / "site-shell" / name)

    citation_cff = ROOT / "CITATION.cff"
    if citation_cff.exists():
        shutil.copy(citation_cff, OUTPUT_DIR / "CITATION.cff")

    # ── Crawling ─────────────────────────────────────────────────────────────
    urls = [SITE_URL, f"{SITE_URL}de/"]
    for repo in active:
        urls.append(f"{SITE_URL}repo/{repo['name']}/")
        urls.append(f"{SITE_URL}de/repo/{repo['name']}/")
    for lang, snapshot_runs in snapshot_discovery_cache.items():
        prefix = "" if lang == "en" else "de/"
        urls.extend(f"{SITE_URL}{prefix}snapshot/{date}/" for date in snapshot_runs[:SNAPSHOT_LINKS])

    lastmod = snapshot["generated_at"][:10]
    entries = "\n".join(
        f"  <url><loc>{url}</loc><lastmod>{lastmod}</lastmod></url>" for url in urls
    )
    write(
        OUTPUT_DIR / "sitemap.xml",
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{entries}\n</urlset>\n",
    )
    write(
        OUTPUT_DIR / "robots.txt",
        "User-agent: *\nAllow: /\n\n"
        "User-agent: Googlebot\nAllow: /\n\n"
        "User-agent: Bingbot\nAllow: /\n\n"
        "User-agent: OAI-SearchBot\nAllow: /\n\n"
        f"Sitemap: {SITE_URL}sitemap.xml\n",
    )

    print(
        f"Rendered {len(active)} repository pages x {len(LANGS)} languages, "
        f"{len(snapshot_dates)} snapshots, {len(history_rows)} history rows"
    )


if __name__ == "__main__":
    main()
