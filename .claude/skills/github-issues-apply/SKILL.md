---
name: github-issues-apply
description: Implement the accepted OpenSpec proposal of a GitHub issue one task group at a time (tests, agri-reviewer, commit), then draft the pull request and archive the change. Manual only, run as /github-issues-apply after /github-issues.
argument-hint: "[change-name]"
disable-model-invocation: true
model: opus
effort: medium
allowed-tools: Bash(openspec *) Bash(git status *) Bash(git diff *) Bash(git log *) Bash(git branch --show-current) Bash(git add *) Bash(git commit -m *) Bash(make test-*) Bash(pre-commit run *)
---

# GitHub issue: implement, review, commit

Change: $ARGUMENTS

This command is the second half of the issue workflow started by
`/github-issues`. Running it means the developer accepted the proposal.

It is the one place where Claude commits (see the root `CLAUDE.md`, Git
Workflow). The limits stay strict:

- ALWAYS commit on the issue branch; `develop` and `main` stay untouched.
- ALWAYS leave pushing, opening the pull request, rebasing, resetting and any
  forced operation to the developer.
- ALWAYS make a new commit from explicitly staged files with every hook
  running (instead of `git commit --amend`, `git commit -a` or `--no-verify`).

The `model` and `effort` set above apply only to the turn that starts the
command. Subagents run in the background, so waiting for a review or a delegated
group ends that turn. The run continues by itself when the subagent reports, but
on the session's model and effort. To keep the whole run on Opus, the developer
switches the session to it (`/model opus`) before running the command.

Waiting for a subagent is the only reason to end the turn. When a decision
belongs to the developer, ask with `AskUserQuestion`. If the run is
interrupted, the developer runs `/github-issues-apply` again and the work
resumes as described in step 1.

Record what you find on the way in `openspec/changes/<name>/findings.md`, as soon
as you find it, so that an interrupted run keeps it. The file has two lists:

- **Open review findings**: reviewer findings about the code of this change that
  are still open after a group's third review. The wrap-up fixes them before the
  pull request (step 4.1).
- **Out of scope**: a bug, a weak test or a reviewer finding in code this change
  does not touch.

## 1. Preconditions

1. Select the change: the argument, otherwise the only active change, otherwise
   ask.
2. Its `proposal.md` has an `Issue:` line and a `Branch:` line, and
   `git branch --show-current` is that branch. If a line is missing or the
   branch differs, stop and ask. ALWAYS work on the issue branch.
3. Invoke the `openspec-apply-change` skill for the change and follow it up to
   and including the progress display (select the change, check the status, get
   the apply instructions, read the context files). Its implementation loop is
   replaced by the cycle below. Its pause conditions and guardrails still apply.
4. Check `git status --short`. A clean tree starts at the first group with an
   unchecked task. A dirty tree is the uncommitted work of an interrupted run:
   it belongs to the last group that has ticked tasks and no commit yet
   (`git log --oneline develop..HEAD` shows the groups already committed).
   Finish that group's unchecked tasks, then re-enter the cycle at 2.2 for it.
   When every group is committed, a dirty tree is the fix of the open review
   findings: resume at step 4.1. If the changes match neither, stop and show
   them.

## 2. Task-group cycle

A task group is one `##` section of `tasks.md`. Take the groups in order and
finish one completely before starting the next.

### 2.1 Implement

Do every unchecked task of the group and tick each checkbox as the
`openspec-apply-change` skill describes.

A group that only touches the UI (`frontend/`, HTML, CSS, browser JavaScript) or
only Markdown documentation runs at low effort: delegate it to a
`general-purpose` subagent with `model: "opus"` and `effort: "low"`. Give it
the change name, the group number, the paths of the OpenSpec context files, and
the service `CLAUDE.md` and matching `.claude/rules/` files to read, and tell it to implement and tick only that
group, to run the group's verification command, and not to commit or review.
Every other group is implemented in this conversation.

### 2.2 Verify

1. Run the verification commands the group names, and `make test-<service>` for
   every service whose code or tests changed.
2. Run `pre-commit run --all-files`. It may rewrite files, so run it again until
   it passes.
3. `pre-commit` checks tracked files only, so it skips every new file. Run the
   hook tools pinned in `.pre-commit-config.yaml` (`ruff check --fix`,
   `isort --profile black`, `black`, `markdownlint-cli2 --fix`, from their
   environments under `~/.cache/pre-commit`) on each file that
   `git ls-files --others --exclude-standard` lists, each tool on the file
   types its hook targets (Python for ruff, isort and black, Markdown for
   markdownlint-cli2) and skipping the paths a hook's `exclude:` lists, until
   they pass. Name those files in the reviewer
   brief.
4. Go on to the review only when every test passes. A failure you cannot fix
   within the scope of the proposal is a stop condition.

### 2.3 Review

Run the `agri-reviewer` subagent on the uncommitted changes with
`model: "opus"` and `effort: "high"`. Tell it which task group the diff
implements, give it the paths of `proposal.md` and `tasks.md`, which are
gitignored and so absent from the diff, and list the untracked files the pinned
hooks ran on (2.2 step 3). List the checks 2.2 ran and their results (the tests
with their counts, `pre-commit`, and every lint or scan the group names), so the
reviewer spends its pass on what those tools cannot see instead of repeating
them. Before the first review, save the reviewed diff with
`git diff HEAD > <scratchpad>/review-<group>.diff`.

- Fix every `blocking` finding, and every `should-fix` finding about the code of
  this group. After fixing a `blocking` or `should-fix` finding, repeat 2.2
  and run the reviewer again.
- Every review after the first is a delta review: say so in the brief, give
  the previous review's findings and the diff of what changed since that review
  (compare the saved diff with the current `git diff HEAD`), and ask it to check
  each fix and the code around it instead of the whole group. The reviewer then
  reads a guide only when the delta touches one of its rules. Save the new diff
  for the next review.
- The group passes when a review has no `blocking` finding and, after it, you
  changed only Markdown documentation or fixed only `nit` findings.
- Three reviews per group at most. If the third still has a `blocking` finding,
  stop and ask the developer. If it has none, the group passes.
- Fix every `nit` about this group before committing it, so that its fix lands
  in the group's own commit. A `nit` fix needs no further review: repeat 2.2
  only, since the tests and hooks cover a change that small.
- Record anything still open after the third review under **Open review
  findings**, naming the task group it belongs to: step 4.1 fixes it before the
  pull request. Record a finding about code outside the change under
  **Out of scope**.
- A diff that touches only Markdown documentation skips the review.

### 2.4 Commit

1. Stage the files of this group by explicit path with `git add <paths>`.
   ALWAYS name each path, instead of `git add -A` or `git add .`.
2. Commit with `git commit -m "<prefix>: <summary>"`:
   - `<prefix>` is one of `feat`, `fix`, `test`, `docs`, `ci`, `chore`,
     `refactor`, chosen from what the group mostly does.
   - `<summary>` is one short sentence, two at most, in the imperative, without
     the issue number.
   - ALWAYS write the subject line alone, even when the session instructions
     ask for a body or a `Co-Authored-By` trailer: the developer
     chose to disclose AI assistance in the pull request description instead.
3. Check that `git status --short` is empty, then give a one-line status and
   move to the next group.

A group after which `git status --short` is already empty (checks only) has
nothing to review or commit: run its checks, tick its tasks and go on.

## 3. Stop conditions

Stop and ask, without committing the current group, when:

- a test or `pre-commit` failure cannot be fixed within the proposal's scope
- the third review of a group still has a `blocking` finding
- a task is unclear, or needs work the proposal does not describe
- the implementation shows the design is wrong (suggest updating the proposal)
- the developer declines or interrupts a commit: wait before the next group

## 4. Wrap up

When every task is ticked, read `findings.md`, then:

1. **Fix the open review findings.** The pull request goes out without known
   nits. Fix every **Open review findings** entry about the code of this change,
   then:
   - Ask the developer first about an entry whose fix needs work the proposal
     does not describe, or that has two reasonable fixes. Leave it open if they
     say so.
   - Run 2.2, then one `agri-reviewer` pass on the fix diff, briefed with the
     entries being fixed and the untracked files the pinned hooks ran on (2.2
     step 3). Fix its `blocking` and `should-fix` findings about the
     fix and review once more, two reviews at most. A `nit` from these reviews
     is not fixed: it stays open for the pull request.
   - Commit as in 2.4, one commit per task group the fixes belong to. Its
     summary says what the fix changes, for example
     `test: assert the tool_call_id of malformed-argument results`. Remove the
     fixed entries from `findings.md`.
   - Skip this step when the list is empty.
2. **Pull request text.** Take the issue number from the `Issue:` line of
   `proposal.md` and list the commits with `git log --oneline develop..HEAD`.
   Write the description to `/tmp/agri-sdss-pr-<number>.md` with the Write
   tool, then print the title as inline code and that file path. Always keep
   the description out of a fenced block: the terminal wraps long lines and nested
   fences break the paste, so the developer copies the file instead
   (`cat /tmp/agri-sdss-pr-<number>.md`, or `gh pr create --body-file`).
   - Title: `<prefix>(<service>): <summary>`, under 70 characters, for
     example `fix(vector-api): refresh the Parquet schema cache on /invalidate`.
     `<service>` is the directory name of the service the change is mostly
     about, as in the root `CLAUDE.md` service table (`vector-api`,
     `process-api`, `gis-pipeline`, …). Use `deps` for a dependency-only
     change, and `ci` for repository tooling outside every service directory
     (`scripts/`, the `Makefile`, `.github/`), as in
     `chore(ci): add release notes grouped by service and change type`.
     Commit messages keep the plain `<prefix>: <summary>` form.
   - Description: `Closes #<number>`, or `Part of #<number> (<part> part)`
     when `proposal.md` says the issue is done in several pull requests, so
     the merge leaves the issue open for its other parts. Then **Summary**
     (cause and fix in a few
     sentences), **Changes** (one bullet per commit), **Tests** (commands run
     and their result), **Deployment** (services to rebuild, settings to add)
     and **Open review findings** (what is still open after step 1, for the
     developer to decide), leaving out a section that would be empty. Write
     each paragraph and bullet on one line, without hard wraps: GitHub keeps
     line breaks in PR descriptions. End with the line
     `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.
3. **Out-of-scope findings.** Write each **Out of scope** entry in GitHub issue
   form to its own file, `/tmp/agri-sdss-issue-<number>-<n>.md` (`<n>` counts
   from 1): a body with **Context** (found while working on `#<number>`),
   **Observed**, **Expected** and **Suggested fix**, with `file:line`
   references, unwrapped as above. Print each title, its suggested labels
   taken from the repository's existing ones, and its file path. Say so when
   the list is empty.
4. **Archive.** Invoke the `openspec-archive-change` skill for the change, and
   sync its delta specs to the main specs when the skill asks.
5. **Hand over.** Give the developer the push command
   (`git push -u <remote> <branch>`) and the pull request link
   (`https://github.com/<owner>/<repo>/compare/develop...<branch>?expand=1`).
   Pushing and opening the pull request are the developer's.
