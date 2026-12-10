from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import release_plan as rp
from conftest import clone, commit_all, git


@pytest.mark.parametrize(
    ("current", "bump", "expected"),
    [("1.4.2", "patch", "1.4.3"), ("1.4.2", "minor", "1.5.0"), ("1.4.2", "major", "2.0.0"), ("0.4.0", "major", "1.0.0"), ("0.4.7", "minor", "0.5.0"), ("0.0.9", "patch", "0.0.10")],
)
def test_next_version_is_semver_before_and_after_one(current, bump, expected):
    assert rp.next_version(current, bump) == expected


@pytest.mark.parametrize("bad", ["1.4", "v1.4.2", "1.4.2-rc1", "", "one.two.three"])
def test_a_current_version_that_isnt_x_y_z_is_refused(bad):
    with pytest.raises(rp.PlanError, match="isn't X.Y.Z"):
        rp.next_version(bad, "patch")


@pytest.mark.parametrize(
    ("labels", "level"),
    [
        ((), "none"),
        (("bug", "docs"), "none"),
        (("version:patch",), "patch"),
        (("version:patch", "version:major", "version:minor"), "major"),
        (("version:minor", "skip version"), None),
        (("Version:Major", "major", "version: minor", "skip-version"), "none"),
    ],
)
def test_level_of_reads_exact_label_names(labels, level):
    assert rp.level_of(labels) == level


@pytest.mark.parametrize(
    ("subject", "number"),
    [
        ("Merge pull request #12 from example/feat-x", 12),
        ("feat: add widgets (#34)", 34),
        ("fix: handle the thing (#7) (#35)", 35),
        ("fix: follow up on #12 by hand", None),
        ("chore(release): v1.2.0 [skip ci]", None),
        ("docs(changelog): fold fragments [skip ci]", None),
    ],
)
def test_pr_number_reads_merge_and_squash_subjects_only(subject, number):
    assert rp.pr_number(subject) == number


# --- against a real history --------------------------------------------------


@pytest.fixture
def history(git_repo):
    (git_repo / "README.md").write_text("widgets\n")
    commit_all(git_repo, "initial commit")
    return git_repo


def _commit(repo: Path, subject: str) -> str:
    (repo / "log.txt").write_text((repo / "log.txt").read_text() + subject + "\n" if (repo / "log.txt").exists() else subject + "\n")
    return commit_all(repo, subject)


def test_last_tag_is_the_highest_x_y_z_tag_reachable_from_head(history):
    for tag in ("v1.2.0", "v1.10.0", "v1.9.3"):
        _commit(history, f"work for {tag}")
        git(history, "tag", tag)
    git(history, "tag", "v2")
    git(history, "tag", "v2.0.0-rc1")
    git(history, "tag", "release-9.9.9")
    git(history, "checkout", "-q", "-b", "elsewhere")
    _commit(history, "unmerged work")
    git(history, "tag", "v3.0.0")
    git(history, "checkout", "-q", "main")
    assert rp.last_tag(history, "v") == "v1.10.0"
    assert rp.last_tag(history, "release-") == "release-9.9.9"
    assert rp.last_tag(history, "x") is None


def test_commits_since_follows_the_first_parent_only(history):
    git(history, "tag", "v1.0.0")
    git(history, "checkout", "-q", "-b", "feature")
    _commit(history, "wip: refs an old PR (#3)")
    git(history, "checkout", "-q", "main")
    git(history, "merge", "-q", "--no-ff", "feature", "-m", "Merge pull request #9 from example/feature")
    assert [subject for _, subject in rp.commits_since(history, "v1.0.0")] == ["Merge pull request #9 from example/feature"]
    assert [subject for _, subject in rp.commits_since(history, None)] == ["Merge pull request #9 from example/feature", "initial commit"]


def test_a_shallow_checkout_is_refused(history, tmp_path):
    for n in range(3):
        _commit(history, f"commit {n}")
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{history}", str(shallow)], check=True)
    with pytest.raises(rp.PlanError, match="fetch-depth: 0"):
        rp.require_full_history(shallow)


class FakeGitHub(rp.GitHub):
    def __init__(self, prs: dict[int, tuple[str, ...] | None] | None = None, commits: dict[str, list[rp.PullRequest]] | None = None, broken: set[int] | None = None):
        super().__init__("example/widgets")
        self.prs = prs or {}
        self.commits = commits or {}
        self.broken = broken or set()

    def pull_request(self, number):
        if number in self.broken or number not in self.prs:
            raise rp.PlanError("no pull requests found")
        labels = self.prs[number]
        return None if labels is None else rp.PullRequest(number, labels)

    def pulls_for_commit(self, sha):
        return self.commits.get(sha, [])


def _plan(repo: Path, github: rp.GitHub | None, *, version_type: str = "auto", current: str = "1.4.2") -> tuple[rp.Plan, list[str]]:
    warnings: list[str] = []
    return rp.plan(repo, current=current, version_type=version_type, prefix="v", github=github, warn=warnings.append), warnings


def test_the_highest_label_since_the_last_tag_wins(history):
    _commit(history, "feat: before the tag (#1)")
    git(history, "tag", "v1.4.2")
    _commit(history, "fix: a (#2)")
    _commit(history, "feat: b (#3)")
    _commit(history, "docs: c (#4)")
    plan, warnings = _plan(history, FakeGitHub({1: ("version:major",), 2: ("version:patch",), 3: ("version:minor", "enhancement"), 4: ()}))
    assert (plan.release, plan.bump, plan.version, plan.previous) == (True, "minor", "1.5.0", "1.4.2")
    assert plan.tally == ["#2: patch", "#3: minor", "#4: none"] and warnings == []


def test_skip_version_drops_one_pr_not_the_run(history):
    git(history, "tag", "v1.4.2")
    _commit(history, "feat: big (#2)")
    _commit(history, "fix: small (#3)")
    plan, _ = _plan(history, FakeGitHub({2: ("version:major", "skip version"), 3: ("version:patch",)}))
    assert (plan.bump, plan.version) == ("patch", "1.4.3")
    assert "#2: skip version" in plan.tally


def test_no_label_means_no_release(history):
    git(history, "tag", "v1.4.2")
    _commit(history, "fix: unlabeled (#2)")
    _commit(history, "docs(changelog): fold fragments [skip ci]")
    plan, _ = _plan(history, FakeGitHub({2: ("bug",)}))
    assert (plan.release, plan.bump, plan.version, plan.previous) == (False, "none", "", "1.4.2")


def test_nothing_merged_since_the_tag_means_no_release(history):
    git(history, "tag", "v1.4.2")
    plan, _ = _plan(history, FakeGitHub())
    assert not plan.release and plan.last_tag == "v1.4.2"


def test_without_a_tag_every_pr_in_history_counts(history):
    _commit(history, "feat: first (#1)")
    plan, _ = _plan(history, FakeGitHub({1: ("version:minor",)}), current="0.1.0")
    assert (plan.version, plan.last_tag) == ("0.2.0", None)


def test_a_major_label_before_one_point_oh_gives_one_point_oh(history):
    git(history, "tag", "v0.4.0")
    _commit(history, "feat!: break it (#2)")
    plan, _ = _plan(history, FakeGitHub({2: ("version:major",)}), current="0.4.0")
    assert plan.version == "1.0.0"


def test_an_unreadable_or_unmerged_pr_is_a_warning(history):
    git(history, "tag", "v1.4.2")
    _commit(history, "fix: refers to an issue, not a PR (#40)")
    _commit(history, "fix: closed without merging (#41)")
    _commit(history, "fix: real (#42)")
    plan, warnings = _plan(history, FakeGitHub({41: None, 42: ("version:patch",)}, broken={40}))
    assert plan.version == "1.4.3"
    assert len(warnings) == 2 and "#40" in warnings[0] and "#41" in warnings[1] and "isn't a merged pull request" in warnings[1]


def test_a_commit_without_a_pr_in_its_subject_is_looked_up(history):
    """A rebase merge leaves the PR's own subjects on main, with no `(#N)`."""
    git(history, "tag", "v1.4.2")
    first = _commit(history, "feat: rebased commit one")
    second = _commit(history, "feat: rebased commit two")
    pr = rp.PullRequest(7, ("version:minor",))
    plan, _ = _plan(history, FakeGitHub(commits={first: [pr], second: [pr]}))
    assert plan.version == "1.5.0" and plan.tally == ["#7: minor"]


def test_a_forced_bump_reads_no_labels(history):
    plan, _ = _plan(history, None, version_type="major")
    assert (plan.release, plan.bump, plan.version) == (True, "major", "2.0.0")


def test_auto_without_a_token_is_refused(history):
    with pytest.raises(rp.PlanError, match="github-token"):
        _plan(history, None)


def test_an_unknown_version_type_is_refused(history):
    with pytest.raises(rp.PlanError, match="isn't auto, patch, minor, or major"):
        _plan(history, None, version_type="huge")


# --- the CLI, with `gh` stubbed ------------------------------------------------


@pytest.fixture
def merged(bare, tmp_path):
    """A clone of a remote whose main has a v1.4.2 tag and three PRs merged since: squash, merge commit, and rebase."""
    seed = clone(bare, tmp_path / "seed")
    (seed / "VERSION").write_text("1.4.2\n")
    commit_all(seed, "chore(release): v1.4.2 [skip ci]")
    git(seed, "tag", "-a", "v1.4.2", "-m", "v1.4.2")
    _commit(seed, "fix: squash merged (#21)")
    git(seed, "checkout", "-q", "-b", "feat/merge")
    _commit(seed, "feat: merge-committed work, citing #21")
    git(seed, "checkout", "-q", "main")
    git(seed, "merge", "-q", "--no-ff", "feat/merge", "-m", "Merge pull request #22 from example/feat-merge")
    rebased = _commit(seed, "feat: rebase merged")
    _commit(seed, "docs(changelog): fold fragments [skip ci]")
    git(seed, "push", "-q", "--follow-tags", "origin", "main")
    return clone(bare, tmp_path / "work"), rebased


def _outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def test_the_cli_aggregates_labels_through_gh(merged, fake_gh, tmp_path, monkeypatch, capsys):
    work, rebased = merged
    fake_gh.pr(21, "version:patch")
    fake_gh.pr(22, "version:minor", "skip version")
    fake_gh.commit_pr(rebased, 23, "version:minor")
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert rp.main(["--current-version", "1.4.2", "--repo", str(work)]) == 0
    assert _outputs(out) == {"release": "true", "bump": "minor", "version": "1.5.0", "previous": "1.4.2"}
    commands = fake_gh.commands()
    assert ["pr", "view", "21", "--repo", "example/widgets", "--json", "number,state,labels"] in commands
    assert ["pr", "view", "22", "--repo", "example/widgets", "--json", "number,state,labels"] in commands
    assert ["api", f"repos/example/widgets/commits/{rebased}/pulls"] in commands
    assert len(commands) == 4, "one read per PR subject, one per other first-parent commit"
    assert "#22: skip version" in capsys.readouterr().out


def test_the_cli_releases_nothing_without_labels(merged, fake_gh, tmp_path, monkeypatch):
    work, _ = merged
    fake_gh.pr(21)
    fake_gh.pr(22, "documentation")
    out = tmp_path / "out"
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert rp.main(["--current-version", "1.4.2", "--repo", str(work)]) == 0
    assert _outputs(out) == {"release": "false", "bump": "none", "version": "", "previous": "1.4.2"}
    assert "since v1.4.2" in summary.read_text()


def test_the_cli_warns_on_a_failed_read_and_carries_on(merged, fake_gh, tmp_path, monkeypatch, capsys):
    work, rebased = merged
    fake_gh.pr(22, "version:patch")
    fake_gh.state["api_fail"] = [rebased]
    fake_gh.save()
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert rp.main(["--current-version", "1.4.2", "--repo", str(work)]) == 0
    err = capsys.readouterr().err
    assert "::warning::couldn't read #21" in err and f"::warning::couldn't read the pull request behind {rebased[:12]}" in err
    assert _outputs(out)["version"] == "1.4.3"


def test_the_cli_honors_a_tag_prefix(merged, fake_gh, tmp_path, monkeypatch):
    work, _ = merged
    git(work, "tag", "sdk-1.4.2", "HEAD~3")
    fake_gh.pr(21, "version:major")
    fake_gh.pr(22, "version:patch")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    assert rp.main(["--current-version", "1.4.2", "--tag-prefix", "sdk-", "--repo", str(work)]) == 0
    assert _outputs(tmp_path / "out")["version"] == "1.4.3", "#21 merged before sdk-1.4.2, so only #22 counts"


def test_the_cli_refuses_a_bad_current_version(merged, fake_gh, capsys):
    work, _ = merged
    assert rp.main(["--current-version", "v1.4.2", "--repo", str(work), "--version-type", "patch"]) == 1
    assert "isn't X.Y.Z" in capsys.readouterr().err


def test_the_cli_refuses_auto_without_a_token(merged, monkeypatch, capsys):
    work, _ = merged
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/widgets")
    assert rp.main(["--current-version", "1.4.2", "--repo", str(work)]) == 1
    assert "github-token" in capsys.readouterr().err
