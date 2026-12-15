"""Checks of ``scripts/check_site_links.py``, the built-site link and asset checker."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

SCRIPT = Path(__file__).parents[2] / "scripts" / "check_site_links.py"


@pytest.fixture(scope="module")
def checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_site_links", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


SITE = {
    "index.html": '<h1 id="top">Home</h1>',
    "guide/index.html": '<h2 id="setup">Setup</h2><a name="legacy"></a>',
    "assets/logo.png": "png",
    "assets/logo@2x.png": "png",
    "assets/app.js": "",
    "assets/my file.css": "",
    "assets/font.woff2": "",
    "assets/theme.css": "@font-face { src: url('font.woff2') format('woff2'); }",
}


@pytest.mark.parametrize(
    "markup",
    [
        '<a href="guide/">guide</a>',
        '<a href="guide/index.html#setup">anchor</a>',
        '<a href="guide/#legacy">named anchor</a>',
        '<h1 id="here"></h1><a href="#here">same page</a>',
        '<a href="/docs/guide/?q=1#setup">root-relative under the base path</a>',
        '<a href="/docs/">base path itself</a>',
        '<img src="assets/logo.png" srcset="assets/logo.png 1x, assets/logo@2x.png 2x">',
        '<picture><source srcset="assets/logo@2x.png 640w"></picture>',
        '<script src="assets/app.js?v=3"></script>',
        '<link rel="stylesheet" href="assets/my%20file.css">',
        '<div style="background: url(assets/logo.png)"></div>',
        '<a href="https://example.com/missing">external</a>',
        '<a href="//cdn.example.com/x.js">protocol-relative</a>',
        '<a href="mailto:a@example.com">mail</a>',
        '<img src="data:image/png;base64,AAAA">',
        '<link rel="canonical" href="/elsewhere/page/">',
    ],
)
def test_valid_local_references_pass(checker: ModuleType, tmp_path: Path, markup: str) -> None:
    site = write(tmp_path, {**SITE, "page.html": markup})

    assert checker.broken_links(site, "/docs/") == []


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ('<a href="nowhere/">x</a>', "page.html: missing a href nowhere/"),
        ('<a href="guide/#absent">x</a>', "page.html: missing anchor in a href guide/#absent"),
        ('<a href="#absent">x</a>', "page.html: missing anchor in a href #absent"),
        ('<a href="/docs/nowhere/">x</a>', "page.html: missing a href /docs/nowhere/"),
        ('<a href="/other/guide/">x</a>', "page.html: missing a href /other/guide/"),
        ('<img src="assets/gone.png">', "page.html: missing img src assets/gone.png"),
        (
            '<img src="assets/logo.png" srcset="assets/logo.png 1x, assets/gone@2x.png 2x">',
            "page.html: missing img srcset assets/gone@2x.png",
        ),
        (
            '<picture><source srcset="assets/gone.webp"></picture>',
            "page.html: missing source srcset assets/gone.webp",
        ),
        ('<script src="assets/gone.js"></script>', "page.html: missing script src assets/gone.js"),
        (
            '<link rel="stylesheet" href="assets/gone.css">',
            "page.html: missing link href assets/gone.css",
        ),
        (
            "<div style=\"background: url('assets/gone.png')\"></div>",
            "page.html: missing css url assets/gone.png",
        ),
        ('<a href="../../etc/passwd">x</a>', "page.html: missing a href ../../etc/passwd"),
    ],
)
def test_broken_local_references_are_reported_with_their_origin(
    checker: ModuleType, tmp_path: Path, markup: str, expected: str
) -> None:
    site = write(tmp_path / "site", {**SITE, "page.html": markup})

    assert checker.broken_links(site, "/docs/") == [expected]


def test_stylesheet_urls_and_imports_are_checked(checker: ModuleType, tmp_path: Path) -> None:
    site = write(
        tmp_path,
        {
            **SITE,
            "assets/broken.css": '@import "missing.css"; .a { background: url("none.svg"); }'
            " .b { background: url(data:image/svg+xml;base64,AAAA); }",
        },
    )

    assert checker.broken_links(site) == [
        "assets/broken.css: missing css url none.svg",
        "assets/broken.css: missing css @import missing.css",
    ]


def test_markdown_links_resolve_files_and_directories(checker: ModuleType, tmp_path: Path) -> None:
    root = write(
        tmp_path,
        {
            "docs/page.md": "# Intro\n",
            "README.md": (
                "## Here\n"
                "[dir](docs) [file](docs/page.md#intro) ![img](missing.png) "
                "[web](https://example.com) [anchor](#here) [gone](<no such.md>)\n"
                "```\n[fenced](ignored.md)\n```\n`[inline](ignored.md)`\n"
            ),
        },
    )

    assert checker.broken_markdown_links(root, [root / "README.md"]) == [
        "README.md: missing markdown link missing.png",
        "README.md: missing markdown link no such.md",
    ]


def test_base_path_comes_from_site_url(checker: ModuleType, tmp_path: Path) -> None:
    config = tmp_path / "zensical.toml"
    config.write_text('[project]\nsite_url = "https://host/en/latest"\n', encoding="utf-8")

    assert checker.base_path(config) == "/en/latest/"
    assert checker.base_path(tmp_path / "absent.toml") == "/"


def test_main_exits_non_zero_on_a_broken_reference(
    checker: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = write(tmp_path, {"index.html": '<img src="gone.png">'})
    (tmp_path / "repo").mkdir()
    monkeypatch.setattr(checker, "ROOT", tmp_path / "repo")

    assert checker.main([str(site), "--base-path", "/"]) == 1
    assert "index.html: missing img src gone.png" in capsys.readouterr().err
    assert checker.main([str(tmp_path / "absent")]) == 2


def test_the_repository_markdown_excludes_the_site_sources(checker: ModuleType) -> None:
    files = {
        path.relative_to(checker.ROOT).parts[0]
        for path in checker.repository_markdown(checker.ROOT)
    }

    assert "README.md" in files
    assert not files & {"docs", "site", ".venv", "node_modules"}


@pytest.mark.parametrize(
    ("srcset", "urls"),
    [
        ("a.png", ["a.png"]),
        ("a.png 1x, b.png 2x", ["a.png", "b.png"]),
        ("a.png 320w,b.png 640w", ["a.png", "b.png"]),
        ("  a.png  1.5x ,\n\tb.png\t2x  ", ["a.png", "b.png"]),
        ("a.png, b.png", ["a.png", "b.png"]),
        ("a,b.png 1x", ["a,b.png"]),
        ("data:image/png;base64,AAAA 1x, b.png 2x", ["data:image/png;base64,AAAA", "b.png"]),
        ("data:image/svg+xml,%3Csvg%3E, b.png 2x", ["data:image/svg+xml,%3Csvg%3E", "b.png"]),
        ("a.png (min-width: 1px, other) 1x, b.png 2x", ["a.png", "b.png"]),
        (",, a.png 1x,,", ["a.png"]),
        ("", []),
    ],
)
def test_srcset_candidates_follow_the_html_parsing_rules(
    checker: ModuleType, srcset: str, urls: list[str]
) -> None:
    assert checker.srcset_urls(srcset) == urls


def test_a_srcset_data_url_does_not_hide_a_missing_candidate(
    checker: ModuleType, tmp_path: Path
) -> None:
    markup = (
        '<img src="assets/logo.png" srcset="data:image/png;base64,AA,BB 1x, assets/gone.png 2x">'
    )
    site = write(tmp_path, {**SITE, "page.html": markup})

    assert checker.broken_links(site, "/docs/") == ["page.html: missing img srcset assets/gone.png"]


def test_root_relative_markdown_links_resolve_against_the_repository_root(
    checker: ModuleType, tmp_path: Path
) -> None:
    root = write(
        tmp_path,
        {
            "docs/guide/README.md": "# Guide\n## Set up\n## Set up\n",
            "assets/logo.png": "png",
            "skills/x/SKILL.md": (
                "[ok](/docs/guide/) [anchor](/docs/guide/#set-up-1) ![img](/assets/logo.png)\n"
                "[gone](/docs/missing.md) [bad anchor](/docs/guide/README.md#absent)\n"
                "[escape](/../outside.md)\n"
            ),
        },
    )

    assert checker.broken_markdown_links(root, [root / "skills/x/SKILL.md"]) == [
        "skills/x/SKILL.md: missing markdown link /docs/missing.md",
        "skills/x/SKILL.md: missing anchor in markdown link /docs/guide/README.md#absent",
        "skills/x/SKILL.md: missing markdown link /../outside.md",
    ]


def test_raw_html_in_markdown_is_checked(checker: ModuleType, tmp_path: Path) -> None:
    root = write(
        tmp_path,
        {
            "logo.png": "png",
            "README.md": (
                '<a id="top"></a>\n'
                '<a href="#top"><img src="logo.png" srcset="logo.png 1x, logo@2x.png 2x"></a>\n'
                '<a href="docs/"><img src="gone.svg" class="off-glb"></a>\n'
                '```html\n<img src="fenced.png">\n```\n'
            ),
        },
    )

    assert checker.broken_markdown_links(root, [root / "README.md"]) == [
        "README.md: missing img srcset logo@2x.png",
        "README.md: missing a href docs/",
        "README.md: missing img src gone.svg",
    ]


def test_markdown_anchors_follow_github_heading_slugs(checker: ModuleType) -> None:
    text = (
        "# AGXAI: Explainable AI\n"
        "## `XAIConfig` options\n"
        "## [Link](x.md) text_with_underscores\n"
        "## Repeat\n## Repeat\n"
        "```\n# not a heading\n```\n"
        '<a name="legacy"></a>\n'
    )

    assert checker.markdown_anchors(text) == {
        "agxai-explainable-ai",
        "xaiconfig-options",
        "link-text_with_underscores",
        "repeat",
        "repeat-1",
        "legacy",
    }


def test_links_to_the_configured_site_url_are_checked_offline(
    checker: ModuleType, tmp_path: Path
) -> None:
    site = write(
        tmp_path / "site",
        {**SITE, "page.html": '<a href="https://Docs.example/docs/nowhere/">x</a>'},
    )
    root = write(
        tmp_path / "repo",
        {
            "README.md": (
                "[ok](https://docs.example/docs/guide/#setup) "
                "[gone](https://docs.example/docs/missing/) "
                "[anchor](https://docs.example/docs/guide/#absent) "
                "[other host](https://elsewhere.example/docs/missing/) "
                "[host root](https://docs.example/) [no base](https://docs.example/docsx/)\n"
            )
        },
    )
    origin = "https://docs.example/docs/"

    assert checker.broken_links(site, "/docs/", origin) == [
        "page.html: missing a href https://Docs.example/docs/nowhere/"
    ]
    assert checker.broken_markdown_links(root, [root / "README.md"], site, "/docs/", origin) == [
        "README.md: missing markdown link https://docs.example/docs/missing/",
        "README.md: missing anchor in markdown link https://docs.example/docs/guide/#absent",
    ]


def test_site_url_comes_from_the_config(checker: ModuleType, tmp_path: Path) -> None:
    config = tmp_path / "zensical.toml"
    config.write_text('[project]\nsite_url = "https://host/en/latest/"\n', encoding="utf-8")

    assert checker.site_url(config) == "https://host/en/latest/"
    assert checker.site_url(tmp_path / "absent.toml") is None
