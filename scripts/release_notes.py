#!/usr/bin/env python3
"""
Print GitHub release notes grouped by service, then by change type.

Reads ``git log`` output for the merges between two refs on stdin, produced by

    git log --merges --diff-merges=first-parent --name-only \
        --format='%x1e%H%n%B%x1f' FROM..TO

and prints the Markdown body of the GitHub release. A pull request is listed
under every service whose directory its merge changed. It goes to Platform
instead when it changes no service directory, or when it changes
PLATFORM_SERVICE_THRESHOLD services or more. The release PR (head branch
``develop``) and merges that are not pull requests are left out.

Run it with ``make release-notes FROM=<tag> TO=<ref>``. Standard library only,
offline: the repository name only builds links.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass

RECORD_SEPARATOR: str = "\x1e"
MESSAGE_END: str = "\x1f"
RELEASE_BRANCH: str = "develop"
PLATFORM: str = "Platform"
PLATFORM_SERVICE_THRESHOLD: int = 5

SERVICE_PATHS: tuple[tuple[str, str], ...] = (
    ("gis-pipeline", "gis-pipeline/"),
    ("hyperspectral", "hyperspectral/"),
    ("stac-api", "stac-api/"),
    ("vector-api", "vector-api/"),
    ("raster-api", "raster-api/"),
    ("process-api", "process-api/"),
    ("chatbot", "chatbot/"),
    ("home (map UI)", "frontend/home/"),
    ("stac-browser", "frontend/stac-browser/"),
    ("caddy", "caddy/"),
    ("agri_i18n", "agri_i18n/"),
)
SHARED_PATHS: tuple[str, ...] = ("agri_i18n/locales/",)
SECTION_ORDER: tuple[str, ...] = (*(name for name, _ in SERVICE_PATHS), PLATFORM)

FEATURES: str = "Features"
FIXES: str = "Fixes"
DEPENDENCIES: str = "Dependencies"
OTHER: str = "Other changes"
TYPE_ORDER: tuple[str, ...] = (FEATURES, FIXES, DEPENDENCIES, OTHER)
DEPENDENCY_BRANCH_PREFIXES: tuple[str, ...] = ("dependabot/", "chore/chatbot-")

_PR_SUBJECT = re.compile(r"^Merge pull request #(?P<number>\d+) from (?P<head>\S+)$")
_TITLE_PREFIX = re.compile(r"^(?P<type>[a-zA-Z]+)(?:\((?P<scope>[^)]*)\))?!?:")


@dataclass(frozen=True)
class PullRequest:
    """A merged pull request and the files its merge brought in."""

    number: int
    branch: str
    title: str
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class ParsedLog:
    """Pull requests found in a log, the release PRs left out, and non-PR merges."""

    pull_requests: list[PullRequest]
    skipped_merges: int
    release_prs: list[tuple[int, str]]


def parse_log(text: str) -> ParsedLog:
    """Parse ``git log`` records into pull requests, oldest merge first."""
    pull_requests: list[PullRequest] = []
    skipped = 0
    release_prs: list[tuple[int, str]] = []
    for record in text.split(RECORD_SEPARATOR):
        if not record.strip():
            continue
        message, _, file_block = record.partition(MESSAGE_END)
        lines = message.strip("\n").split("\n")
        subject = lines[1].strip() if len(lines) > 1 else ""
        match = _PR_SUBJECT.match(subject)
        if match is None:
            skipped += 1
            continue
        branch = match["head"].split("/", 1)[-1]
        if branch == RELEASE_BRANCH:
            release_prs.append((int(match["number"]), match["head"]))
            continue
        title = next((line.strip() for line in lines[2:] if line.strip()), branch)
        files = tuple(line.strip() for line in file_block.splitlines() if line.strip())
        pull_requests.append(PullRequest(int(match["number"]), branch, title, files))
    pull_requests.reverse()
    return ParsedLog(pull_requests, skipped, sorted(release_prs))


def service_of(path: str) -> str | None:
    """Return the service section owning ``path``, or None for a shared file."""
    if path.startswith(SHARED_PATHS):
        return None
    for name, prefix in SERVICE_PATHS:
        if path.startswith(prefix):
            return name
    return None


def sections_of(pull_request: PullRequest) -> list[str]:
    """Return the sections a pull request is listed under, in section order."""
    services = {service_of(path) for path in pull_request.files} - {None}
    if not services or len(services) >= PLATFORM_SERVICE_THRESHOLD:
        return [PLATFORM]
    return [name for name in SECTION_ORDER if name in services]


def type_of(pull_request: PullRequest) -> str:
    """Classify a pull request from its title prefix and head branch."""
    if pull_request.branch.startswith(DEPENDENCY_BRANCH_PREFIXES):
        return DEPENDENCIES
    match = _TITLE_PREFIX.match(pull_request.title)
    if match is None:
        return OTHER
    kind = match["type"].lower()
    scope = (match["scope"] or "").lower()
    if kind == "chore" and scope == "deps":
        return DEPENDENCIES
    if kind == "feat":
        return FEATURES
    if kind == "fix":
        return FIXES
    return OTHER


def render(pull_requests: list[PullRequest], repo: str, start: str, end: str) -> str:
    """Render the release notes Markdown."""
    grouped: dict[str, dict[str, list[PullRequest]]] = {}
    for pull_request in pull_requests:
        kind = type_of(pull_request)
        for section in sections_of(pull_request):
            grouped.setdefault(section, {}).setdefault(kind, []).append(pull_request)

    lines: list[str] = ["## What's Changed", ""]
    if not pull_requests:
        lines += ["No pull request was merged in this range.", ""]
    for section in SECTION_ORDER:
        if section not in grouped:
            continue
        lines += [f"### {section}", ""]
        for kind in TYPE_ORDER:
            entries = grouped[section].get(kind)
            if not entries:
                continue
            lines += [f"#### {kind}", ""]
            lines += [
                f"- {entry.title} ([#{entry.number}]"
                f"(https://github.com/{repo}/pull/{entry.number}))"
                for entry in entries
            ]
            lines.append("")
    lines.append(
        f"**Full Changelog**: https://github.com/{repo}/compare/{start}...{end}"
    )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Read ``git log`` output on stdin and print the release notes."""
    parser = argparse.ArgumentParser(
        description="Print GitHub release notes grouped by service, then by type."
    )
    parser.add_argument("--from", dest="start", required=True, help="start ref")
    parser.add_argument("--to", dest="end", required=True, help="end ref")
    parser.add_argument("--repo", required=True, help="GitHub <owner>/<repo>")
    args = parser.parse_args(argv)

    parsed = parse_log(sys.stdin.read())
    for number, head in parsed.release_prs:
        print(f"Left out release PR #{number} from {head}.", file=sys.stderr)
    if parsed.skipped_merges:
        print(
            f"Skipped {parsed.skipped_merges} merge(s) that are not pull requests.",
            file=sys.stderr,
        )
    sys.stdout.write(render(parsed.pull_requests, args.repo, args.start, args.end))
    return 0


if __name__ == "__main__":
    sys.exit(main())
