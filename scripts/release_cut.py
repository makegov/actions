#!/usr/bin/env python3
"""release_cut — commit, tag, push, and publish a release, or commit a fold that releases nothing.

Usage:
  release_cut.py --release true --version 1.5.0 [--changelog CHANGELOG.md] [--heading "## [{version}] - {date}"] [--tag-prefix v] [--dispatch "publish.yml"] [--dispatch-main "docs-dispatch.yml"]
  release_cut.py --release false [--dispatch-main "docs-dispatch.yml"]

`--release true` graduates `## [Unreleased]` into the new heading (empty subsections dropped, a fresh empty `## [Unreleased]` kept), stages every tracked change, commits `chore(release): <tag> [skip ci]` as github-actions[bot], tags it, pushes the branch and the tag in one atomic push, creates the GitHub Release with the section as its notes, then runs each `--dispatch` workflow at the tag and each `--dispatch-main` workflow on the branch. It refuses, writing nothing, when GH_TOKEN is empty, `[Unreleased]` has no bullets, the heading or the tag already exists, or the checkout is shallow.

`--release false` commits whatever tracked change the working tree holds (a fold) as `docs(changelog): fold fragments [skip ci]`, pushes it, and runs `--dispatch-main` when it committed something.

Once the tag is pushed there is no going back, so every later step runs even when an earlier one fails, and the run fails at the end naming each.

Environment: GH_TOKEN (pushes, the release, the dispatches), GITHUB_REPOSITORY, GITHUB_SERVER_URL, GITHUB_EVENT_PATH (the default branch), GITHUB_OUTPUT, GITHUB_STEP_SUMMARY.
Outputs: tag (empty when not releasing), committed (true/false).

Exit codes: 0 done · 1 refused before anything was written, or a step after the push failed · 2 usage, or no GH_TOKEN (nothing written) · 3 the push failed

Stdlib only, Python 3.10+. Reference: the release-cut section of this repo's README.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from changelog_fold import _UNRELEASED, _headings, _join, _split, auth_env, server_host  # noqa: E402

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
DEFAULT_HEADING = "## [{version}] - {date}"
DEFAULT_TIMEZONE = "America/New_York"

_SEMVER = re.compile(r"\d+\.\d+\.\d+")
_COMMENT = re.compile(r"<!--.*?(-->|\Z)", re.DOTALL)
_BULLET = re.compile(r"^[ \t]*[-*+][ \t]+\S", re.MULTILINE)


class CutError(Exception):
    pass


@dataclass
class Graduation:
    text: str
    notes: str


# --- the changelog -----------------------------------------------------------


def render_heading(template: str, version: str, tag: str, date: str) -> str:
    if not template.startswith("## "):
        raise CutError(f"heading {template!r} must be a `## ` heading, the level `## [Unreleased]` is")
    if "{version}" not in template and "{tag}" not in template:
        raise CutError(f"heading {template!r} names neither {{version}} nor {{tag}}, so every release would get the same heading")
    return template.replace("{version}", version).replace("{tag}", tag).replace("{date}", date)


def _heading_pattern(template: str, version: str, tag: str) -> re.Pattern[str]:
    """The heading for this version on any date, so a release already cut on another day is still caught."""
    parts = re.split(r"(\{version\}|\{tag\}|\{date\})", template)
    swap = {"{version}": re.escape(version), "{tag}": re.escape(tag), "{date}": r".+?"}
    return re.compile("".join(swap.get(part, re.escape(part)) for part in parts) + r"[ \t]*")


def has_content(lines: list[str]) -> bool:
    return bool(_COMMENT.sub("", "\n".join(lines)).strip())


def has_bullets(lines: list[str]) -> bool:
    return bool(_BULLET.search(_COMMENT.sub("", "\n".join(lines))))


def drop_empty_sections(lines: list[str]) -> list[str]:
    """`lines` without any heading whose section holds nothing but blank lines and comments. A heading whose subsections are all dropped is dropped next, so a `### crate` with only empty `####` subsections goes too. Nothing is merged or reordered."""
    lines = list(lines)
    while True:
        heads = list(_headings(lines))
        for n, (i, level, _) in enumerate(heads):
            following = heads[n + 1] if n + 1 < len(heads) else None
            end = following[0] if following else len(lines)
            if following is not None and following[1] > level:
                continue  # a subsection follows; judged once its subsections are
            if has_content(lines[i + 1 : end]):
                continue
            del lines[i:end]
            break
        else:
            return lines


def _trim(lines: list[str]) -> list[str]:
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def graduate(text: str, *, version: str, tag: str, template: str, date: str, changelog: str = "CHANGELOG.md") -> Graduation:
    """`text` with `## [Unreleased]`'s entries moved under the new heading and a fresh empty `## [Unreleased]` above it, plus those entries as release notes."""
    heading = render_heading(template, version, tag, date)
    lines, newline, trailing = _split(text)
    level2 = [(i, title) for i, level, title in _headings(lines) if level <= 2]
    unreleased = [i for i, title in level2 if _UNRELEASED.fullmatch(title)]
    if not unreleased:
        raise CutError(f"{changelog}: no `## [Unreleased]` heading to graduate")
    if len(unreleased) > 1:
        raise CutError(f"{changelog}: {len(unreleased)} Unreleased headings (lines {', '.join(str(i + 1) for i in unreleased)}); keep exactly one")
    same = _heading_pattern(template, version, tag)
    for i, title in level2:
        line = lines[i].rstrip()
        if line == heading or same.fullmatch(line) or f"[{version}]" in title:
            raise CutError(f"{changelog}:{i + 1}: `{line}` already exists, so {tag} was already cut")
    start = unreleased[0]
    end = next((i for i, _ in level2 if i > start), len(lines))
    body = _trim(drop_empty_sections(lines[start + 1 : end]))
    if not has_bullets(body):
        raise CutError(f"{changelog}: `{lines[start].strip()}` has no entries, so {tag} would ship empty notes. Merge a PR with a changelog.d/ fragment first, or label the PRs `skip version`.")
    rest = lines[end:]
    out = [*lines[: start + 1], "", heading, "", *body, *([""] if rest else []), *rest]
    return Graduation(_join(out, newline, trailing), "\n".join(body) + "\n")


def today_in(timezone: str) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        return dt.datetime.now(ZoneInfo(timezone)).date().isoformat()
    except (ZoneInfoNotFoundError, ValueError):
        print(f"unknown timezone {timezone!r}; using UTC", file=sys.stderr)
        return dt.datetime.now(dt.timezone.utc).date().isoformat()


# --- git + GitHub ------------------------------------------------------------


def _git(repo: Path, *args: str, env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False, env=env)
    if check and proc.returncode != 0:
        raise CutError(f"git {' '.join(args)}: {(proc.stderr or proc.stdout).strip()}")
    return proc


def _commit(repo: Path, message: str) -> None:
    identity = ["-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}"]
    _git(repo, *identity, "commit", "-q", "--no-verify", "-m", message)


def previous_tag(repo: Path, prefix: str) -> str | None:
    pattern = re.compile(re.escape(prefix) + r"(\d+)\.(\d+)\.(\d+)")
    found = []
    for tag in _git(repo, "tag", "--merged", "HEAD", "--list").stdout.splitlines():
        m = pattern.fullmatch(tag.strip())
        if m:
            found.append((tuple(int(g) for g in m.groups()), tag.strip()))
    return max(found)[1] if found else None


def default_branch(repo: Path) -> str:
    """The repository's default branch from the event payload, else the branch the workflow ran on, else the checkout's."""
    event = os.environ.get("GITHUB_EVENT_PATH")
    if event:
        try:
            name = (json.loads(Path(event).read_text(encoding="utf-8")).get("repository") or {}).get("default_branch")
        except (OSError, ValueError):
            name = None
        if name:
            return str(name)
    name = os.environ.get("GITHUB_REF_NAME") or _git(repo, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()
    if not name or name == "HEAD":
        raise CutError("can't tell which branch to push: pass --branch")
    return name


def _split_list(raw: str | None) -> list[str]:
    return [line.strip() for line in (raw or "").splitlines() if line.strip() and not line.strip().startswith("#")]


@dataclass
class Context:
    repo: Path
    branch: str
    remote: str
    repository: str
    env: dict[str, str]
    gh: Callable[[list[str]], subprocess.CompletedProcess[str]]


def run_gh(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=False)


def _gh(ctx: Context, *args: str) -> str | None:
    """Run `gh`; the error text when it fails, None when it worked."""
    proc = ctx.gh([*args, "--repo", ctx.repository] if ctx.repository else list(args))
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout).strip() or f"gh exited {proc.returncode}"
    return None


def dispatch(ctx: Context, workflows: list[str], ref: str, log: Callable[[str], None]) -> list[str]:
    errors = []
    for workflow in workflows:
        error = _gh(ctx, "workflow", "run", workflow, "--ref", ref)
        if error:
            errors.append(f"gh workflow run {workflow} --ref {ref} failed: {error}")
        else:
            log(f"started {workflow} on {ref}")
    return errors


def push(ctx: Context, *refs: str, atomic: bool = False) -> None:
    proc = _git(ctx.repo, "push", *(["--atomic"] if atomic else []), ctx.remote, *refs, env=ctx.env, check=False)
    if proc.returncode != 0:
        raise PushError(f"git push {' '.join(refs)} refused: {(proc.stderr or proc.stdout).strip()}. Nothing reached {ctx.branch}; if it moved under this run, the run queued behind it releases from the new tip.")


class PushError(CutError):
    pass


def server_url() -> str:
    return (os.environ.get("GITHUB_SERVER_URL") or f"https://{server_host()}").rstrip("/")


# --- the two paths -----------------------------------------------------------


def cut_release(ctx: Context, *, version: str, prefix: str, changelog: str, template: str, date: str, dispatch_tag: list[str], dispatch_main: list[str], log: Callable[[str], None], outputs: Callable[[dict[str, str]], None]) -> list[str]:
    """Graduate, commit, tag, push, release, dispatch. Raises CutError before the push; returns the errors of the steps after it."""
    if not _SEMVER.fullmatch(version):
        raise CutError(f"version {version!r} isn't X.Y.Z")
    tag = f"{prefix}{version}"
    if _git(ctx.repo, "rev-parse", "-q", "--verify", f"refs/tags/{tag}", check=False).returncode == 0:
        raise CutError(f"tag {tag} already exists")
    path = ctx.repo / changelog
    if not path.is_file():
        raise CutError(f"{changelog} is missing")
    grad = graduate(path.read_text(encoding="utf-8"), version=version, tag=tag, template=template, date=date, changelog=changelog)
    before = previous_tag(ctx.repo, prefix)

    path.write_text(grad.text, encoding="utf-8", newline="")
    _git(ctx.repo, "add", "-u")
    _git(ctx.repo, "add", "--", changelog)
    _commit(ctx.repo, f"chore(release): {tag} [skip ci]")
    _git(ctx.repo, "-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}", "tag", "-a", tag, "-m", tag)
    push(ctx, f"HEAD:refs/heads/{ctx.branch}", f"refs/tags/{tag}", atomic=True)
    log(f"pushed {tag} and {ctx.branch}")
    outputs({"tag": tag, "committed": "true"})

    errors = []
    notes = grad.notes
    if before:
        notes += f"\n**Full changelog:** {server_url()}/{ctx.repository}/compare/{before}...{tag}\n"
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
        fh.write(notes)
        notes_file = fh.name
    try:
        error = _gh(ctx, "release", "create", tag, "--title", tag, "--notes-file", notes_file, "--verify-tag")
    finally:
        os.unlink(notes_file)
    if error:
        errors.append(f"gh release create {tag} failed: {error}. The tag is pushed; create the release by hand.")
    else:
        log(f"created the {tag} release")
    errors += dispatch(ctx, dispatch_tag, tag, log)
    errors += dispatch(ctx, dispatch_main, ctx.branch, log)
    return errors


def commit_fold(ctx: Context, *, dispatch_main: list[str], log: Callable[[str], None], outputs: Callable[[dict[str, str]], None]) -> list[str]:
    """Commit and push the working tree's tracked changes, then dispatch. Returns the dispatch errors."""
    if not _git(ctx.repo, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        log("nothing to commit")
        outputs({"tag": "", "committed": "false"})
        return []
    _git(ctx.repo, "add", "-u")
    _commit(ctx.repo, "docs(changelog): fold fragments [skip ci]")
    push(ctx, f"HEAD:refs/heads/{ctx.branch}")
    log(f"pushed the fold to {ctx.branch}")
    outputs({"tag": "", "committed": "true"})
    return dispatch(ctx, dispatch_main, ctx.branch, log)


# --- CLI ---------------------------------------------------------------------


def _bool(raw: str) -> bool:
    value = raw.strip().lower()
    if value not in ("true", "false"):
        raise argparse.ArgumentTypeError(f"expected true or false, got {raw!r}")
    return value == "true"


def _write(path_var: str, text: str) -> None:
    path = os.environ.get(path_var)
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)


def main(argv: list[str] | None = None, *, gh: Callable[[list[str]], subprocess.CompletedProcess[str]] = run_gh) -> int:
    p = argparse.ArgumentParser(prog="release_cut.py", description="Commit, tag, push, and publish a release, or commit a fold.")
    p.add_argument("--release", type=_bool, required=True, help="true to release, false to commit a fold only.")
    p.add_argument("--version", default="", help="The release's X.Y.Z (with --release true).")
    p.add_argument("--changelog", default="CHANGELOG.md")
    p.add_argument("--heading", default=DEFAULT_HEADING, help="The release's changelog heading; {version}, {tag}, and {date} are filled in.")
    p.add_argument("--timezone", default=DEFAULT_TIMEZONE, help="Timezone for {date}.")
    p.add_argument("--date", default=None, help=argparse.SUPPRESS)
    p.add_argument("--tag-prefix", default="v")
    p.add_argument("--dispatch", default="", help="Workflow files to run at the new tag, one per line.")
    p.add_argument("--dispatch-main", default="", help="Workflow files to run on the branch after any commit, one per line.")
    p.add_argument("--branch", default="", help="Branch to push (default: the repository's default branch).")
    p.add_argument("--remote", default="origin", help=argparse.SUPPRESS)
    p.add_argument("--repo", type=Path, default=Path.cwd(), help=argparse.SUPPRESS)
    args = p.parse_args(argv)

    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"

    def fail(message: str) -> None:
        print(f"::error::{message}" if in_actions else f"error: {message}", file=sys.stderr)

    def outputs(values: dict[str, str]) -> None:
        _write("GITHUB_OUTPUT", "".join(f"{k}={v}\n" for k, v in values.items()))

    repo = args.repo.resolve()
    if args.release and not args.version.strip():
        fail("--release true needs --version")
        return 2
    # Checked before anything is written: the checkout's own credentials would still push the commit and the tag, leaving a tag with no release or dispatch, which a rerun can't repair.
    if not os.environ.get("GH_TOKEN"):
        fail("github-token is required: it pushes, creates the release, and runs the dispatches")
        return 2
    try:
        if _git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
            raise CutError("the checkout is shallow; check out with fetch-depth: 0 so the tag and the push see the whole branch")
        ctx = Context(repo=repo, branch=args.branch.strip() or default_branch(repo), remote=args.remote, repository=os.environ.get("GITHUB_REPOSITORY", ""), env=auth_env(os.environ.get("GH_TOKEN")), gh=gh)
        if args.release:
            errors = cut_release(ctx, version=args.version.strip(), prefix=args.tag_prefix, changelog=args.changelog, template=args.heading, date=args.date or today_in(args.timezone), dispatch_tag=_split_list(args.dispatch), dispatch_main=_split_list(args.dispatch_main), log=print, outputs=outputs)
        else:
            errors = commit_fold(ctx, dispatch_main=_split_list(args.dispatch_main), log=print, outputs=outputs)
    except PushError as e:
        fail(str(e))
        return 3
    except CutError as e:
        fail(str(e))
        return 1
    for error in errors:
        fail(error)
    if args.release and not errors:
        _write("GITHUB_STEP_SUMMARY", f"- **Released:** {args.tag_prefix}{args.version.strip()}\n")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
