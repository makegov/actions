"""The caller's version workflow, run step by step through each action.yml against a throwaway repo, a bare remote standing in for GitHub, and a stubbed `gh`."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from actionrunner import run_action
from conftest import GH_SENTINEL, clone, commit_all, git

README = "# Changelog fragments\n\nAdd `changelog.d/<branch>.md` instead of editing CHANGELOG.md.\n"


@pytest.fixture
def origin(bare, tmp_path):
    seed = clone(bare, tmp_path / "seed")
    (seed / "VERSION").write_text("1.4.2\n")
    (seed / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n## [1.4.2] - 2026-11-01\n\n### Fixed\n\n- **An old fix**\n")
    (seed / "changelog.d").mkdir()
    (seed / "changelog.d" / "README.md").write_text(README)
    commit_all(seed, "chore(release): v1.4.2 [skip ci]")
    git(seed, "tag", "-a", "v1.4.2", "-m", "v1.4.2")
    git(seed, "push", "-q", "--follow-tags", "origin", "main")
    return bare


def merge(origin: Path, tmp_path: Path, number: int, branch: str, section: str = "Fixed", *, fragment: bool = True) -> str:
    """A squash-merged PR (its source change and, unless told otherwise, its fragment); returns its merge commit."""
    repo = tmp_path / "merger"
    if not repo.exists():
        clone(origin, repo)
    git(repo, "pull", "-q", "origin", "main")
    (repo / "src.txt").write_text(f"{branch}\n")
    if fragment:
        (repo / "changelog.d" / f"{branch.replace('/', '-')}.md").write_text(f"### {section}\n\n- **{branch}**\n")
    sha = commit_all(repo, f"{branch.split('/')[0]}: {branch} (#{number})")
    git(repo, "push", "-q", "origin", "main")
    return sha


def version_workflow(origin: Path, workspace: Path, *, version_type: str = "auto") -> dict[str, dict[str, str]]:
    """What a caller's version.yml does: checkout, fold, read the version, plan, bump, cut."""
    clone(origin, workspace)
    fold = run_action("changelog-fold", inputs={"push": "false"}, cwd=workspace)
    assert fold.returncode == 0, fold.stderr
    current = (workspace / "VERSION").read_text().strip()
    plan = run_action("release-plan", inputs={"version-type": version_type, "current-version": current, "github-token": GH_SENTINEL}, cwd=workspace)
    assert plan.returncode == 0, plan.stderr
    if plan.outputs["release"] == "true":
        (workspace / "VERSION").write_text(plan.outputs["version"] + "\n")
    cut = run_action("release-cut", inputs={"release": plan.outputs["release"], "version": plan.outputs["version"], "dispatch": "publish.yml", "dispatch-main": "docs-dispatch.yml", "github-token": GH_SENTINEL, "branch": "main"}, cwd=workspace)
    assert cut.returncode == 0, cut.stderr
    return {"fold": fold.outputs, "plan": plan.outputs, "cut": cut.outputs}


def test_labeled_merges_release_and_unlabeled_ones_only_fold(origin, tmp_path, fake_gh):
    fake_gh.pr(1, "version:minor", merge_commit=merge(origin, tmp_path, 1, "feat/widgets", "Added"))
    fake_gh.pr(2, "version:patch", merge_commit=merge(origin, tmp_path, 2, "fix/sprockets"))

    run = version_workflow(origin, tmp_path / "run1")
    assert run == {
        "fold": {"folded": "2", "fragments": "changelog.d/feat-widgets.md changelog.d/fix-sprockets.md"},
        "plan": {"release": "true", "bump": "minor", "version": "1.5.0", "previous": "1.4.2"},
        "cut": {"tag": "v1.5.0", "committed": "true"},
    }
    assert git(origin, "log", "-1", "--format=%s", "main").strip() == "chore(release): v1.5.0 [skip ci]"
    assert git(origin, "rev-parse", "v1.5.0^{commit}") == git(origin, "rev-parse", "main")
    assert git(origin, "show", "main:VERSION") == "1.5.0\n"
    assert re.fullmatch(r"# Changelog\n\n## \[Unreleased\]\n\n## \[1\.5\.0\] - \d{4}-\d{2}-\d{2}\n\n### Added\n\n- \*\*feat/widgets\*\*\n\n### Fixed\n\n- \*\*fix/sprockets\*\*\n\n## \[1\.4\.2\] - 2026-11-01\n\n### Fixed\n\n- \*\*An old fix\*\*\n", git(origin, "show", "main:CHANGELOG.md"))
    assert git(origin, "ls-tree", "--name-only", "main", "changelog.d/").split() == ["changelog.d/README.md"]
    release = next(c for c in fake_gh.calls if c["args"][:2] == ["release", "create"])
    assert release["notes"].endswith("**Full changelog:** https://github.com/example/widgets/compare/v1.4.2...v1.5.0\n")
    assert [c[:5] for c in fake_gh.commands() if c[0] == "workflow"] == [["workflow", "run", "publish.yml", "--ref", "v1.5.0"], ["workflow", "run", "docs-dispatch.yml", "--ref", "main"]]

    fake_gh.pr(3, "bug", merge_commit=merge(origin, tmp_path, 3, "fix/gears"))
    before = len(fake_gh.calls)
    run = version_workflow(origin, tmp_path / "run2")
    assert run == {"fold": {"folded": "1", "fragments": "changelog.d/fix-gears.md"}, "plan": {"release": "false", "bump": "none", "version": "", "previous": "1.5.0"}, "cut": {"tag": "", "committed": "true"}}
    assert git(origin, "log", "-1", "--format=%s", "main").strip() == "docs(changelog): fold fragments [skip ci]"
    assert "## [Unreleased]\n\n### Fixed\n\n- **fix/gears**\n\n## [1.5.0]" in git(origin, "show", "main:CHANGELOG.md")
    assert git(origin, "tag", "--list").split() == ["v1.4.2", "v1.5.0"]
    assert [c["args"][:5] for c in fake_gh.calls[before:] if c["args"][0] == "workflow"] == [["workflow", "run", "docs-dispatch.yml", "--ref", "main"]]

    before = len(fake_gh.calls)
    run = version_workflow(origin, tmp_path / "run3", version_type="patch")
    assert run["plan"] == {"release": "true", "bump": "patch", "version": "1.5.1", "previous": "1.5.0"} and run["cut"]["tag"] == "v1.5.1"
    assert not any(c["args"][0] in ("pr", "api") for c in fake_gh.calls[before:]), "a forced bump reads no labels"
    notes = next(c for c in fake_gh.calls[before:] if c["args"][:2] == ["release", "create"])["notes"]
    assert notes.startswith("### Fixed\n\n- **fix/gears**\n") and "compare/v1.5.0...v1.5.1" in notes

    merge(origin, tmp_path, 4, "chore/no-entry", fragment=False)
    head = git(origin, "rev-parse", "main")
    before = len(fake_gh.calls)
    run = version_workflow(origin, tmp_path / "run4")
    assert run == {"fold": {"folded": "0", "fragments": ""}, "plan": {"release": "false", "bump": "none", "version": "", "previous": "1.5.1"}, "cut": {"tag": "", "committed": "false"}}
    assert git(origin, "rev-parse", "main") == head
    assert not any(c["args"][0] == "workflow" for c in fake_gh.calls[before:])


def test_a_version_label_with_nothing_unreleased_fails_before_tagging(origin, tmp_path, fake_gh):
    fake_gh.pr(1, "version:patch", merge_commit=merge(origin, tmp_path, 1, "chore/no-entry", fragment=False))
    workspace = clone(origin, tmp_path / "run")
    plan = run_action("release-plan", inputs={"current-version": "1.4.2", "github-token": GH_SENTINEL}, cwd=workspace)
    assert plan.outputs["release"] == "true"
    cut = run_action("release-cut", inputs={"release": "true", "version": plan.outputs["version"], "github-token": GH_SENTINEL, "branch": "main"}, cwd=workspace)
    assert cut.returncode == 1 and "::error::CHANGELOG.md: `## [Unreleased]` has no entries" in cut.stderr
    assert git(origin, "tag", "--list").split() == ["v1.4.2"]


def test_fold_push_mode_without_an_app_pushes_with_github_token(origin, tmp_path):
    merge(origin, tmp_path, 1, "fix/sprockets")
    workspace = clone(origin, tmp_path / "run")
    fold = run_action("changelog-fold", inputs={"branch": "main"}, cwd=workspace)
    assert fold.returncode == 0, fold.stderr
    assert fold.outputs == {"folded": "1", "fragments": "changelog.d/fix-sprockets.md"}
    assert "::notice::pushing the fold with GITHUB_TOKEN" in fold.stdout
    assert fold.ran == ["Fold"], "the App token step is skipped without app-client-id"
    assert git(origin, "log", "-1", "--format=%an%n%s", "main").splitlines() == ["github-actions[bot]", "docs(changelog): fold changelog.d/fix-sprockets.md"]


# --- the token reaches each script only through the action's own input -------


def test_release_plan_hands_its_github_token_input_to_gh(origin, tmp_path, fake_gh):
    fake_gh.pr(1, "version:minor", merge_commit=merge(origin, tmp_path, 1, "feat/widgets", "Added"))
    workspace = clone(origin, tmp_path / "run")
    good = run_action("release-plan", inputs={"current-version": "1.4.2", "github-token": GH_SENTINEL}, cwd=workspace)
    assert good.outputs["release"] == "true"
    wrong = run_action("release-plan", inputs={"current-version": "1.4.2", "github-token": "not-the-input"}, cwd=workspace)
    assert wrong.outputs["release"] == "false" and "Bad credentials" in wrong.stderr


def test_release_plan_without_a_token_refuses(origin, tmp_path, fake_gh):
    workspace = clone(origin, tmp_path / "run")
    plan = run_action("release-plan", inputs={"current-version": "1.4.2", "github-token": ""}, cwd=workspace)
    assert plan.returncode == 2 and "github-token is required" in plan.stderr and fake_gh.calls == []


def test_release_cut_hands_its_github_token_input_to_gh(origin, tmp_path, fake_gh):
    merge(origin, tmp_path, 1, "fix/sprockets")
    workspace = clone(origin, tmp_path / "run")
    run_action("changelog-fold", inputs={"push": "false"}, cwd=workspace)
    cut = run_action("release-cut", inputs={"release": "true", "version": "1.4.3", "github-token": "not-the-input", "branch": "main", "dispatch": "publish.yml"}, cwd=workspace)
    assert cut.returncode == 1 and "gh release create v1.4.3 failed: HTTP 401" in cut.stderr
    assert all(c.get("refused") == "token" for c in fake_gh.calls) and len(fake_gh.calls) == 2


@pytest.mark.parametrize("release", ["true", "false"])
def test_release_cut_without_a_token_writes_nothing(origin, tmp_path, fake_gh, release):
    merge(origin, tmp_path, 1, "fix/sprockets")
    head = git(origin, "rev-parse", "main")
    workspace = clone(origin, tmp_path / "run")
    run_action("changelog-fold", inputs={"push": "false"}, cwd=workspace)
    cut = run_action("release-cut", inputs={"release": release, "version": "1.4.3", "github-token": "", "branch": "main", "dispatch-main": "docs.yml"}, cwd=workspace)
    assert cut.returncode == 2 and "github-token is required" in cut.stderr
    assert git(origin, "rev-parse", "main") == head and git(origin, "tag", "--list").split() == ["v1.4.2"] and fake_gh.calls == []


def test_fold_push_mode_with_an_empty_token_refuses(origin, tmp_path):
    merge(origin, tmp_path, 1, "fix/sprockets")
    head = git(origin, "rev-parse", "main")
    workspace = clone(origin, tmp_path / "run")
    fold = run_action("changelog-fold", inputs={"branch": "main", "github-token": ""}, cwd=workspace)
    assert fold.returncode == 2 and "--push needs a token" in fold.stderr
    assert git(origin, "rev-parse", "main") == head


def test_changelog_check_hands_its_github_token_input_to_the_pr_read(tmp_path):
    """The read goes to a closed local port, so getting as far as the read proves the token arrived."""
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7}}))
    env = {"GITHUB_EVENT_PATH": str(event), "GITHUB_API_URL": "https://127.0.0.1:1"}
    check = run_action("changelog-check", inputs={"github-token": GH_SENTINEL}, cwd=tmp_path, env=env)
    assert check.returncode == 2 and "couldn't read PR #7" in check.stderr
    missing = run_action("changelog-check", inputs={"github-token": ""}, cwd=tmp_path, env=env)
    assert missing.returncode == 2 and "github-token is required" in missing.stderr
