#!/usr/bin/env python3
"""changelog_check — the PR gate for changelog fragments.

A PR whose non-exempt files changed must carry `changelog.d/<branch>.md` (or the sibling folder of another changelog, such as `docs/changelog.d/` for `docs/CHANGELOG.md`). A folder takes fragments only while git tracks its README.md (`is_fragment_mode`). A repo with no such README hasn't switched and gets the old check (source changes need a changelog edit); a repo where only some folders have one fails as half-switched, and so does a PR that deletes one. In a switched repo the check also refuses a PR that edits a changelog file directly unless its author is on the bot allowlist or it carries the correction label (`changelog: correction` by default; a correction still needs the branch's fragment when source changed), a fragment not named after the branch, a fragment name that already exists on the base branch, and a fragment the fold couldn't fold. Draft PRs pass untested, with draft status read from the live PR, never from the event payload: the payload's copy can be stale and has skipped the check on a head that merged.

Usage:
  changelog_check.py --ci                     # inside the changelog-check action (env below)
  changelog_check.py [--base origin/main]     # locally: this branch, committed and uncommitted work
  changelog_check.py --correction             # locally, as if the PR carries the correction label

CI environment: GITHUB_REPOSITORY, GITHUB_EVENT_PATH, GITHUB_TOKEN, GITHUB_API_URL, CHANGELOG_BASE_REF, CHANGELOG_EXEMPT_PATHS, CHANGELOG_BOT_ALLOWLIST, CHANGELOG_EXEMPT_AUTHORS, CHANGELOG_ROOTS, CHANGELOG_CORRECTION_LABEL.

Exit codes: 0 pass (or skipped as a draft) · 1 the check failed · 2 usage, no token, or the PR couldn't be read

Stdlib only, Python 3.10+, like the fold. Reference: the changelog-check section of this repo's README.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from changelog_fold import README, FoldError, Root, discover_roots, fragment_name, is_fragment_mode, parse_fragment, parse_root

# Today's template exemptions, unchanged: meta and docs files never need an entry. Fragment folders and the changelogs themselves are always exempt on top of this.
DEFAULT_EXEMPT = r"^(\.github/|\.claude/|docs/|README\.md$|CHANGELOG\.md$|\.gitignore$|vendor/|uv\.lock$)"
DEFAULT_CORRECTION_LABEL = "changelog: correction"


@dataclass(frozen=True)
class Change:
    status: str  # git's A/M/D letter
    path: str


@dataclass
class Verdict:
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _split_list(raw: str | None) -> list[str]:
    return [item for item in re.split(r"[\s,]+", raw or "") if item]


def _login(name: str) -> str:
    """`app/foo`, `foo[bot]`, and `foo` are one identity."""
    name = name.strip().casefold()
    name = name.removeprefix("app/")
    return name.removesuffix("[bot]")


def in_root(path: str, roots: list[Root]) -> Root | None:
    return next((r for r in roots if path.startswith(r.dir + "/")), None)


def requires_entry(paths: list[str], exempt: re.Pattern[str], roots: list[Root]) -> list[str]:
    """The changed paths that need a changelog entry: not exempt, not in a fragment folder, not a changelog."""
    changelogs = {r.changelog for r in roots}
    return [p for p in paths if not exempt.search(p) and in_root(p, roots) is None and p not in changelogs]


def direct_edits(paths: list[str], roots: list[Root]) -> list[str]:
    changelogs = {r.changelog for r in roots}
    return [p for p in paths if p in changelogs]


def evaluate(
    changes: list[Change],
    *,
    branch: str | None,
    roots: list[Root],
    exempt: re.Pattern[str],
    author: str | None = None,
    bot_allowlist: Sequence[str] = (),
    exempt_authors: Sequence[str] = (),
    fragment_mode: Callable[[Root], bool] = lambda _r: True,
    on_base: Callable[[str], bool] = lambda _p: False,
    read: Callable[[str], str | None] = lambda _p: None,
    base_name: str = "main",
    correction: bool = False,
    correction_label: str = DEFAULT_CORRECTION_LABEL,
) -> Verdict:
    """The check's verdict on a PR's changed files. Pure apart from the callables, so tests feed it directly.

    The repo's mode comes from `fragment_mode` (CI answers it with `is_fragment_mode`). No root switched: the repo hasn't moved to fragments, so it gets the old check, where a changelog edit is the entry; a fresh install of the template lands here. Every root switched: fragments only. Some switched and some not: half-switched, and every PR fails until it's fixed. Deleting a fragment folder's README fails too, since that is how a switched repo would flip back unnoticed. `branch=None` skips everything that needs the branch (the name, the base-branch collision, and the fragment's content), for a caller that only wants to know whether an entry is there. `correction` (the PR carries `correction_label`) allows a direct changelog edit but never stands in for the entry.
    """
    v = Verdict()
    expected = fragment_name(branch) if branch is not None else "<branch>.md"
    allowed_bot = author is not None and _login(author) in {_login(b) for b in bot_allowlist}
    exempt_author = author is not None and _login(author) in {_login(a) for a in exempt_authors}
    paths = [c.path for c in changes]
    for change in changes:
        root = in_root(change.path, roots)
        if root is not None and change.status == "D" and change.path == f"{root.dir}/{README}":
            v.errors.append(f"{change.path} is deleted. It marks {root.dir}/ as a fragment folder, so deleting it would quietly switch {root.changelog} back to direct edits. Keep it, or switch the repo back in a PR that also removes the changelog-check action.")
    switched = [r for r in roots if fragment_mode(r)]
    if not switched:
        return _unswitched(v, changes, roots, exempt, author, exempt_authors)
    for root in roots:
        if root not in switched:
            v.errors.append(f"{root.dir}/{README} isn't tracked while {', '.join(f'{r.dir}/{README}' for r in switched)} is, so this repo is half-switched. Add {root.dir}/{README} (makegov/actions' changelog.d/README.md is a template), or take {root.dir}={root.changelog} out of the action's `roots`.")

    edited = direct_edits(paths, roots)
    for path in edited:
        root = next(r for r in roots if r.changelog == path)
        if allowed_bot:
            v.notes.append(f"{path} is edited directly by {author}, which is on the bot allowlist")
        elif correction:
            v.notes.append(f"{path} is edited directly, which the `{correction_label}` label allows")
        else:
            v.errors.append(f"{path} is edited directly. Put the entry in {root.dir}/{expected} instead; the fold moves it into {path} when this PR merges. To correct a bullet already in {path}, label the PR `{correction_label}`.")

    fragments: list[str] = []
    for change in changes:
        root = in_root(change.path, roots)
        if root is None:
            continue
        rel = change.path[len(root.dir) + 1 :]
        if rel == README:
            continue
        if change.status == "D":
            v.notes.append(f"{change.path} is deleted, so its bullets never reach {root.changelog}")
            continue
        if "/" in rel or not rel.endswith(".md"):
            v.errors.append(f"{change.path}: fragments are `.md` files directly in {root.dir}/")
            continue
        fragments.append(change.path)
        if branch is None:
            continue
        if rel != expected:
            v.errors.append(f"{change.path} isn't named after this branch. Name it {root.dir}/{expected}.")
            continue
        if on_base(change.path):
            v.errors.append(f"{change.path} already exists on {base_name}: an earlier branch with the same name left a fragment the fold hasn't picked up. Push this work from a differently named branch.")
            continue
        text = read(change.path)
        if text is None:
            v.errors.append(f"{change.path}: can't read it")
            continue
        try:
            parse_fragment(text, change.path)
        except FoldError as e:
            v.errors.extend(e.problems)

    needing = requires_entry(paths, exempt, roots)
    has_entry = bool(fragments) or (allowed_bot and bool(edited))
    if needing and not has_entry:
        if exempt_author:
            v.notes.append(f"{author} is exempt from the changelog entry")
        else:
            where = " or ".join(f"{r.dir}/{expected}" for r in roots)
            sample = ", ".join(needing[:3]) + (f", and {len(needing) - 3} more" if len(needing) > 3 else "")
            v.errors.append(f"Source files changed ({sample}) but there's no changelog fragment. Add {where}: one `###` heading per section (Added, Changed, Fixed, …) with `- ` bullets.")
    return v


def _unswitched(v: Verdict, changes: list[Change], roots: list[Root], exempt: re.Pattern[str], author: str | None, exempt_authors: Sequence[str]) -> Verdict:
    """The check before fragments, as the old template's grep ran it: source changes need a changelog edit."""
    paths = [c.path for c in changes]
    for change in changes:
        root = in_root(change.path, roots)
        if root is not None and change.status != "D" and change.path != f"{root.dir}/{README}":
            v.errors.append(f"{change.path}: this repo hasn't switched to changelog fragments ({root.dir}/{README} isn't tracked), so nothing would fold it. Put the entry in {root.changelog} instead.")
    needing = requires_entry(paths, exempt, roots)
    if needing and not direct_edits(paths, roots):
        if author is not None and _login(author) in {_login(a) for a in exempt_authors}:
            v.notes.append(f"{author} is exempt from the changelog entry")
        else:
            sample = ", ".join(needing[:3]) + (f", and {len(needing) - 3} more" if len(needing) > 3 else "")
            v.errors.append(f"Source files changed ({sample}) but {' or '.join(r.changelog for r in roots)} isn't updated.")
    return v


# --- git + GitHub ------------------------------------------------------------


def _git(*args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


def parse_name_status(out: str) -> list[Change]:
    changes = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0]:
            changes.append(Change(parts[0][0], parts[-1]))
    return changes


def committed_changes(base: str) -> list[Change]:
    return parse_name_status(_git("diff", "--name-status", "--no-renames", f"{base}...HEAD"))


def worktree_changes(base: str) -> list[Change]:
    """Committed, uncommitted, and untracked changes against the merge base, for a local run before anything is pushed."""
    merge_base = _git("merge-base", base, "HEAD").strip()
    changes = {c.path: c for c in parse_name_status(_git("diff", "--name-status", "--no-renames", merge_base))}
    for path in _git("ls-files", "--others", "--exclude-standard").splitlines():
        changes.setdefault(path, Change("A", path))
    return sorted(changes.values(), key=lambda c: c.path)


def exists_at(ref: str) -> Callable[[str], bool]:
    def check(path: str) -> bool:
        return subprocess.run(["git", "cat-file", "-e", f"{ref}:{path}"], capture_output=True, check=False).returncode == 0

    return check


def read_worktree(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def fetch_pr(repo: str, number: int, token: str, api: str = "https://api.github.com") -> dict:
    """The PR as the REST API returns it. Refuses any `api` that isn't https, so the token can't go out over plain http or reach a `file:` or custom-scheme handler."""
    if not api.startswith("https://"):
        raise ValueError(f"refusing a non-https GitHub API URL: {api!r}")
    url = f"{api}/repos/{repo}/pulls/{number}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "makegov-actions-changelog-check"})  # noqa: S310 -- scheme checked above; ruff can't see the check
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 -- same request, https only
        return json.loads(resp.read())


# --- CLI ---------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="changelog_check.py", description="Check a branch's changelog fragment the way CI does.")
    p.add_argument("--ci", action="store_true", help="Run as the changelog-check action: read the PR from GitHub, diff against its base.")
    p.add_argument("--base", default=None, help="Base ref to diff against (default: origin/<default branch>, else origin/main).")
    p.add_argument("--branch", default=None, help="Branch the fragment is named after (default: the current branch).")
    p.add_argument("--root", dest="roots", action="append", type=parse_root, metavar="DIR=FILE", help="A fragment folder and its changelog; repeatable (default: discovered).")
    p.add_argument("--exempt-paths", default=None, help="Regex of paths that need no entry (default: the shipped template's list).")
    p.add_argument("--committed", action="store_true", help="Local run: only committed changes, exactly what CI sees.")
    p.add_argument("--correction", action="store_true", help=f"Local run: check as if the PR carries the `{DEFAULT_CORRECTION_LABEL}` label, which allows a direct changelog edit.")
    return p


def _default_base() -> str:
    head = _git("symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD", check=False).strip()
    return head or "origin/main"


def _report(v: Verdict, *, ci: bool) -> int:
    for note in v.notes:
        print(f"::notice::{note}" if ci else f"· {note}")
    for err in v.errors:
        print(f"::error::{err}" if ci else f"✗ {err}", file=sys.stderr)
    if v.ok:
        print("Changelog check passed.")
        return 0
    return 1


def has_label(pr: dict, label: str) -> bool:
    """Whether the live PR carries `label`; GitHub label names are case-insensitive."""
    want = label.strip().casefold()
    return any(isinstance(lab, dict) and str(lab.get("name", "")).strip().casefold() == want for lab in pr.get("labels") or [])


def run_ci(env: dict[str, str], *, fetch: Callable[[str, int, str, str], dict] = fetch_pr) -> int:
    try:
        event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text())
        number = int(event["pull_request"]["number"])
        repo = env["GITHUB_REPOSITORY"]
    except (KeyError, ValueError, OSError, TypeError) as e:
        print(f"::error::changelog check runs on pull_request events only ({e})", file=sys.stderr)
        return 2
    if not env.get("GITHUB_TOKEN"):
        print("::error::github-token is required: the check reads the PR's draft status and labels", file=sys.stderr)
        return 2
    try:
        pr = fetch(repo, number, env["GITHUB_TOKEN"], env.get("GITHUB_API_URL") or "https://api.github.com")
    except (urllib.error.URLError, ValueError, OSError) as e:
        print(f"::error::couldn't read PR #{number} to learn whether it's a draft: {e}", file=sys.stderr)
        return 2
    if pr.get("draft"):
        print(f"::notice::PR #{number} is a draft; the changelog check runs when it's marked ready.")
        return 0
    base_ref = env.get("CHANGELOG_BASE_REF") or pr["base"]["ref"]
    _git("fetch", "--no-tags", "origin", base_ref, check=False)
    base = f"origin/{base_ref}"
    roots = [parse_root(r) for r in _split_list(env.get("CHANGELOG_ROOTS"))] or discover_roots(Path.cwd())
    correction_label = (env.get("CHANGELOG_CORRECTION_LABEL") or "").strip() or DEFAULT_CORRECTION_LABEL
    try:
        changes = committed_changes(base)
    except RuntimeError as e:
        print(f"::error::couldn't diff against {base}; the checkout needs history (actions/checkout with fetch-depth: 0): {e}", file=sys.stderr)
        return 2
    verdict = evaluate(
        changes,
        branch=pr["head"]["ref"],
        roots=roots,
        exempt=re.compile(env.get("CHANGELOG_EXEMPT_PATHS") or DEFAULT_EXEMPT),
        author=(pr.get("user") or {}).get("login"),
        bot_allowlist=_split_list(env.get("CHANGELOG_BOT_ALLOWLIST")),
        exempt_authors=_split_list(env.get("CHANGELOG_EXEMPT_AUTHORS")),
        fragment_mode=lambda root: is_fragment_mode(Path.cwd(), root),
        on_base=exists_at(base),
        read=read_worktree,
        base_name=base_ref,
        correction=has_label(pr, correction_label),
        correction_label=correction_label,
    )
    return _report(verdict, ci=True)


def run_local(args: argparse.Namespace) -> int:
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False).stdout.strip()
    if not top:
        print("✗ not inside a git repository", file=sys.stderr)
        return 2
    os.chdir(top)  # git reports repo-relative paths; reading them and finding the README marker both need the root
    base = args.base or _default_base()
    branch = args.branch or _git("rev-parse", "--abbrev-ref", "HEAD").strip()
    if branch == "HEAD":
        print("✗ detached HEAD: pass --branch so the check knows the fragment's name", file=sys.stderr)
        return 2
    try:
        changes = committed_changes(base) if args.committed else worktree_changes(base)
    except RuntimeError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 2
    roots = args.roots or discover_roots(Path.cwd())
    verdict = evaluate(changes, branch=branch, roots=roots, exempt=re.compile(args.exempt_paths or DEFAULT_EXEMPT), fragment_mode=lambda root: is_fragment_mode(Path.cwd(), root), on_base=exists_at(base), read=read_worktree, base_name=base, correction=args.correction)
    if not changes:
        verdict.notes.append(f"no changes against {base}")
    return _report(verdict, ci=False)


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.ci:
        return run_ci(dict(os.environ))
    return run_local(args)


if __name__ == "__main__":
    sys.exit(main())
