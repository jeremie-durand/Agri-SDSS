"""Unit tests for ``scripts/release_notes.py``, fed recorded ``git log`` text.

Run via ``make test-scripts``, which bind-mounts the repo at ``/repo`` and puts
``scripts/`` on the import path.
"""

from __future__ import annotations

import io

import pytest
import release_notes
from release_notes import PullRequest, parse_log, render, sections_of, type_of

pytestmark = pytest.mark.unit

REPO: str = "owner/repo"


def merge_record(subject: str, title: str = "", files: tuple[str, ...] = ()) -> str:
    """Build one record in the ``%x1e%H%n%B%x1f`` + ``--name-only`` format."""
    body = f"{subject}\n\n{title}\n" if title else f"{subject}\n"
    file_block = "\n" + "\n".join(files) + "\n" if files else ""
    return f"\x1e0123abcd\n{body}\x1f\n{file_block}"


def pr_record(number: int, branch: str, title: str, files: tuple[str, ...] = ()) -> str:
    return merge_record(
        f"Merge pull request #{number} from owner/{branch}", title, files
    )


def pr(title: str, files: tuple[str, ...], branch: str = "feature/x") -> PullRequest:
    return PullRequest(1, branch, title, files)


def test_parse_log_reads_number_title_branch_and_files() -> None:
    text = pr_record(
        461,
        "bugfix/parquet-schema",
        "fix(vector-api): refresh the cache",
        ("vector-api/src/a.py", "vector-api/test/test_a.py"),
    )

    parsed = parse_log(text)

    assert parsed.pull_requests == [
        PullRequest(
            461,
            "bugfix/parquet-schema",
            "fix(vector-api): refresh the cache",
            ("vector-api/src/a.py", "vector-api/test/test_a.py"),
        )
    ]
    assert parsed.skipped_merges == 0


def test_parse_log_returns_oldest_merge_first() -> None:
    text = pr_record(3, "feature/c", "feat: c") + pr_record(2, "feature/b", "feat: b")

    numbers = [entry.number for entry in parse_log(text).pull_requests]

    assert numbers == [2, 3]


def test_parse_log_drops_release_pr() -> None:
    text = pr_record(473, "develop", "Release v2.2.0", ("CLAUDE.md",))

    parsed = parse_log(text)

    assert parsed.pull_requests == []
    assert parsed.skipped_merges == 0
    assert parsed.release_prs == [(473, "owner/develop")]


def test_parse_log_skips_and_counts_branch_sync_merges() -> None:
    text = merge_record(
        "Merge remote-tracking branch 'origin/develop' into feature/x",
        files=("process-api/a.py",),
    ) + pr_record(5, "feature/x", "feat: x", ("process-api/a.py",))

    parsed = parse_log(text)

    assert [entry.number for entry in parsed.pull_requests] == [5]
    assert parsed.skipped_merges == 1


def test_parse_log_falls_back_to_branch_without_title() -> None:
    parsed = parse_log(pr_record(9, "feature/no-title", ""))

    assert parsed.pull_requests[0].title == "feature/no-title"


def test_single_service_pr() -> None:
    assert sections_of(pr("fix: a", ("vector-api/src/a.py",))) == ["vector-api"]


def test_multi_service_pr_listed_under_each_service() -> None:
    files = ("frontend/home/html/js/app.js", "process-api/processes/a.py")

    assert sections_of(pr("feat: a", files)) == ["process-api", "home (map UI)"]


def test_service_pr_with_shared_files_stays_out_of_platform() -> None:
    files = (
        "process-api/processes/a.py",
        "docker-compose.yml",
        "agri_i18n/locales/fr/LC_MESSAGES/messages.po",
    )

    assert sections_of(pr("feat: a", files)) == ["process-api"]


def test_ci_only_pr_goes_to_platform() -> None:
    assert sections_of(pr("ci: a", (".github/dependabot.yml",))) == ["Platform"]


def test_locale_only_pr_goes_to_platform() -> None:
    files = ("agri_i18n/locales/fr/LC_MESSAGES/messages.po",)

    assert sections_of(pr("chore: a", files)) == ["Platform"]


def test_agri_i18n_code_is_its_own_section() -> None:
    assert sections_of(pr("fix: a", ("agri_i18n/middleware.py",))) == ["agri_i18n"]


def test_empty_merge_goes_to_platform() -> None:
    assert sections_of(pr("chore: a", ())) == ["Platform"]


def test_four_service_pr_stays_per_service() -> None:
    files = (
        "process-api/a.py",
        "stac-api/b.py",
        "chatbot/c.py",
        "frontend/home/d.js",
    )

    assert sections_of(pr("feat: a", files)) == [
        "stac-api",
        "process-api",
        "chatbot",
        "home (map UI)",
    ]


def test_hyperspectral_file_goes_to_its_own_section() -> None:
    assert sections_of(pr("feat: a", ("hyperspectral/src/hyperspectral/a.py",))) == [
        "hyperspectral"
    ]


@pytest.mark.parametrize("count", [5, 6])
def test_pr_across_threshold_services_goes_to_platform_only(count: int) -> None:
    files = (
        "gis-pipeline/a.py",
        "stac-api/a.py",
        "vector-api/a.py",
        "raster-api/a.py",
        "process-api/a.py",
        "chatbot/a.py",
    )[:count]

    assert sections_of(pr("chore: a", files)) == ["Platform"]


@pytest.mark.parametrize(
    ("title", "branch", "expected"),
    [
        ("feat(process-api): a", "feature/a", "Features"),
        ("feat!: a", "feature/a", "Features"),
        ("fix(ui): a", "bugfix/a", "Fixes"),
        ("Fix: a", "bugfix/a", "Fixes"),
        ("chore(deps): bump a", "feature/a", "Dependencies"),
        ("chore: bump a from 1 to 2", "dependabot/pip/a-2", "Dependencies"),
        ("chore: chatbot update", "chore/chatbot-v0.3.1-alpha", "Dependencies"),
        ("chore(ci): a", "feature/a", "Other changes"),
        ("docs: a", "feature/a", "Other changes"),
        ("test: a", "test/a", "Other changes"),
        ("refactor(frontend): a", "feature/a", "Other changes"),
        ("Add a thing", "feature/a", "Other changes"),
    ],
)
def test_type_of(title: str, branch: str, expected: str) -> None:
    assert type_of(pr(title, (), branch)) == expected


def test_render_groups_by_service_then_type_in_order() -> None:
    pull_requests = [
        PullRequest(3, "dependabot/pip/a", "chore: bump a", ("vector-api/r.txt",)),
        PullRequest(4, "bugfix/b", "fix(vector-api): b", ("vector-api/b.py",)),
        PullRequest(5, "feature/c", "feat(vector-api): c", ("vector-api/c.py",)),
        PullRequest(6, "feature/d", "docs: d", ("docs/d.md",)),
        PullRequest(7, "feature/e", "feat: e", ("gis-pipeline/e.py",)),
    ]

    notes = render(pull_requests, REPO, "v1", "v2")

    expected = """## What's Changed

### gis-pipeline

#### Features

- feat: e ([#7](https://github.com/owner/repo/pull/7))

### vector-api

#### Features

- feat(vector-api): c ([#5](https://github.com/owner/repo/pull/5))

#### Fixes

- fix(vector-api): b ([#4](https://github.com/owner/repo/pull/4))

#### Dependencies

- chore: bump a ([#3](https://github.com/owner/repo/pull/3))

### Platform

#### Other changes

- docs: d ([#6](https://github.com/owner/repo/pull/6))

**Full Changelog**: https://github.com/owner/repo/compare/v1...v2
"""
    assert notes == expected


def test_render_keeps_merge_order_inside_a_group() -> None:
    pull_requests = [
        PullRequest(9, "feature/a", "feat: a", ("caddy/Caddyfile",)),
        PullRequest(2, "feature/b", "feat: b", ("caddy/Caddyfile",)),
    ]

    notes = render(pull_requests, REPO, "v1", "v2")

    assert notes.index("[#9]") < notes.index("[#2]")


def test_render_repeats_multi_service_pr_in_each_section() -> None:
    files = ("process-api/a.py", "frontend/home/a.js")
    notes = render([PullRequest(8, "feature/a", "feat: a", files)], REPO, "v1", "v2")

    assert notes.count("- feat: a ([#8]") == 2
    assert "### process-api" in notes
    assert "### home (map UI)" in notes


def test_render_leaves_out_untouched_services() -> None:
    notes = render(
        [PullRequest(1, "feature/a", "feat: a", ("vector-api/a.py",))],
        REPO,
        "v1",
        "v2",
    )

    assert "### raster-api" not in notes


def test_render_empty_range() -> None:
    notes = render([], REPO, "v1", "v2")

    assert notes == (
        "## What's Changed\n\n"
        "No pull request was merged in this range.\n\n"
        "**Full Changelog**: https://github.com/owner/repo/compare/v1...v2\n"
    )


def test_main_prints_notes_and_skipped_count(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = merge_record("Merge branch 'develop' into feature/x") + pr_record(
        5, "feature/x", "feat: x", ("raster-api/a.py",)
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(text))

    code = release_notes.main(["--from", "v1", "--to", "v2", "--repo", REPO])

    captured = capsys.readouterr()
    assert code == 0
    assert "### raster-api" in captured.out
    assert captured.out.endswith("compare/v1...v2\n")
    assert "Skipped 1 merge(s)" in captured.err


def test_main_reports_left_out_release_prs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = pr_record(473, "develop", "Release v2.2.0", ("CLAUDE.md",))
    monkeypatch.setattr("sys.stdin", io.StringIO(text))

    release_notes.main(["--from", "v1", "--to", "v2", "--repo", REPO])

    captured = capsys.readouterr()
    assert "[#473]" not in captured.out
    assert "Left out release PR #473 from owner/develop." in captured.err


def test_main_help_works_without_module_docstring(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(release_notes, "__doc__", None)

    with pytest.raises(SystemExit) as excinfo:
        release_notes.main(["--help"])

    assert excinfo.value.code == 0

    assert "grouped by service" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ["--to", "v2", "--repo", REPO],
        ["--from", "v1", "--repo", REPO],
        ["--from", "v1", "--to", "v2"],
    ],
)
def test_main_requires_every_argument(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        release_notes.main(argv)

    assert excinfo.value.code != 0
    assert "usage:" in capsys.readouterr().err
