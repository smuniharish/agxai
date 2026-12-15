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
path of ``site_url`` in ``zensical.toml``. An absolute URL under ``site_url``
itself (``https://host/en/latest/page/``) is checked against the built site,
without any network access. Other external URLs (any other scheme or host)
are ignored; query strings are dropped and percent-encoding is decoded before
the file lookup.

It also checks the repository's own Markdown files outside ``docs/``
(``README.md``, the skills, ...), which the site build does not see: Markdown
links and images, and the ``href``, ``src``, and ``srcset`` of raw HTML in
them. A root-relative link (``/docs/index.md``) resolves against the
repository root, as GitHub renders it; a link under ``site_url`` is checked
against the built site. Fragments of links to Markdown files are checked
against GitHub's heading anchors and the ``id`` and ``name`` attributes of the
target file.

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


_SRCSET_SPACE = frozenset(" \t\n\r\f")


def srcset_urls(srcset: str) -> list[str]:
    """Return the URLs of a ``srcset`` value, without their width or density descriptors.

    Follows the candidate splitting of the HTML standard's srcset parsing
    algorithm: a URL is a run of non-whitespace characters, so commas inside
    it (as in ``data:`` URLs) belong to it, and trailing commas end the
    candidate. Descriptors run to the next comma outside parentheses.
    """
    urls: list[str] = []
    position, end = 0, len(srcset)
    while True:
        while position < end and (srcset[position] in _SRCSET_SPACE or srcset[position] == ","):
            position += 1
        if position >= end:
            return urls
        start = position
        while position < end and srcset[position] not in _SRCSET_SPACE:
            position += 1
        url = srcset[start:position]
        if url.endswith(","):
            if stripped := url.rstrip(","):
                urls.append(stripped)
            continue
        urls.append(url)
        depth = 0
        while position < end:
            character = srcset[position]
            position += 1
            if character == "(":
                depth += 1
            elif character == ")" and depth:
                depth -= 1
            elif character == "," and not depth:
                break


def css_references(css: str) -> list[Reference]:
    """Return the ``url(...)`` and ``@import`` references of a stylesheet."""
    found = [Reference("css url", match["url"]) for match in _CSS_URL.finditer(css)]
    found += [Reference("css @import", match["url"]) for match in _CSS_IMPORT.finditer(css)]
    return [item for item in found if item.value]


def _prose(text: str, *, code: bool = False) -> list[str]:
    """The lines of Markdown text outside fenced code.

    Inline code spans are dropped, or with ``code`` kept without their backticks.
    """
    lines = []
    fenced = False
    for line in text.splitlines():
        if _FENCE.match(line.lstrip()):
            fenced = not fenced
            continue
        if not fenced:
            lines.append(re.sub(r"`([^`]*)`", r"\1" if code else "", line))
    return lines


def markdown_references(text: str) -> list[Reference]:
    """Return the link and image targets of Markdown text and its raw HTML, outside code."""
    lines = _prose(text)
    references = [
        Reference("markdown link", match["angle"] or match["url"])
        for line in lines
        for match in _MARKDOWN_LINK.finditer(line)
    ]
    page = _Page()
    page.feed("\n".join(lines))
    page.close()
    return references + page.references


_HEADING = re.compile(r"^#{1,6}\s+(?P<text>.+?)\s*#*\s*$")


def markdown_anchors(text: str) -> set[str]:
    """Return the fragment targets of Markdown text, as GitHub renders them.

    A heading's anchor is its text without markup, lower-cased, with
    punctuation other than ``-`` and ``_`` removed and spaces turned into
    ``-``; a repeated anchor gets ``-1``, ``-2``, ... The ``id`` and ``name``
    attributes of raw HTML count too.
    """
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for line in _prose(text, code=True):
        if not (match := _HEADING.match(line)):
            continue
        heading = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", match["text"])
        heading = re.sub(r"<[^>]+>", "", heading)
        slug = re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
        count = counts.get(slug, 0)
        counts[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    page = _Page()
    page.feed("\n".join(_prose(text)))
    page.close()
    return anchors | page.ids


def base_path(config: Path) -> str:
    """Return the URL path the site is served under, from ``site_url`` in ``zensical.toml``."""
    if not config.is_file():
        return "/"
    site_url = (
        tomllib.loads(config.read_text(encoding="utf-8")).get("project", {}).get("site_url", "")
    )
    path = urlsplit(site_url).path or "/"
    return path if path.endswith("/") else f"{path}/"


def site_url(config: Path) -> str | None:
    """Return ``site_url`` from ``zensical.toml``, or ``None`` when it is not set."""
    if not config.is_file():
        return None
    value = tomllib.loads(config.read_text(encoding="utf-8")).get("project", {}).get("site_url")
    return value or None


def _is_external(value: str) -> bool:
    parts = urlsplit(value)
    return bool(parts.scheme or parts.netloc)


def _on_site(value: str, origin: str | None) -> str | None:
    """The root-relative form of ``value`` when it is a URL under ``origin``, else ``None``."""
    if origin is None:
        return None
    parts, home = urlsplit(value), urlsplit(origin)
    if (parts.scheme, parts.netloc.lower()) != (home.scheme, home.netloc.lower()):
        return None
    path, base = parts.path or "/", home.path.rstrip("/") + "/"
    if not (path + "/").startswith(base):
        return None
    query = f"?{parts.query}" if parts.query else ""
    fragment = f"#{parts.fragment}" if parts.fragment else ""
    return f"{path}{query}{fragment}"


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
    where: str | None = None,
) -> str | None:
    parts = urlsplit(reference.value)
    target = _resolve(root, origin, parts.path, base, directories=directories)
    where = where or origin.relative_to(root).as_posix()
    if target is None:
        return f"{where}: missing {reference.kind} {reference.value}"
    fragment = unquote(parts.fragment)
    if fragment and target.is_dir() and (target / "README.md").is_file():
        target = target / "README.md"
    if fragment and target in ids and fragment not in ids[target]:
        return f"{where}: missing anchor in {reference.kind} {reference.value}"
    return None


def broken_links(site: Path, base: str = "/", origin: str | None = None) -> list[str]:
    """Return every broken local reference of the built site under ``site``.

    ``origin`` is the site's own ``site_url``: absolute links under it are
    checked like root-relative ones.
    """
    site = site.resolve()
    pages = _site_pages(site)
    ids = {path: page.ids for path, page in pages.items()}
    found: list[tuple[Path, Reference]] = [
        (path, reference) for path, page in pages.items() for reference in page.references
    ]
    for stylesheet in sorted(site.rglob("*.css")):
        css = stylesheet.read_text(encoding="utf-8", errors="replace")
        found += [(stylesheet, reference) for reference in css_references(css)]
    problems = []
    for path, reference in found:
        local = _on_site(reference.value, origin)
        if local is not None:
            where = path.relative_to(site).as_posix()
            problem = _check(site, path, Reference(reference.kind, local), base, ids, where=where)
            problems.append(problem and problem.replace(local, reference.value, 1))
        elif not _is_external(reference.value):
            problems.append(_check(site, path, reference, base, ids))
    return [problem for problem in problems if problem is not None]


def _site_pages(site: Path) -> dict[Path, _Page]:
    pages: dict[Path, _Page] = {}
    for path in sorted(site.rglob("*.html")):
        page = _Page()
        page.feed(path.read_text(encoding="utf-8"))
        pages[path] = page
    return pages


def broken_markdown_links(
    root: Path,
    files: list[Path],
    site: Path | None = None,
    base: str = "/",
    origin: str | None = None,
) -> list[str]:
    """Return every broken local link or image of the given Markdown files.

    Relative and root-relative links resolve in the repository under ``root``.
    Links under ``origin`` (the docs ``site_url``) resolve in the built
    ``site``, when one is given.
    """
    root = root.resolve()
    anchors: dict[Path, set[str]] = {}
    site_ids: dict[Path, set[str]] | None = None
    problems = []
    for path in files:
        source = path.resolve()
        where = source.relative_to(root).as_posix()
        for reference in markdown_references(source.read_text(encoding="utf-8")):
            local = _on_site(reference.value, origin) if site is not None else None
            if local is not None and site is not None:
                if site_ids is None:
                    site_ids = {
                        page: item.ids for page, item in _site_pages(site.resolve()).items()
                    }
                problem = _check(
                    site.resolve(),
                    site.resolve() / "index.html",
                    Reference(reference.kind, local),
                    base,
                    site_ids,
                    where=where,
                )
                problems.append(problem and problem.replace(local, reference.value, 1))
                continue
            if _is_external(reference.value):
                continue
            target = _markdown_target(root, source, reference.value)
            if target is not None and target not in anchors:
                anchors[target] = markdown_anchors(target.read_text(encoding="utf-8"))
            problems.append(_check(root, source, reference, "/", anchors, directories=True))
    return [problem for problem in problems if problem is not None]


def _markdown_target(root: Path, source: Path, value: str) -> Path | None:
    """The Markdown file whose anchors a link's fragment names, if any."""
    target = _resolve(root, source, urlsplit(value).path, "/", directories=True)
    if target is not None and target.is_dir():
        target = target / "README.md"
    return target if target is not None and target.suffix == ".md" and target.is_file() else None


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
    origin = site_url(ROOT / "zensical.toml")
    problems = broken_links(arguments.site, base, origin)
    problems += broken_markdown_links(ROOT, repository_markdown(ROOT), arguments.site, base, origin)
    for problem in problems:
        print(problem, file=sys.stderr)
    print(f"{len(problems)} broken local references.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
