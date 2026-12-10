#!/usr/bin/env python3
"""release_plan — decide whether this run releases, and at what version.

Usage:
  release_plan.py --current-version 1.4.2 [--version-type auto|patch|minor|major] [--tag-prefix v]

`auto` takes the highest `version:patch|minor|major` label across every PR merged into the checked-out branch since the last `<prefix>X.Y.Z` tag reachable from HEAD (all history when there is none). A PR labeled `skip version` doesn't count. No label means no release. `patch`, `minor`, or `major` forces that bump without reading labels.

PRs are found on the branch's first-parent history. A merge commit's `Merge pull request #N` or a squash commit's trailing `(#N)` names a candidate, which counts only when that PR's merge commit is this commit; any other commit, including a rebase-merged one whose `(#N)` is an issue or an older PR, is looked up through the API. A PR that can't be read is a warning, not a failure. Labels match by exact name.

Environment: GH_TOKEN (for `gh`), GITHUB_REPOSITORY, GITHUB_OUTPUT, GITHUB_STEP_SUMMARY.
Outputs: release (true/false), bump (patch/minor/major/none), version (the next X.Y.Z, empty when not releasing), previous (the current version).

Exit codes: 0 decided · 1 the history or a version can't be read · 2 usage, or `auto` without GH_TOKEN

Stdlib only, Python 3.10+. Reference: the release-plan section of this repo's README.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

LEVELS = ("patch", "minor", "major")
RANK = {"none": 0, "patch": 1, "minor": 2, "major": 3}
LABELS = {"version:patch": "patch", "version:minor": "minor", "version:major": "major"}
SKIP_LABEL = "skip version"

_SEMVER = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_MERGE_SUBJECT = re.compile(r"^Merge pull request #(\d+) ")
_SQUASH_SUBJECT = re.compile(r"\(#(\d+)\)$")


class PlanError(Exception):
    pass


@dataclass(frozen=True)
class PullRequest:
    number: int
    labels: tuple[str, ...]
    merge_commit: str | None = None


@dataclass
class Plan:
    release: bool
    bump: str
    version: str
    previous: str
    last_tag: str | None = None
    tally: list[str] = field(default_factory=list)


def parse_version(text: str) -> tuple[int, int, int]:
    m = _SEMVER.fullmatch(text.strip())
    if m is None:
        raise PlanError(f"current version {text!r} isn't X.Y.Z")
    major, minor, patch = (int(part) for part in m.groups())
    return major, minor, patch


def next_version(current: str, bump: str) -> str:
    """`current` bumped by `bump` under SemVer, pre-1.0 included: `major` on 0.4.0 is 1.0.0."""
    major, minor, patch = parse_version(current)
    if bump == "major":
        return f"{major + 1}.0.0"
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    if bump == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise PlanError(f"unknown bump {bump!r}; expected one of {', '.join(LEVELS)}")


def level_of(labels: tuple[str, ...] | list[str]) -> str | None:
    """The bump a PR's labels ask for: `patch`/`minor`/`major`, `none` without a version label, or None when it's labeled `skip version`."""
    if SKIP_LABEL in labels:
        return None
    return max((LABELS[name] for name in labels if name in LABELS), key=RANK.__getitem__, default="none")


# --- git ---------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise PlanError(f"git {' '.join(args)}: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


def require_full_history(repo: Path) -> None:
    if _git(repo, "rev-parse", "--is-shallow-repository").strip() == "true":
        raise PlanError("the checkout is shallow, so the last release tag and the PRs since it can't be read; check out with fetch-depth: 0")


def release_tags(repo: Path, prefix: str) -> list[tuple[tuple[int, int, int], str]]:
    """Every `<prefix>X.Y.Z` tag reachable from HEAD with its parsed version, highest first. A moving major tag (`v1`) or a pre-release (`v1.2.0-rc1`) doesn't match."""
    pattern = re.compile(re.escape(prefix) + r"(\d+)\.(\d+)\.(\d+)")
    found = []
    for tag in _git(repo, "tag", "--merged", "HEAD", "--list").splitlines():
        m = pattern.fullmatch(tag.strip())
        if m:
            found.append(((int(m.group(1)), int(m.group(2)), int(m.group(3))), tag.strip()))
    return sorted(found, reverse=True)


def last_tag(repo: Path, prefix: str) -> str | None:
    tags = release_tags(repo, prefix)
    return tags[0][1] if tags else None


def commits_since(repo: Path, tag: str | None) -> list[tuple[str, str]]:
    """(sha, subject) of each first-parent commit after `tag`, newest first. First-parent skips the commits inside a merge commit's branch; a rebase merge puts its commits on this line, so `collect_prs` verifies any PR a subject names."""
    out = _git(repo, "log", "--first-parent", "--format=%H%x09%s", f"{tag}..HEAD" if tag else "HEAD")
    commits = []
    for line in out.splitlines():
        sha, _, subject = line.partition("\t")
        if sha:
            commits.append((sha, subject))
    return commits


def pr_number(subject: str) -> int | None:
    """The PR a merge or squash commit's subject names; None for any other subject."""
    m = _MERGE_SUBJECT.match(subject) or _SQUASH_SUBJECT.search(subject.rstrip())
    return int(m.group(1)) if m else None


# --- GitHub ------------------------------------------------------------------


class GitHub:
    """The two reads the plan needs, through the `gh` CLI. A failed read raises PlanError for the caller to turn into a warning."""

    def __init__(self, repo: str, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run):
        self.repo = repo
        self._run = run

    def _gh(self, *args: str) -> object:
        proc = self._run(["gh", *args], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise PlanError((proc.stderr or proc.stdout).strip() or f"gh exited {proc.returncode}")
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            raise PlanError(f"gh returned something other than JSON: {e}") from e

    def pull_request(self, number: int) -> PullRequest | None:
        """PR `number` with its merge commit if it merged; None when it's open or closed unmerged."""
        data = self._gh("pr", "view", str(number), "--repo", self.repo, "--json", "number,state,labels,mergeCommit")
        if not isinstance(data, dict) or data.get("state") != "MERGED":
            return None
        merge_commit = (data.get("mergeCommit") or {}).get("oid")
        return PullRequest(number, tuple(str(lab.get("name", "")) for lab in data.get("labels") or []), merge_commit)

    def pulls_for_commit(self, sha: str) -> list[PullRequest]:
        """The merged PRs that brought `sha` into the repository; [] for a commit pushed directly."""
        data = self._gh("api", f"repos/{self.repo}/commits/{sha}/pulls")
        if not isinstance(data, list):
            raise PlanError(f"unexpected response for commit {sha[:12]}")
        return [PullRequest(int(pr["number"]), tuple(str(lab.get("name", "")) for lab in pr.get("labels") or []), pr.get("merge_commit_sha")) for pr in data if pr.get("merged_at")]


def _named_pr(github: GitHub, number: int, sha: str, cache: dict[int, PullRequest | None]) -> PullRequest | None:
    """PR `number` when its merge commit is `sha`, else None. A subject's `(#N)` can be an issue, or an older PR cited by a rebase-merged commit, so it is never taken at its word."""
    if number not in cache:
        try:
            cache[number] = github.pull_request(number)
        except PlanError:
            cache[number] = None
    pr = cache[number]
    return pr if pr is not None and pr.merge_commit == sha else None


def collect_prs(commits: list[tuple[str, str]], github: GitHub, warn: Callable[[str], None], log: Callable[[str], None] = lambda _m: None) -> list[PullRequest]:
    """Every merged PR behind `commits`, once each, oldest first."""
    seen: dict[int, PullRequest] = {}
    cache: dict[int, PullRequest | None] = {}
    for sha, subject in reversed(commits):
        number = pr_number(subject)
        named = _named_pr(github, number, sha, cache) if number is not None else None
        if named is not None:
            seen.setdefault(named.number, named)
            continue
        try:
            found = github.pulls_for_commit(sha)
        except PlanError as e:
            warn(f"couldn't read the pull request behind {sha[:12]}, so it doesn't count toward the bump: {e}")
            continue
        if number is not None and not found:
            log(f"{sha[:12]} names #{number}, which didn't merge it, and no pull request did")
        for pr in found:
            seen.setdefault(pr.number, pr)
    return list(seen.values())


# --- the plan ----------------------------------------------------------------


def plan(repo: Path, *, current: str, version_type: str, prefix: str, github: GitHub | None, warn: Callable[[str], None], log: Callable[[str], None] = lambda _m: None) -> Plan:
    parse_version(current)
    if version_type in LEVELS:
        return Plan(True, version_type, next_version(current, version_type), current, tally=[f"forced {version_type} bump"])
    if version_type != "auto":
        raise PlanError(f"version-type {version_type!r} isn't auto, patch, minor, or major")
    if github is None:
        raise PlanError("auto needs github-token to read the merged PRs' labels")
    require_full_history(repo)
    tag = last_tag(repo, prefix)
    best = "none"
    tally: list[str] = []
    for pr in collect_prs(commits_since(repo, tag), github, warn, log):
        level = level_of(pr.labels)
        tally.append(f"#{pr.number}: {'skip version' if level is None else level}")
        if level is not None and RANK[level] > RANK[best]:
            best = level
    if best == "none":
        return Plan(False, "none", "", current, tag, tally)
    return Plan(True, best, next_version(current, best), current, tag, tally)


def _write(path_var: str, text: str) -> None:
    path = os.environ.get(path_var)
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="release_plan.py", description="Decide whether this run releases, and at what version.")
    p.add_argument("--current-version", required=True, help="The version the repo carries now, X.Y.Z.")
    p.add_argument("--version-type", default="auto", help="auto (read the labels), or patch, minor, or major to force that bump.")
    p.add_argument("--tag-prefix", default="v", help="What comes before X.Y.Z in a release tag (default v).")
    p.add_argument("--repo", type=Path, default=Path.cwd(), help=argparse.SUPPRESS)
    args = p.parse_args(argv)

    version_type = (args.version_type or "auto").strip().lower()
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    github = None
    if version_type == "auto":
        if not os.environ.get("GH_TOKEN"):
            print(f"{'::error::' if in_actions else 'error: '}github-token is required with version-type auto: it reads the merged PRs' labels", file=sys.stderr)
            return 2
        if not repository:
            print(f"{'::error::' if in_actions else 'error: '}GITHUB_REPOSITORY is unset, so there's no repository to read PRs from", file=sys.stderr)
            return 2
        github = GitHub(repository)

    def warn(message: str) -> None:
        print(f"::warning::{message}" if in_actions else f"warning: {message}", file=sys.stderr)

    try:
        result = plan(args.repo.resolve(), current=args.current_version.strip(), version_type=version_type, prefix=args.tag_prefix, github=github, warn=warn, log=print)
    except PlanError as e:
        print(f"::error::{e}" if in_actions else f"error: {e}", file=sys.stderr)
        return 1

    for line in result.tally:
        print(line)
    since = result.last_tag or "the first commit"
    if result.release:
        print(f"release {args.tag_prefix}{result.version}: {result.bump} bump from {result.previous}")
    else:
        print(f"no release: no PR merged since {since} carries a version label")
    _write("GITHUB_OUTPUT", f"release={'true' if result.release else 'false'}\nbump={result.bump}\nversion={result.version}\nprevious={result.previous}\n")
    summary = f"- **Release:** {args.tag_prefix}{result.version} ({result.bump} bump from {result.previous})\n" if result.release else f"- **Release:** none; no `version:*` label on a PR merged since {since}\n"
    _write("GITHUB_STEP_SUMMARY", summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
