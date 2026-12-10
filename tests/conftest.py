from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# A runner's environment would steer the scripts (annotations, outputs, the default branch), so no test sees it.
_RUNNER_ENV = ("GITHUB_ACTIONS", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "GITHUB_EVENT_PATH", "GITHUB_REF_NAME", "GITHUB_REPOSITORY", "GITHUB_SERVER_URL", "GITHUB_API_URL", "GITHUB_TOKEN", "GH_TOKEN", "GH_REPO", "CHANGELOG_FOLD_TOKEN", "CHANGELOG_FOLD_APP")


@pytest.fixture(autouse=True)
def _isolated_git(tmp_path_factory, monkeypatch):
    """No developer's global git config (signing, hooks, default branch) and no runner variables reach a test."""
    empty = tmp_path_factory.mktemp("gitconfig") / "config"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in [*_RUNNER_ENV, *(k for k in os.environ if k.startswith("GIT_CONFIG_KEY_") or k.startswith("GIT_CONFIG_VALUE_")), "GIT_CONFIG_COUNT"]:
        monkeypatch.delenv(name, raising=False)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def commit_all(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def configure(repo: Path) -> Path:
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    return repo


@pytest.fixture
def git_repo(tmp_path):
    """A git repo on `main` at tmp_path/repo, no remote."""
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    return configure(repo)


def clone(origin: Path, dest: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True)
    return configure(dest)


@pytest.fixture
def bare(tmp_path):
    """An empty bare repo standing in for GitHub."""
    path = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(path)], check=True)
    return path


# The token every test's `gh` demands, so a step that doesn't pass the action's `github-token` through as GH_TOKEN fails.
GH_SENTINEL = "ghs_test_sentinel"

FAKE_GH = '''
import json, os, sys
args = sys.argv[1:]
state = json.load(open(os.environ["FAKE_GH_STATE"]))
entry = {"args": args}
def done(out="", code=0, err=""):
    with open(os.environ["FAKE_GH_LOG"], "a") as fh:
        fh.write(json.dumps(entry) + "\\n")
    sys.stdout.write(out)
    sys.stderr.write(err)
    sys.exit(code)
def flag(name):
    return args[args.index(name) + 1] if name in args else None
if os.environ.get("GH_TOKEN") != os.environ["FAKE_GH_EXPECT_TOKEN"]:
    entry["refused"] = "token"
    done(err="HTTP 401: Bad credentials (fake gh got the wrong GH_TOKEN)", code=1)
if args[:2] == ["pr", "view"]:
    pr = state.get("prs", {}).get(args[2])
    if pr is None:
        done(err=f"GraphQL: Could not resolve to a PullRequest with the number of {args[2]}.", code=1)
    merge = {"oid": pr["mergeCommit"]} if pr.get("mergeCommit") else None
    done(json.dumps({"number": int(args[2]), "state": pr.get("state", "MERGED"), "labels": [{"name": n} for n in pr.get("labels", [])], "mergeCommit": merge}))
if args[0] == "api":
    sha = args[1].split("/commits/")[1].split("/")[0]
    if sha in state.get("api_fail", []):
        done(err="HTTP 502", code=1)
    done(json.dumps(state.get("commits", {}).get(sha, [])))
if args[:2] == ["release", "create"]:
    entry["notes"] = open(flag("--notes-file")).read()
    fail = state.get("fail", {}).get("release")
    done(code=1 if fail else 0, err=fail or "")
if args[:2] == ["workflow", "run"]:
    fail = state.get("fail", {}).get(args[2])
    done(code=1 if fail else 0, err=fail or "")
done(err="fake gh: unhandled " + " ".join(args), code=2)
'''


class FakeGh:
    """A `gh` on PATH that answers from `state` and records every call in `calls`."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.state_path = folder / "state.json"
        self.log_path = folder / "calls.jsonl"
        self.state: dict = {"prs": {}, "commits": {}, "fail": {}, "api_fail": []}
        self.save()

    def save(self) -> None:
        self.state_path.write_text(json.dumps(self.state))

    def pr(self, number: int, *labels: str, merge_commit: str | None = None, state: str = "MERGED") -> None:
        """PR `number`, merged as `merge_commit`, which also answers a lookup of that commit."""
        self.state["prs"][str(number)] = {"state": state, "labels": list(labels), "mergeCommit": merge_commit}
        if merge_commit:
            self.commit_pr(merge_commit, number, *labels)
        self.save()

    def commit_pr(self, sha: str, number: int, *labels: str) -> None:
        self.state["commits"][sha] = [{"number": number, "merged_at": "2026-12-01T00:00:00Z", "merge_commit_sha": sha, "labels": [{"name": n} for n in labels]}]
        self.save()

    def fail(self, what: str, message: str) -> None:
        self.state["fail"][what] = message
        self.save()

    @property
    def calls(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines()]

    def commands(self) -> list[list[str]]:
        return [c["args"] for c in self.calls]


@pytest.fixture
def fake_gh(tmp_path, monkeypatch):
    folder = tmp_path / "fake-gh"
    folder.mkdir()
    script = folder / "gh"
    script.write_text(f"#!{sys.executable}\n{FAKE_GH}")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_STATE", str(folder / "state.json"))
    monkeypatch.setenv("FAKE_GH_LOG", str(folder / "calls.jsonl"))
    monkeypatch.setenv("FAKE_GH_EXPECT_TOKEN", GH_SENTINEL)
    monkeypatch.setenv("GH_TOKEN", GH_SENTINEL)
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/widgets")
    return FakeGh(folder)
