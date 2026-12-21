"""Guards the agent-instruction files: guide list and size, anchors, rule frontmatter.

The guides are the root ``CLAUDE.md`` and every ``CLAUDE.md`` linked from its
service table. Rules moved out of a guide live in service docs behind an
anchor link, so a renamed heading silently cuts a rule off from the guide that
points to it. Every guide loads into each session that touches its service,
so it stays within ``MAX_GUIDE_LINES`` and ``MAX_GUIDE_BYTES``. A
``.claude/rules/`` file without valid ``paths`` frontmatter is never loaded.

Run via ``make test-repo-consistency``, which bind-mounts the repo at
``/repo``. No image ships ``git``, so the files are found by walking the tree.
"""

import os
import re
from collections.abc import Iterator
from fnmatch import fnmatch
from pathlib import Path
from urllib.parse import unquote

import pytest
import yaml

REPO_ROOT: Path = Path(__file__).resolve().parent.parent.parent
ROOT_GUIDE: Path = REPO_ROOT / "CLAUDE.md"
RULES_DIR: Path = REPO_ROOT / ".claude" / "rules"
MAX_GUIDE_LINES = 200
MAX_GUIDE_BYTES = 16_384

# Local-only trees: payloads, planning files and scratch that quote headings
# about to change. Walking them fails a local run that CI, without them, passes.
_PRUNED_ROOT_PATHS = (
    "data/*",
    "openspec",
    "hyperspectral",
    "docs/superpowers",
    ".claude/commands",
    ".claude/worktrees",
    ".claude/skills/openspec-*",
)
_PRUNED_DIR_NAMES = frozenset({"node_modules", "__pycache__", ".pytest_cache"})

pytestmark = pytest.mark.unit

_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(?P<text>.+?)\s*#*\s*$")
_INLINE_CODE = re.compile(r"`+[^`]*`+")
_EMPHASIS = re.compile(r"(?<![\w_])(_{1,2})(\S(?:.*?\S)?)\1(?![\w_])")
_FRONTMATTER = re.compile(r"---\n(?P<body>.*?)\n---\n", re.DOTALL)
_LINK = re.compile(r"\]\((?P<target>[^)\s]+)\)")
_MD_LINK_TEXT = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HTML_TAG = re.compile(r"<[^>]+>")
_SLUG_DROP = re.compile(r"[^\w\- ]")


def _prose_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield ``(line_number, line)`` for lines outside fenced code blocks."""
    fence: str | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        match = _FENCE.match(line)
        if match:
            if fence is None:
                fence = match.group(1)
            elif match.group(1) == fence:
                fence = None
            continue
        if fence is None:
            yield number, line


def _rendered_text(markdown: str) -> str:
    """Return the plain text of inline Markdown outside code spans."""
    text = _MD_LINK_TEXT.sub(r"\1", markdown)
    text = _HTML_TAG.sub("", text)
    return _EMPHASIS.sub(r"\2", text)


def github_slug(heading: str) -> str:
    """Return the anchor GitHub generates for a heading's text, before dedup."""
    parts = re.split(f"({_INLINE_CODE.pattern})", heading)
    text = "".join(
        part.strip("`") if index % 2 else _rendered_text(part)
        for index, part in enumerate(parts)
    )
    return _SLUG_DROP.sub("", text.lower()).replace(" ", "-")


def heading_slugs(text: str) -> set[str]:
    """Return every anchor of a Markdown document, with ``-N`` duplicate suffixes."""
    slugs: set[str] = set()
    occurrences: dict[str, int] = {}
    for _, line in _prose_lines(text):
        match = _HEADING.match(line)
        if not match:
            continue
        base = github_slug(match.group("text"))
        slug = base
        count = occurrences.get(base, 0)
        while slug in slugs:
            count += 1
            slug = f"{base}-{count}"
        occurrences[base] = count
        slugs.add(slug)
    return slugs


def _without_code(text: str) -> str:
    """Blank fenced blocks and code spans, keeping every line in place."""
    lines = text.splitlines()
    prose = dict(_prose_lines(text))
    kept = "\n".join(prose.get(number, "") for number in range(1, len(lines) + 1))
    return _INLINE_CODE.sub(lambda span: "\n" * span.group().count("\n"), kept)


def fragment_links(text: str) -> Iterator[tuple[int, str]]:
    """Yield ``(line_number, target)`` for relative links with an anchor.

    Same-file ``#anchor`` links count; other targets must be ``.md`` files.
    """
    for number, line in enumerate(_without_code(text).splitlines(), start=1):
        for match in _LINK.finditer(line):
            target = match.group("target")
            if "://" in target or target.startswith(("mailto:", "/")):
                continue
            path, sep, fragment = target.partition("#")
            if sep and fragment and (not path or path.endswith(".md")):
                yield number, target


def guide_paths(root_guide_text: str) -> list[str]:
    """Return the guide paths linked from the root service table, root first."""
    guides = ["CLAUDE.md"]
    in_table = False
    for _, line in _prose_lines(root_guide_text):
        if not line.startswith("|"):
            if in_table:
                break
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if not in_table:
            in_table = len(cells) > 1 and cells[1] == "Service guide"
            continue
        if len(cells) < 2:
            continue
        for match in _LINK.finditer(cells[1]):
            target = match.group("target")
            if Path(target).name == "CLAUDE.md":
                guides.append(target)
    return guides


def _walked(root: Path, directory: Path) -> bool:
    if directory.name in _PRUNED_DIR_NAMES:
        return False
    relative = directory.relative_to(root).as_posix()
    if directory.name.startswith(".") and relative != ".claude":
        return False
    return not any(fnmatch(relative, pattern) for pattern in _PRUNED_ROOT_PATHS)


def repo_markdown(root: Path = REPO_ROOT) -> Iterator[Path]:
    """Yield the repository's Markdown files, skipping local-only trees."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if _walked(root, Path(dirpath) / name)]
        for filename in filenames:
            if filename.endswith(".md"):
                yield Path(dirpath) / filename


def _checked_files() -> list[Path]:
    """Guides, rule files, and every other Markdown file linking to a guide anchor."""
    files = {REPO_ROOT / guide for guide in guide_paths(ROOT_GUIDE.read_text())}
    files.update(RULES_DIR.glob("*.md"))
    for path in repo_markdown():
        if any(
            Path(target.partition("#")[0]).name == "CLAUDE.md"
            for _, target in fragment_links(path.read_text())
        ):
            files.add(path)
    return sorted(path for path in files if path.is_file())


def broken_links(source: Path, text: str, root: Path = REPO_ROOT) -> list[str]:
    """Return one message per anchor link of ``source`` that does not resolve."""
    problems: list[str] = []
    for number, target in fragment_links(text):
        path, _, fragment = target.partition("#")
        where = f"{source.relative_to(root)}:{number}: {target}"
        resolved = (source.parent / unquote(path)).resolve()
        if path and not resolved.is_file():
            problems.append(f"{where}: no file {path}")
            continue
        target_text = resolved.read_text() if path else text
        if unquote(fragment).lower() not in heading_slugs(target_text):
            problems.append(f"{where}: no heading with anchor #{fragment}")
    return problems


def guide_size_problem(guide: Path, root: Path = REPO_ROOT) -> str | None:
    """Return why a guide is over the line or byte limit, or ``None``."""
    data = guide.read_bytes()
    lines = len(data.splitlines())
    if lines <= MAX_GUIDE_LINES and len(data) <= MAX_GUIDE_BYTES:
        return None
    return (
        f"{guide.relative_to(root)}: {lines} lines and {len(data)} bytes, "
        f"over the {MAX_GUIDE_LINES}-line or {MAX_GUIDE_BYTES}-byte limit"
    )


def rule_frontmatter_problem(name: str, text: str) -> str | None:
    """Return why a rule file's ``paths`` frontmatter is invalid, or ``None``."""
    match = _FRONTMATTER.match(text)
    if not match:
        return f"{name}: no YAML frontmatter at the top of the file"
    try:
        meta = yaml.safe_load(match.group("body"))
    except yaml.YAMLError as exc:
        return f"{name}: frontmatter is not valid YAML: {exc}"
    paths = meta.get("paths") if isinstance(meta, dict) else None
    if (
        not isinstance(paths, list)
        or not paths
        or not all(isinstance(glob, str) and glob for glob in paths)
    ):
        return f"{name}: paths must be a non-empty list of glob strings, got {paths!r}"
    return None


@pytest.mark.parametrize(
    ("heading", "slug"),
    [
        ("The `/pedo-properties` Endpoint", "the-pedo-properties-endpoint"),
        ("Chatbot ↔ Map Bridge", "chatbot--map-bridge"),
        ("The `url` Contract", "the-url-contract"),
        ("Run the tests (inside Docker)", "run-the-tests-inside-docker"),
        ("6. Security checklist", "6-security-checklist"),
        ("snake_case and kebab-case", "snake_case-and-kebab-case"),
        ("See [the guide](docs/GUIDE.md)", "see-the-guide"),
        ("Rebuilding `<table>.duckdb`", "rebuilding-tableduckdb"),
        ("_Note_ on _private_tables", "note-on-_private_tables"),
        ("__Bold__ step", "bold-step"),
        ("Données du sol", "données-du-sol"),
    ],
)
def test_github_slug(heading: str, slug: str) -> None:
    assert github_slug(heading) == slug


def test_duplicate_headings_get_numbered_anchors() -> None:
    text = "# Notes\n\n## Testing\n\n```\n# Testing\n```\n\n## Testing\n\n### Testing\n"
    assert heading_slugs(text) == {"notes", "testing", "testing-1", "testing-2"}


def test_duplicate_suffix_skips_a_heading_that_already_has_it() -> None:
    assert heading_slugs("# Foo\n# Foo 1\n# Foo\n") == {"foo", "foo-1", "foo-2"}


def test_fragment_links_skip_code_and_urls() -> None:
    text = (
        "[a](x.md#one) [b](https://h/x.md#two) [c](#three) [d](y.md)\n"
        "`[e](x.md#four)`\n"
        "```\n[f](x.md#five)\n```\n"
        "[g](../z.md#six)\n"
    )
    assert list(fragment_links(text)) == [
        (1, "x.md#one"),
        (1, "#three"),
        (6, "../z.md#six"),
    ]


def test_fragment_links_survive_a_code_span_wrapped_across_lines() -> None:
    text = "Keep `one\nwork` and see [Rules](docs/P.md#rules) for `x`.\n"
    assert list(fragment_links(text)) == [(2, "docs/P.md#rules")]


def test_guide_paths_reads_the_service_table() -> None:
    text = (
        "| Service | Service guide |\n| --- | --- |\n"
        "| `a` | [a/CLAUDE.md](a/CLAUDE.md) |\n"
        "| `b` | — [docs/B.md](docs/B.md) |\n\n"
        "| Other | [c/CLAUDE.md](c/CLAUDE.md) |\n"
    )
    assert guide_paths(text) == ["CLAUDE.md", "a/CLAUDE.md"]


def test_broken_links_names_file_and_link(tmp_path: Path) -> None:
    (tmp_path / "target.md").write_text("# Present\n")
    source = tmp_path / "source.md"
    text = "[ok](target.md#present)\n[bad](target.md#absent)\n[gone](none.md#x)\n"
    assert broken_links(source, text, root=tmp_path) == [
        "source.md:2: target.md#absent: no heading with anchor #absent",
        "source.md:3: none.md#x: no file none.md",
    ]


def test_broken_links_checks_same_file_anchors(tmp_path: Path) -> None:
    source = tmp_path / "source.md"
    text = "# Key Patterns\n\n[ok](#key-patterns) [bad](#key-pattern)\n"
    assert broken_links(source, text, root=tmp_path) == [
        "source.md:3: #key-pattern: no heading with anchor #key-pattern",
    ]


def test_repo_markdown_prunes_only_local_trees(tmp_path: Path) -> None:
    kept = [
        "data/README.md",
        "docs/data/guide.md",
        ".claude/rules/r.md",
        ".claude/skills/own/S.md",
    ]
    pruned = [
        "data/output/payload.md",
        ".claude/worktrees/w/CLAUDE.md",
        "gis-pipeline/.venv/lib/x.md",
        "openspec/changes/c/proposal.md",
        "docs/superpowers/plan.md",
        ".claude/skills/openspec-apply/S.md",
        ".git/x.md",
        "frontend/home/node_modules/pkg/README.md",
    ]
    for relative in kept + pruned:
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text("# T\n")
    found = {path.relative_to(tmp_path).as_posix() for path in repo_markdown(tmp_path)}
    assert found == set(kept)


@pytest.mark.parametrize(
    ("text", "valid"),
    [
        ('---\npaths:\n  - "**/*.py"\n---\n# R\n', True),
        ("# R\n", False),
        ("---\npaths: []\n---\n", False),
        ("---\npaths: '**/*.py'\n---\n", False),
        ("---\npaths:\n  - 3\n---\n", False),
        ("---\npaths: [unclosed\n---\n", False),
    ],
)
def test_rule_frontmatter_problem(text: str, valid: bool) -> None:
    problem = rule_frontmatter_problem("r.md", text)
    assert (problem is None) is valid
    if not valid:
        assert problem.startswith("r.md: ")


@pytest.mark.parametrize(
    ("content", "too_big"),
    [
        ("line\n" * MAX_GUIDE_LINES, False),
        ("line\n" * (MAX_GUIDE_LINES + 1), True),
        ("x" * MAX_GUIDE_BYTES, False),
        ("x" * (MAX_GUIDE_BYTES + 1), True),
    ],
)
def test_guide_size_problem(tmp_path: Path, content: str, too_big: bool) -> None:
    guide = tmp_path / "svc" / "CLAUDE.md"
    guide.parent.mkdir()
    guide.write_text(content)
    problem = guide_size_problem(guide, root=tmp_path)
    assert (problem is not None) is too_big
    if too_big:
        assert problem.startswith("svc/CLAUDE.md: ")


def test_guide_size_problem_names_the_line_count(tmp_path: Path) -> None:
    guide = tmp_path / "CLAUDE.md"
    guide.write_text("line\n" * 201)
    assert guide_size_problem(guide, root=tmp_path) == (
        "CLAUDE.md: 201 lines and 1005 bytes, over the 200-line or 16384-byte limit"
    )


def test_guides_fit_the_size_limit() -> None:
    problems = [
        problem
        for guide in guide_paths(ROOT_GUIDE.read_text())
        if (problem := guide_size_problem(REPO_ROOT / guide))
    ]
    assert not problems, "\n".join(problems)


def test_every_listed_guide_exists() -> None:
    guides = guide_paths(ROOT_GUIDE.read_text())
    missing = [guide for guide in guides if not (REPO_ROOT / guide).is_file()]
    assert len(guides) > 1, "no service table found in the root CLAUDE.md"
    assert (
        not missing
    ), f"guides linked from the root service table are missing: {missing}"


def test_anchor_links_resolve() -> None:
    problems = [
        problem
        for path in _checked_files()
        for problem in broken_links(path, path.read_text())
    ]
    assert not problems, "broken anchor links:\n" + "\n".join(problems)


def test_rule_files_have_paths_frontmatter() -> None:
    rule_files = sorted(RULES_DIR.glob("*.md"))
    assert rule_files, f"no rule files under {RULES_DIR}"
    problems = [
        problem
        for path in rule_files
        if (problem := rule_frontmatter_problem(path.name, path.read_text()))
    ]
    assert not problems, "\n".join(problems)
