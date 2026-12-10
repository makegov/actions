#!/usr/bin/env python3
"""changelog_fold — fold changelog fragments into the changelog they belong to.

A PR adds `changelog.d/<branch>.md` (one `###` heading per section it touches, bullets under each) instead of editing `CHANGELOG.md`. The fold moves each fragment's bullets to the top of the matching subsection of `## [Unreleased]`, or of today's `## YYYY-MM-DD` section in a date-grouped changelog, then deletes the fragment. Every fragment is parsed before anything is written, so one bad fragment fails the run with the tree untouched.

Usage:
  changelog_fold.py [--root DIR=FILE ...] [--mode auto|unreleased|dated] [--date YYYY-MM-DD] [--diff] [--stage]
  changelog_fold.py --push [--branch main] [--max-attempts 3] ...   # CI: commit as the bot and push, re-folding on a non-fast-forward

A folder's README.md is never folded: it marks the folder as taking fragments (`is_fragment_mode`), because git drops the folder itself once the last fragment is gone.

Push mode authenticates with CHANGELOG_FOLD_TOKEN: a GitHub App's installation token when the action mints one, else the workflow's GITHUB_TOKEN; in GitHub Actions it refuses to push without one. A GITHUB_TOKEN push starts no other workflow, so a repo that needs the fold commit to trigger one (a docs build, say) gives the action App credentials.

Exit codes: 0 folded, or nothing to fold · 1 a fragment or changelog can't be folded (nothing written) · 2 usage, or a push in GitHub Actions without a token · 3 the push failed

Stdlib only, Python 3.10+: the changelog-fold and changelog-check actions run it under the runner's python3 with no install step. Reference: the changelog-fold section of this repo's README.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import difflib
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "CANONICAL",
    "README",
    "Fold",
    "FoldError",
    "Fragment",
    "Root",
    "apply",
    "canonical",
    "detect_mode",
    "discover_roots",
    "fold_dated",
    "fold_fragments",
    "fold_unreleased",
    "fragment_name",
    "fragment_paths",
    "is_file_at",
    "is_fragment_mode",
    "parse_fragment",
    "parse_root",
    "plan",
    "push_fold",
    "render_diff",
    "server_host",
]

# Every heading a fragment may use. A missing subsection is created where the changelog's own sections put it, and in this order when they say nothing.
CANONICAL: tuple[str, ...] = ("Added", "Changed", "Breaking", "Deprecated", "Removed", "Fixed", "Security", "Internal / Infra")
RANK = {name: i for i, name in enumerate(CANONICAL)}

DEFAULT_ROOTS: tuple[tuple[str, str], ...] = (("changelog.d", "CHANGELOG.md"), ("docs/changelog.d", "docs/CHANGELOG.md"))
README = "README.md"
DEFAULT_TIMEZONE = "America/New_York"
DEFAULT_BOT_NAME = "github-actions[bot]"
# The numeric prefix is the github-actions bot's user id, which links the commit to its account.
DEFAULT_BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"

_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$")
_UNRELEASED = re.compile(r"\[?unreleased\]?", re.IGNORECASE)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# A push git refused because the remote moved, as opposed to one a ruleset or a missing permission refused.
_NON_FAST_FORWARD = re.compile(r"non-fast-forward|fetch first|\[rejected\]|stale info|failed to update ref", re.IGNORECASE)


class FoldError(Exception):
    """Something can't be folded. `problems` is every reason, one line each, so a run reports them all at once."""

    def __init__(self, problems: list[str]):
        super().__init__("\n".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Root:
    """A fragment folder and the one changelog it folds into, both repo-relative."""

    dir: str
    changelog: str


@dataclass
class Fragment:
    path: str
    sections: list[tuple[str, list[str]]]  # (canonical heading, the section's lines), in the fragment's order


@dataclass
class Fold:
    root: Root
    fragments: list[Fragment]
    before: str
    after: str


@dataclass
class _Section:
    title: str
    first_line: int
    body: list[tuple[int, str]] = field(default_factory=list)


def canonical(title: str) -> str | None:
    """The canonical spelling of a subsection title (`internal/infra` → `Internal / Infra`), or None when it isn't one."""
    key = re.sub(r"\s*/\s*", " / ", " ".join(title.split())).casefold()
    return next((name for name in CANONICAL if name.casefold() == key), None)


def fragment_name(branch: str) -> str:
    """The fragment file a branch writes: its name with every `/` turned into `-`."""
    return branch.replace("/", "-") + ".md"


def is_fragment_mode(repo: Path, root: Root, *, ref: str | None = None) -> bool:
    """Whether `root` takes fragments: git tracks `<root.dir>/README.md` and it is on disk, or with `ref`, that commit carries it.

    The README is the marker, not the folder. Git doesn't track an empty folder, so once the fold deletes the last fragment the folder itself is gone; the README never is. Tracked, not merely present, so a stray local copy can't switch a repo that main hasn't.
    """
    rel = f"{root.dir}/{README}"
    if ref is not None:
        return is_file_at(repo, ref, rel)
    tracked = subprocess.run(["git", "-C", str(repo), "ls-files", "--error-unmatch", "--", rel], capture_output=True, check=False).returncode == 0
    return tracked and (repo / rel).is_file()


def is_file_at(repo: Path, ref: str, rel: str) -> bool:
    """Whether commit `ref` carries `rel` as a file; False for a folder, a missing path, or a ref git can't resolve."""
    proc = subprocess.run(["git", "-C", str(repo), "cat-file", "-t", f"{ref}:{rel}"], capture_output=True, text=True, check=False)
    return proc.returncode == 0 and proc.stdout.strip() == "blob"


# --- fragments ---------------------------------------------------------------


def parse_fragment(text: str, path: str) -> Fragment:
    """Parse and validate one fragment. Raises FoldError naming every problem with its line number."""
    problems: list[str] = []
    sections: list[_Section] = []
    in_comment = False
    for n, line in enumerate(text.replace("\r\n", "\n").split("\n"), 1):
        stripped = line.strip()
        if in_comment:
            in_comment = "-->" not in line
            continue
        if stripped.startswith("<!--"):
            in_comment = "-->" not in stripped[4:]
            continue
        heading = _HEADING.match(line)
        if heading:
            level, title = len(heading.group(1)), heading.group(2)
            name = canonical(title)
            if level != 3:
                problems.append(f"{path}:{n}: `{line.strip()}` — sections are `###` headings")
            elif name is None:
                problems.append(f"{path}:{n}: unknown section `### {title}` — use one of: {', '.join(CANONICAL)}")
            elif any(s.title == name for s in sections):
                problems.append(f"{path}:{n}: `### {name}` appears twice — put all its bullets under one heading")
            sections.append(_Section(name or title, n))
            continue
        if not sections:
            if stripped:
                problems.append(f"{path}:{n}: text before the first `###` heading")
            continue
        sections[-1].body.append((n, line))
    if in_comment:
        problems.append(f"{path}: an `<!--` comment is never closed")
    if not sections and not problems:
        problems.append(f"{path}: no `###` sections — add one, e.g. `### Fixed`, with a `- ` bullet under it")
    parsed = [(s.title, _section_lines(s, path, problems)) for s in sections]
    if problems:
        raise FoldError(problems)
    return Fragment(path, parsed)


def _section_lines(section: _Section, path: str, problems: list[str]) -> list[str]:
    """A section's bullets with their continuation lines, blank lines between bullets dropped so the fold lands one bullet per line."""
    body = list(section.body)
    while body and not body[0][1].strip():
        body.pop(0)
    while body and not body[-1][1].strip():
        body.pop()
    if not body:
        problems.append(f"{path}:{section.first_line}: `### {section.title}` has no bullets")
        return []
    out: list[str] = []
    for i, (n, line) in enumerate(body):
        if not line.strip():
            following = next(text for _, text in body[i + 1 :] if text.strip())
            if following[0] in " \t":
                out.append(line)  # a blank inside a bullet's indented continuation (a code block, say) belongs to it
            continue
        if line.startswith("- ") or line.rstrip() == "-":
            if not line[1:].strip():
                problems.append(f"{path}:{n}: empty bullet")
            out.append(line)
        elif line[0] in " \t" and out:
            out.append(line)
        elif line.startswith(("* ", "+ ")):
            problems.append(f"{path}:{n}: bullets start with `- `, not `{line[0]} `")
        else:
            problems.append(f"{path}:{n}: expected a `- ` bullet or an indented continuation of one, got `{line.strip()[:60]}`")
    return out


def fragment_paths(repo: Path, root: Root) -> list[str]:
    """The fragments waiting in a root: its `*.md` files other than README.md, repo-relative."""
    folder = repo / root.dir
    if not folder.is_dir():
        return []
    return sorted(f"{root.dir}/{p.name}" for p in folder.glob("*.md") if p.is_file() and p.name != README)


def add_order(repo: Path, paths: list[str]) -> list[str]:
    """`paths` in the order they were added to the current branch, oldest first. A fragment git hasn't seen added (uncommitted, or past a shallow clone's edge) goes last, by name."""
    if not paths:
        return []
    dirs = sorted({p.rsplit("/", 1)[0] for p in paths})
    proc = subprocess.run(["git", "-C", str(repo), "log", "--first-parent", "--no-renames", "--diff-filter=A", "--name-only", "--format=%x00", "--", *dirs], capture_output=True, text=True, check=False)
    added_at: dict[str, int] = {}
    if proc.returncode == 0:
        # Newest commit first, so the first sighting of a path is its latest add (a reused branch name adds the same path twice).
        for commit, chunk in enumerate(proc.stdout.split("\x00")):
            for name in chunk.split("\n"):
                if name.strip():
                    added_at.setdefault(name.strip(), commit)
    seen = sorted((p for p in paths if p in added_at), key=lambda p: (-added_at[p], p))
    return seen + sorted(p for p in paths if p not in added_at)


# --- changelog text ----------------------------------------------------------


def _headings(lines: list[str], start: int = 0, end: int | None = None) -> Iterator[tuple[int, int, str]]:
    """(index, level, title) of each ATX heading in `lines[start:end]`, skipping fenced code."""
    fence: str | None = None
    stop = len(lines) if end is None else end
    for i in range(start, stop):
        body = lines[i].lstrip()
        if body.startswith(("```", "~~~")):
            mark = body[:3]
            fence = mark if fence is None else (None if mark == fence else fence)
            continue
        if fence is not None:
            continue
        m = _HEADING.match(lines[i])
        if m:
            yield i, len(m.group(1)), m.group(2)


def _next_heading(lines: list[str], after: int, end: int, max_level: int) -> int:
    return next((i for i, level, _ in _headings(lines, after + 1, end) if level <= max_level), end)


def _runs(lines: list[str]) -> Iterator[list[str]]:
    """Every run of canonical subsection titles in the file. A run ends at a `##` heading or where a title repeats."""
    run: list[str] = []
    for _, level, title in _headings(lines):
        if level <= 2:
            if run:
                yield run
            run = []
            continue
        name = canonical(title) if level == 3 else None
        if name is None:
            continue
        if name in run:
            yield run
            run = []
        run.append(name)
    if run:
        yield run


def house_order(text: str) -> dict[tuple[str, str], int]:
    """How often the changelog puts one subsection before another, as `{(a, b): count}` over every run in the file."""
    lines, _, _ = _split(text)
    votes: dict[tuple[str, str], int] = {}
    for run in _runs(lines):
        for i, a in enumerate(run):
            for b in run[i + 1 :]:
                votes[(a, b)] = votes.get((a, b), 0) + 1
    return votes


def goes_before(name: str, other: str, votes: dict[tuple[str, str], int]) -> bool:
    """Whether a new `name` subsection belongs above `other`: by the changelog's own habit, else by CANONICAL."""
    lean = votes.get((name, other), 0) - votes.get((other, name), 0)
    return lean > 0 if lean else RANK[name] < RANK[other]


def _first_run(lines: list[str], start: int, end: int) -> list[tuple[int, str | None]]:
    """The section's leading run of subsections: everything before a canonical title repeats.

    Some changelogs stack older batches of `### Added`/`### Changed`/… under one Unreleased heading, so the first occurrence of a title isn't always the newest batch; a title the first batch lacks is created in that batch rather than appended to an old one.
    """
    run: list[tuple[int, str | None]] = []
    seen: set[str] = set()
    for i, level, title in _headings(lines, start + 1, end):
        if level != 3:
            continue
        name = canonical(title)
        if name is not None and name in seen:
            break
        if name is not None:
            seen.add(name)
        run.append((i, name))
    return run


def _insert_at_top(lines: list[str], heading: int, end: int, bullets: list[str]) -> None:
    sub_end = _next_heading(lines, heading, end, 3)
    first = heading + 1
    while first < sub_end and not lines[first].strip():
        first += 1
    if first < sub_end:
        lines[first:first] = bullets
        return
    # An empty placeholder: one blank line either side of the bullets, whatever spacing it had.
    lines[heading + 1 : sub_end] = ["", *bullets] + ([""] if sub_end < len(lines) else [])


def _create(lines: list[str], at: int, name: str, bullets: list[str]) -> None:
    block = [f"### {name}", "", *bullets]
    if at < len(lines):
        block.append("")
    if at > 0 and lines[at - 1].strip():
        block.insert(0, "")
    lines[at:at] = block


def _fold_into(lines: list[str], start: int, fragments: list[Fragment], votes: dict[tuple[str, str], int]) -> None:
    """Fold fragments, oldest first, into the `##` section whose heading is `lines[start]`. Each lands at the top of its subsection, so the newest ends up first."""
    for fragment in fragments:
        for name, bullets in fragment.sections:
            end = _next_heading(lines, start, len(lines), 2)
            run = _first_run(lines, start, end)
            target = next((i for i, n in run if n == name), None)
            if target is not None:
                _insert_at_top(lines, target, end, bullets)
                continue
            later = next((i for i, n in run if n is not None and goes_before(name, n, votes)), None)
            if later is None:
                later = _next_heading(lines, run[-1][0], end, 3) if run else end
            _create(lines, later, name, bullets)


def _split(text: str) -> tuple[list[str], str, bool]:
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    trailing = bool(lines) and lines[-1] == ""
    if trailing:
        lines.pop()
    return lines, newline, trailing


def _join(lines: list[str], newline: str, trailing: bool) -> str:
    return newline.join(lines) + (newline if trailing else "")


def detect_mode(text: str) -> str:
    """`dated` when the changelog has a `## YYYY-MM-DD` section, else `unreleased`."""
    lines, _, _ = _split(text)
    return "dated" if any(level == 2 and _DATE.fullmatch(title) for _, level, title in _headings(lines)) else "unreleased"


def fold_unreleased(text: str, fragments: list[Fragment], changelog: str = "CHANGELOG.md") -> str:
    """`text` with the fragments folded under `## [Unreleased]` (or the bare `## Unreleased`)."""
    lines, newline, trailing = _split(text)
    found = [i for i, level, title in _headings(lines) if level == 2 and _UNRELEASED.fullmatch(title)]
    if not found:
        raise FoldError([f"{changelog}: no `## [Unreleased]` or `## Unreleased` heading to fold into"])
    if len(found) > 1:
        raise FoldError([f"{changelog}: {len(found)} Unreleased headings (lines {', '.join(str(i + 1) for i in found)}); keep exactly one"])
    _fold_into(lines, found[0], fragments, house_order(text))
    return _join(lines, newline, trailing)


def fold_dated(text: str, fragments: list[Fragment], today: str) -> str:
    """`text` with the fragments folded under `## <today>`, opened above the newest date section when today has none yet."""
    lines, newline, trailing = _split(text)
    level2 = [(i, title) for i, level, title in _headings(lines) if level == 2]
    dated = [(i, title) for i, title in level2 if _DATE.fullmatch(title)]
    if dated and dated[0][1] == today:
        start = dated[0][0]
    else:
        if dated:
            at = dated[0][0]
        else:
            # No date section yet: after an Unreleased section if there is one, else before the first `##`, else at the end.
            unreleased = next((i for i, title in level2 if _UNRELEASED.fullmatch(title)), None)
            at = _next_heading(lines, unreleased, len(lines), 2) if unreleased is not None else (level2[0][0] if level2 else len(lines))
        block = [f"## {today}"] + ([""] if at < len(lines) else [])
        lead = 1 if at > 0 and lines[at - 1].strip() else 0
        lines[at:at] = [""] * lead + block
        start = at + lead
    _fold_into(lines, start, fragments, house_order(text))
    return _join(lines, newline, trailing)


# --- planning + applying -----------------------------------------------------


def discover_roots(repo: Path, *, ref: str | None = None) -> list[Root]:
    """The default roots whose changelog exists, on disk or with `ref` in that commit, else just `changelog.d` → `CHANGELOG.md`."""
    roots = [Root(d, f) for d, f in DEFAULT_ROOTS if (is_file_at(repo, ref, f) if ref is not None else (repo / f).is_file())]
    return roots or [Root(*DEFAULT_ROOTS[0])]


def parse_root(spec: str) -> Root:
    folder, sep, changelog = spec.partition("=")
    if not sep or not folder.strip() or not changelog.strip():
        raise argparse.ArgumentTypeError(f"--root takes DIR=FILE, e.g. changelog.d=CHANGELOG.md (got {spec!r})")
    return Root(folder.strip().strip("/"), changelog.strip())


def today_in(timezone: str) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        return dt.datetime.now(ZoneInfo(timezone)).date().isoformat()
    except (ZoneInfoNotFoundError, ValueError):
        print(f"unknown timezone {timezone!r}; using UTC", file=sys.stderr)
        return dt.datetime.now(dt.timezone.utc).date().isoformat()


def plan(repo: Path, roots: list[Root], *, mode: str = "auto", today: str | None = None) -> list[Fold]:
    """Every fold the roots need, computed in memory. Raises FoldError listing every problem before anything is written."""
    problems: list[str] = []
    folds: list[Fold] = []
    for root in roots:
        paths = fragment_paths(repo, root)
        if not paths:
            continue
        fragments: list[Fragment] = []
        for rel in add_order(repo, paths):
            try:
                fragments.append(parse_fragment((repo / rel).read_text(encoding="utf-8"), rel))
            except FoldError as e:
                problems.extend(e.problems)
            except (OSError, UnicodeDecodeError) as e:
                problems.append(f"{rel}: can't read it ({e})")
        target = repo / root.changelog
        if not target.is_file():
            problems.append(f"{root.changelog}: missing, so {len(paths)} fragment(s) in {root.dir}/ have nowhere to go")
            continue
        if problems:
            continue
        before = target.read_text(encoding="utf-8")
        chosen = detect_mode(before) if mode == "auto" else mode
        try:
            after = fold_dated(before, fragments, today or today_in(DEFAULT_TIMEZONE)) if chosen == "dated" else fold_unreleased(before, fragments, root.changelog)
        except FoldError as e:
            problems.extend(e.problems)
            continue
        folds.append(Fold(root, fragments, before, after))
    if problems:
        raise FoldError(problems)
    return folds


def apply(repo: Path, folds: list[Fold], *, stage: bool = False) -> None:
    """Write each changelog, then delete its fragments. With `stage`, the changelog is `git add`ed and the fragments `git rm`ed."""
    for fold in folds:
        target = repo / fold.root.changelog
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(fold.after)
        os.replace(tmp, target)
    for fold in folds:
        paths = [f.path for f in fold.fragments]
        if stage:
            _git(repo, "add", "--", fold.root.changelog)
            _git(repo, "rm", "-q", "--cached", "--ignore-unmatch", "--", *paths)
        for rel in paths:
            (repo / rel).unlink(missing_ok=True)


def fold_fragments(repo: Path, roots: list[Root] | None = None, *, mode: str = "auto", today: str | None = None, stage: bool = False) -> list[str]:
    """Plan and apply in one call, for a caller such as a release script that folds before it bumps. Returns the folded paths; [] when no root has a fragment. Raises FoldError with nothing written."""
    folds = plan(repo, roots or discover_roots(repo), mode=mode, today=today or today_in(DEFAULT_TIMEZONE))
    apply(repo, folds, stage=stage)
    return folded_paths(folds)


def render_diff(folds: list[Fold]) -> str:
    out: list[str] = []
    for fold in folds:
        out.extend(difflib.unified_diff(fold.before.splitlines(keepends=True), fold.after.splitlines(keepends=True), f"a/{fold.root.changelog}", f"b/{fold.root.changelog}"))
        out.extend(f"deleted: {f.path}\n" for f in fold.fragments)
    return "".join(out)


def folded_paths(folds: list[Fold]) -> list[str]:
    return [f.path for fold in folds for f in fold.fragments]


# --- push (CI) ---------------------------------------------------------------


def _git(repo: Path, *args: str, env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False, env=env)
    if check and proc.returncode != 0:
        raise FoldError([f"git {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()}"])
    return proc


def server_host() -> str:
    """The GitHub host git talks to: github.com, or a GitHub Enterprise Server's host from GITHUB_SERVER_URL."""
    url = os.environ.get("GITHUB_SERVER_URL") or "https://github.com"
    return url.split("://", 1)[-1].rstrip("/") or "github.com"


def auth_env(token: str | None, host: str | None = None) -> dict[str, str]:
    """The environment that makes git authenticate as `token`: actions/checkout's own extraheader mechanism, with the checkout's persisted header reset first so the push is made as `token`, not whatever the checkout persisted."""
    env = dict(os.environ)
    if not token:
        return env
    host = host or server_host()
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    key = f"http.https://{host}/.extraheader"
    # Appended after any GIT_CONFIG_* pairs already in the environment, never replacing them.
    n = int(env.get("GIT_CONFIG_COUNT") or 0)
    env.update({f"GIT_CONFIG_KEY_{n}": key, f"GIT_CONFIG_VALUE_{n}": "", f"GIT_CONFIG_KEY_{n + 1}": key, f"GIT_CONFIG_VALUE_{n + 1}": f"AUTHORIZATION: basic {basic}", "GIT_CONFIG_COUNT": str(n + 2)})
    return env


def commit_message(paths: list[str]) -> str:
    subject = f"docs(changelog): fold {paths[0]}" if len(paths) == 1 else f"docs(changelog): fold {len(paths)} fragments"
    return subject + "\n\n" + "\n".join(f"- {p}" for p in paths) + "\n"


def push_fold(
    repo: Path,
    roots: list[Root],
    *,
    branch: str,
    token: str | None,
    mode: str = "auto",
    today: str | None = None,
    max_attempts: int = 3,
    bot_name: str = DEFAULT_BOT_NAME,
    bot_email: str = DEFAULT_BOT_EMAIL,
    remote: str = "origin",
    log: Callable[[str], None] = print,
    before_push: Callable[[int], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    """Fold whatever is on `remote/branch`, commit it as the bot, and push. A push the remote refuses as non-fast-forward is retried from a fresh fetch. Returns the folded fragment paths ([] when there was nothing to fold).

    Owns the checkout: each attempt hard-resets to the remote branch, so it refuses a dirty tree rather than discard someone's changes.
    """
    if _git(repo, "status", "--porcelain").stdout.strip():
        raise FoldError(["the checkout has uncommitted changes; push mode resets it to the remote branch each attempt, so it only runs in a clean checkout"])
    env = auth_env(token)
    commit_env = {**env, "GIT_AUTHOR_NAME": bot_name, "GIT_AUTHOR_EMAIL": bot_email, "GIT_COMMITTER_NAME": bot_name, "GIT_COMMITTER_EMAIL": bot_email}
    last_error = ""
    for attempt in range(1, max_attempts + 1):
        _git(repo, "fetch", "--no-tags", remote, branch, env=env)
        _git(repo, "reset", "-q", "--hard", "FETCH_HEAD")
        folds = plan(repo, roots, mode=mode, today=today)
        paths = folded_paths(folds)
        if not paths:
            log(f"nothing to fold on {branch}")
            return []
        apply(repo, folds, stage=True)
        _git(repo, "commit", "-q", "--no-verify", "-m", commit_message(paths), env=commit_env)
        if before_push is not None:
            before_push(attempt)
        proc = _git(repo, "push", remote, f"HEAD:refs/heads/{branch}", env=env, check=False)
        if proc.returncode == 0:
            log(f"folded {len(paths)} fragment(s) into {', '.join(sorted({f.root.changelog for f in folds}))} and pushed to {branch}")
            return paths
        last_error = (proc.stderr or proc.stdout).strip()
        if not _NON_FAST_FORWARD.search(last_error):
            raise FoldError([f"push to {branch} refused: {last_error}"])
        log(f"attempt {attempt}/{max_attempts}: {branch} moved under the fold; re-fetching and folding again")
        if attempt < max_attempts:
            sleep(2 * attempt)
    raise FoldError([f"push to {branch} still non-fast-forward after {max_attempts} attempts: {last_error}"])


def _current_branch(repo: Path) -> str:
    return _git(repo, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()


# --- CLI ---------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="changelog_fold.py", description="Fold changelog.d/ fragments into their changelog.")
    p.add_argument("--repo", type=Path, default=Path.cwd(), help="Repo root (default: cwd).")
    p.add_argument("--root", dest="roots", action="append", type=parse_root, metavar="DIR=FILE", help="A fragment folder and its changelog; repeatable. Default: changelog.d=CHANGELOG.md, plus docs/changelog.d=docs/CHANGELOG.md when docs/CHANGELOG.md exists.")
    p.add_argument("--mode", choices=("auto", "unreleased", "dated"), default="auto", help="auto: dated when the changelog has `## YYYY-MM-DD` sections.")
    p.add_argument("--date", help="The date section to fold into in dated mode (default: today in --timezone).")
    p.add_argument("--timezone", default=DEFAULT_TIMEZONE, help=f"Timezone for today's date (default {DEFAULT_TIMEZONE}).")
    p.add_argument("--diff", action="store_true", help="Print the fold as a diff and write nothing.")
    p.add_argument("--stage", action="store_true", help="git add the changelog and git rm the fragments.")
    p.add_argument("--push", action="store_true", help="CI: fold the remote branch, commit as the bot, push (token from CHANGELOG_FOLD_TOKEN, else the checkout's own credentials).")
    p.add_argument("--branch", default=None, help="Branch to fold and push (default: GITHUB_REF_NAME, else the current branch).")
    p.add_argument("--max-attempts", type=int, default=3, help="Push attempts before giving up (default 3).")
    p.add_argument("--bot-name", default=os.environ.get("CHANGELOG_FOLD_BOT_NAME") or DEFAULT_BOT_NAME)
    p.add_argument("--bot-email", default=os.environ.get("CHANGELOG_FOLD_BOT_EMAIL") or DEFAULT_BOT_EMAIL)
    return p


def _write_outputs(paths: list[str]) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"folded={len(paths)}\nfragments={' '.join(paths)}\n")


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.date and not _DATE.fullmatch(args.date):
        print(f"--date takes YYYY-MM-DD (got {args.date!r})", file=sys.stderr)
        return 2
    repo = args.repo.resolve()
    roots = args.roots or discover_roots(repo)
    today = args.date or today_in(args.timezone)
    try:
        if args.push:
            token = os.environ.get("CHANGELOG_FOLD_TOKEN")
            if os.environ.get("GITHUB_ACTIONS") == "true":
                # The checkout's persisted credentials would push anyway, as whoever checked out, so an empty token is refused rather than silently replaced.
                if not token:
                    print("::error::--push needs a token in CHANGELOG_FOLD_TOKEN: the action's github-token, or an App's", file=sys.stderr)
                    return 2
                if os.environ.get("CHANGELOG_FOLD_APP") != "true":
                    print("::notice::pushing the fold with GITHUB_TOKEN, so the fold commit starts no other workflow; give the action app-client-id and app-private-key if one must run")
            branch = args.branch or os.environ.get("GITHUB_REF_NAME") or _current_branch(repo)
            paths = push_fold(repo, roots, branch=branch, token=token, mode=args.mode, today=today, max_attempts=max(1, args.max_attempts), bot_name=args.bot_name, bot_email=args.bot_email)
            _write_outputs(paths)
            return 0
        folds = plan(repo, roots, mode=args.mode, today=today)
    except FoldError as e:
        for problem in e.problems:
            print(f"::error::{problem}" if os.environ.get("GITHUB_ACTIONS") else f"✗ {problem}", file=sys.stderr)
        return 3 if args.push and any(p.startswith("push to") for p in e.problems) else 1
    paths = folded_paths(folds)
    if args.diff:
        sys.stdout.write(render_diff(folds) or "nothing to fold\n")
        return 0
    if not paths:
        print("nothing to fold")
        _write_outputs([])
        return 0
    apply(repo, folds, stage=args.stage)
    _write_outputs(paths)
    for fold in folds:
        print(f"folded {len(fold.fragments)} fragment(s) into {fold.root.changelog}: {', '.join(f.path for f in fold.fragments)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
