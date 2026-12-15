"""Fail when the built docs site or a repository Markdown file has a broken local reference.

``zensical build --strict`` validates links written in Markdown pages, but not
links inside API reference pages rendered from docstrings, nor the assets the
theme and pages load. This scans the built site instead:

- HTML ``href`` of ``a``, ``area``, and ``link`` (stylesheets, icons, ...);
- ``src`` of ``img``, ``script``, ``iframe``, ``embed``, ``source``, ``track``,
  ``audio``, ``video``, and ``input``; ``srcset`` of ``img`` and ``source``;
  ``poster`` of ``video``; ``data`` of ``object``;
- ``url(...)`` and ``@import`` in stylesheets and inline ``style`` attributes;
- fragments, against the ``id`` and ``name`` attributes of the target page.

Relative references resolve against the referring file. Root-relative ones
(``/en/latest/page/``) resolve against the site root after removing the base
path of ``site_url`` in ``zensical.toml``. External URLs (any scheme or host)
are ignored; query strings are dropped and percent-encoding is decoded before
the file lookup.

It also checks relative links and images in the repository's own Markdown
files outside ``docs/`` (``README.md``, the skills, ...), which the site build
does not see.

Run after a build:

    uv run zensical build --strict
    uv run python scripts/check_site_links.py
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]

_URL_ATTRIBUTES: dict[str, frozenset[str]] = {
    "href": frozenset({"a", "area", "link"}),
    "src": frozenset(
        {"img", "script", "iframe", "embed", "source", "track", "audio", "video", "input"}
    ),
    "poster": frozenset({"video"}),
    "data": frozenset({"object"}),
}
_SRCSET_TAGS = frozenset({"img", "source"})
# Link relations whose href names a resource elsewhere, not a file of this site.
_EXTERNAL_RELATIONS = frozenset({"canonical", "alternate", "preconnect", "dns-prefetch"})
_CSS_URL = re.compile(r"""url\(\s*(?P<quote>['"]?)(?P<url>.*?)(?P=quote)\s*\)""")
_CSS_IMPORT = re.compile(r"""@import\s+(?P<quote>['"])(?P<url>.*?)(?P=quote)""")
_MARKDOWN_LINK = re.compile(
    r"!?\[[^\]]*\]\(\s*(?:<(?P<angle>[^>]+)>|(?P<url>[^)\s]+))(?:\s+\"[^\"]*\")?\s*\)"
)
_FENCE = re.compile(r"^(```|~~~)")
_SKIPPED_MARKDOWN_PARTS = frozenset(
    {"docs", "site", "node_modules", ".venv", ".git", "dist", "build", ".tox"}
)


@dataclass(frozen=True, slots=True)
class Reference:
    """One local reference found in a file."""

    kind: str
    value: str


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.references: list[Reference] = []
        self.ids: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value for name, value in attrs if value is not None}
        for name in ("id", "name"):
            if identifier := values.get(name):
                self.ids.add(identifier)
        for attribute, tags in _URL_ATTRIBUTES.items():
            value = values.get(attribute)
            if value is None or tag not in tags:
                continue
            relations = set(values.get("rel", "").lower().split())
            if tag == "link" and relations & _EXTERNAL_RELATIONS:
                continue
            self.references.append(Reference(f"{tag} {attribute}", value))
        if tag in _SRCSET_TAGS and (srcset := values.get("srcset")):
            self.references.extend(
                Reference(f"{tag} srcset", candidate) for candidate in srcset_urls(srcset)
            )
        if style := values.get("style"):
            self.references.extend(css_references(style))


def srcset_urls(srcset: str) -> list[str]:
    """Return the URLs of a ``srcset`` value, without their width or density descriptors."""
    return [candidate.split()[0] for candidate in srcset.split(",") if candidate.strip()]


def css_references(css: str) -> list[Reference]:
    """Return the ``url(...)`` and ``@import`` references of a stylesheet."""
    found = [Reference("css url", match["url"]) for match in _CSS_URL.finditer(css)]
    found += [Reference("css @import", match["url"]) for match in _CSS_IMPORT.finditer(css)]
    return [item for item in found if item.value]


def markdown_references(text: str) -> list[Reference]:
    """Return the link and image targets of Markdown text, outside fenced code."""
    references = []
    fenced = False
    for line in text.splitlines():
        if _FENCE.match(line.lstrip()):
            fenced = not fenced
            continue
        if fenced:
            continue
        line = re.sub(r"`[^`]*`", "", line)
        references += [
            Reference("markdown link", match["angle"] or match["url"])
            for match in _MARKDOWN_LINK.finditer(line)
        ]
    return references


def base_path(config: Path) -> str:
    """Return the URL path the site is served under, from ``site_url`` in ``zensical.toml``."""
    if not config.is_file():
        return "/"
    site_url = (
        tomllib.loads(config.read_text(encoding="utf-8")).get("project", {}).get("site_url", "")
    )
    path = urlsplit(site_url).path or "/"
    return path if path.endswith("/") else f"{path}/"


def _is_external(value: str) -> bool:
    parts = urlsplit(value)
    return bool(parts.scheme or parts.netloc)


def _resolve(
    root: Path, origin: Path, path: str, base: str, *, directories: bool = False
) -> Path | None:
    """Resolve a reference's path to a file under ``root``; ``None`` if it escapes or is missing."""
    decoded = unquote(path)
    if decoded.startswith("/"):
        if not decoded.startswith(base) and decoded != base.rstrip("/"):
            return None
        relative = decoded[len(base) :] if decoded.startswith(base) else ""
        candidate = root.joinpath(*PurePosixPath(relative).parts)
    elif decoded:
        candidate = origin.parent.joinpath(*PurePosixPath(decoded).parts)
    else:
        candidate = origin
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        return None
    if resolved.is_dir():
        if directories:
            return resolved
        resolved /= "index.html"
    return resolved if resolved.is_file() else None


def _check(
    root: Path,
    origin: Path,
    reference: Reference,
    base: str,
    ids: dict[Path, set[str]],
    *,
    directories: bool = False,
) -> str | None:
    if _is_external(reference.value):
        return None
    parts = urlsplit(reference.value)
    target = _resolve(root, origin, parts.path, base, directories=directories)
    where = origin.relative_to(root).as_posix()
    if target is None:
        return f"{where}: missing {reference.kind} {reference.value}"
    fragment = unquote(parts.fragment)
    if fragment and target in ids and fragment not in ids[target]:
        return f"{where}: missing anchor in {reference.kind} {reference.value}"
    return None


def broken_links(site: Path, base: str = "/") -> list[str]:
    """Return every broken local reference of the built site under ``site``."""
    site = site.resolve()
    pages: dict[Path, _Page] = {}
    for path in sorted(site.rglob("*.html")):
        page = _Page()
        page.feed(path.read_text(encoding="utf-8"))
        pages[path] = page
    ids = {path: page.ids for path, page in pages.items()}
    found: list[tuple[Path, Reference]] = [
        (path, reference) for path, page in pages.items() for reference in page.references
    ]
    for stylesheet in sorted(site.rglob("*.css")):
        css = stylesheet.read_text(encoding="utf-8", errors="replace")
        found += [(stylesheet, reference) for reference in css_references(css)]
    problems = [_check(site, origin, reference, base, ids) for origin, reference in found]
    return [problem for problem in problems if problem is not None]


def broken_markdown_links(root: Path, files: list[Path]) -> list[str]:
    """Return every broken relative link or image of the given Markdown files."""
    root = root.resolve()
    problems = []
    for path in files:
        origin = path.resolve()
        for reference in markdown_references(origin.read_text(encoding="utf-8")):
            if reference.value.startswith("/"):
                continue
            problem = _check(root, origin, reference, "/", {}, directories=True)
            if problem is not None:
                problems.append(problem)
    return problems


def repository_markdown(root: Path) -> list[Path]:
    """Return the repository's Markdown files that the docs build does not validate."""
    return sorted(
        path
        for path in root.rglob("*.md")
        if not _SKIPPED_MARKDOWN_PARTS.intersection(path.relative_to(root).parts)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("site", nargs="?", default="site", type=Path, help="built site directory")
    parser.add_argument(
        "--base-path",
        help="URL path the site is served under (default: from site_url in zensical.toml)",
    )
    arguments = parser.parse_args(argv)
    if not arguments.site.is_dir():
        print(f"{arguments.site} does not exist; build the docs first.", file=sys.stderr)
        return 2
    base = arguments.base_path or base_path(ROOT / "zensical.toml")
    if not base.endswith("/"):
        base = f"{base}/"
    problems = broken_links(arguments.site, base)
    problems += broken_markdown_links(ROOT, repository_markdown(ROOT))
    for problem in problems:
        print(problem, file=sys.stderr)
    print(f"{len(problems)} broken local references.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
