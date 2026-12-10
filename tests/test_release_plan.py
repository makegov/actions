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
    """PRs by number (None for one that never merged) and PRs by commit, recording each read."""

    def __init__(self):
        super().__init__("example/widgets")
        self.prs: dict[int, rp.PullRequest | None] = {}
        self.commits: dict[str, list[rp.PullRequest]] = {}
        self.reads: list[str] = []

    def merged(self, number: int, sha: str, *labels: str) -> rp.PullRequest:
        pr = rp.PullRequest(number, labels, sha)
        self.prs[number] = pr
        self.commits[sha] = [pr]
        return pr

    def pull_request(self, number):
        self.reads.append(f"pr {number}")
        if number not in self.prs:
            raise rp.PlanError("no pull requests found")
        return self.prs[number]

    def pulls_for_commit(self, sha):
        self.reads.append(f"commit {sha[:7]}")
        return self.commits.get(sha, [])


def _plan(repo: Path, github: rp.GitHub | None, *, version_type: str = "auto", current: str = "1.4.2") -> tuple[rp.Plan, list[str]]:
    warnings: list[str] = []
    return rp.plan(repo, current=current, version_type=version_type, prefix="v", github=github, warn=warnings.append), warnings


def test_the_highest_label_since_the_last_tag_wins(history):
    gh = FakeGitHub()
    gh.merged(1, _commit(history, "feat: before the tag (#1)"), "version:major")
    git(history, "tag", "v1.4.2")
    gh.merged(2, _commit(history, "fix: a (#2)"), "version:patch")
    gh.merged(3, _commit(history, "feat: b (#3)"), "version:minor", "enhancement")
    gh.merged(4, _commit(history, "docs: c (#4)"))
    plan, warnings = _plan(history, gh)
    assert (plan.release, plan.bump, plan.version, plan.previous) == (True, "minor", "1.5.0", "1.4.2")
    assert plan.tally == ["#2: patch", "#3: minor", "#4: none"] and warnings == []


def test_a_squash_subject_confirmed_by_its_merge_commit_needs_one_read(history):
    git(history, "tag", "v1.4.2")
    gh = FakeGitHub()
    gh.merged(2, _commit(history, "fix: a (#2)"), "version:patch")
    plan, _ = _plan(history, gh)
    assert plan.version == "1.4.3" and gh.reads == ["pr 2"]


def test_a_merge_commit_subject_is_confirmed_the_same_way(history):
    git(history, "tag", "v1.4.2")
    git(history, "checkout", "-q", "-b", "feature")
    _commit(history, "feat: work")
    git(history, "checkout", "-q", "main")
    git(history, "merge", "-q", "--no-ff", "feature", "-m", "Merge pull request #9 from example/feature")
    gh = FakeGitHub()
    gh.merged(9, git(history, "rev-parse", "HEAD").strip(), "version:minor")
    plan, _ = _plan(history, gh)
    assert plan.version == "1.5.0" and gh.reads == ["pr 9"]


def test_a_rebased_commit_citing_an_issue_counts_its_real_pr(history):
    """`gh pr view 112` fails because #112 is an issue; the commit's own PR is looked up instead."""
    git(history, "tag", "v1.4.2")
    sha = _commit(history, "Fix the parser (#112)")
    gh = FakeGitHub()
    gh.commits[sha] = [rp.PullRequest(120, ("version:minor",), "f" * 40)]
    plan, warnings = _plan(history, gh)
    assert plan.version == "1.5.0" and plan.tally == ["#120: minor"] and warnings == []
    assert gh.reads == ["pr 112", f"commit {sha[:7]}"]


def test_a_rebased_commit_citing_an_older_pr_doesnt_count_that_pr(history):
    gh = FakeGitHub()
    gh.merged(5, _commit(history, "feat: the old one (#5)"), "version:major")
    git(history, "tag", "v1.4.2")
    sha = _commit(history, "fix: follow up on the old one (#5)")
    gh.commits[sha] = [rp.PullRequest(130, ("version:patch",), "e" * 40)]
    plan, _ = _plan(history, gh)
    assert (plan.bump, plan.tally) == ("patch", ["#130: patch"])


def test_a_pr_cited_twice_since_the_tag_counts_once(history):
    git(history, "tag", "v1.4.2")
    gh = FakeGitHub()
    gh.merged(6, _commit(history, "feat: six (#6)"), "version:minor")
    sha = _commit(history, "fix: more on six (#6)")
    gh.commits[sha] = [rp.PullRequest(7, ("version:patch",), sha)]
    plan, _ = _plan(history, gh)
    assert plan.tally == ["#6: minor", "#7: patch"]
    assert gh.reads.count("pr 6") == 1, "a PR read once is cached"


def test_skip_version_drops_one_pr_not_the_run(history):
    git(history, "tag", "v1.4.2")
    gh = FakeGitHub()
    gh.merged(2, _commit(history, "feat: big (#2)"), "version:major", "skip version")
    gh.merged(3, _commit(history, "fix: small (#3)"), "version:patch")
    plan, _ = _plan(history, gh)
    assert (plan.bump, plan.version) == ("patch", "1.4.3")
    assert "#2: skip version" in plan.tally


def test_no_label_means_no_release(history):
    git(history, "tag", "v1.4.2")
    gh = FakeGitHub()
    gh.merged(2, _commit(history, "fix: unlabeled (#2)"), "bug")
    _commit(history, "docs(changelog): fold fragments [skip ci]")
    plan, _ = _plan(history, gh)
    assert (plan.release, plan.bump, plan.version, plan.previous) == (False, "none", "", "1.4.2")


def test_nothing_merged_since_the_tag_means_no_release(history):
    git(history, "tag", "v1.4.2")
    plan, _ = _plan(history, FakeGitHub())
    assert not plan.release and plan.last_tag == "v1.4.2"


def test_without_a_tag_every_pr_in_history_counts(history):
    gh = FakeGitHub()
    gh.merged(1, _commit(history, "feat: first (#1)"), "version:minor")
    plan, _ = _plan(history, gh, current="0.1.0")
    assert (plan.version, plan.last_tag) == ("0.2.0", None)


def test_a_major_label_before_one_point_oh_gives_one_point_oh(history):
    git(history, "tag", "v0.4.0")
    gh = FakeGitHub()
    gh.merged(2, _commit(history, "feat!: break it (#2)"), "version:major")
    plan, _ = _plan(history, gh, current="0.4.0")
    assert plan.version == "1.0.0"


def test_an_unmerged_or_unknown_pr_falls_back_to_the_commit(history):
    git(history, "tag", "v1.4.2")
    gh = FakeGitHub()
    _commit(history, "fix: refers to an issue, not a PR (#40)")
    gh.prs[41] = None
    _commit(history, "fix: closed without merging (#41)")
    gh.merged(42, _commit(history, "fix: real (#42)"), "version:patch")
    plan, warnings = _plan(history, gh)
    assert plan.version == "1.4.3" and plan.tally == ["#42: patch"] and warnings == []


def test_a_failed_commit_lookup_is_a_warning(history):
    git(history, "tag", "v1.4.2")
    sha = _commit(history, "feat: rebased")

    class Broken(FakeGitHub):
        def pulls_for_commit(self, sha):
            raise rp.PlanError("HTTP 502")

    plan, warnings = _plan(history, Broken())
    assert not plan.release and warnings == [f"couldn't read the pull request behind {sha[:12]}, so it doesn't count toward the bump: HTTP 502"]


def test_a_commit_without_a_pr_in_its_subject_is_looked_up(history):
    """A rebase merge leaves the PR's own subjects on main, with no `(#N)`."""
    git(history, "tag", "v1.4.2")
    first = _commit(history, "feat: rebased commit one")
    second = _commit(history, "feat: rebased commit two")
    gh = FakeGitHub()
    pr = rp.PullRequest(7, ("version:minor",), second)
    gh.commits.update({first: [pr], second: [pr]})
    plan, _ = _plan(history, gh)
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
    """A clone of a remote whose main has a v1.4.2 tag and three PRs merged since (squash #21, merge commit #22, rebase), plus each one's commit."""
    seed = clone(bare, tmp_path / "seed")
    (seed / "VERSION").write_text("1.4.2\n")
    commit_all(seed, "chore(release): v1.4.2 [skip ci]")
    git(seed, "tag", "-a", "v1.4.2", "-m", "v1.4.2")
    squash = _commit(seed, "fix: squash merged (#21)")
    git(seed, "checkout", "-q", "-b", "feat/merge")
    _commit(seed, "feat: merge-committed work, citing #21")
    git(seed, "checkout", "-q", "main")
    git(seed, "merge", "-q", "--no-ff", "feat/merge", "-m", "Merge pull request #22 from example/feat-merge")
    merge = git(seed, "rev-parse", "HEAD").strip()
    rebased = _commit(seed, "feat: rebase merged, following up (#21)")
    _commit(seed, "docs(changelog): fold fragments [skip ci]")
    git(seed, "push", "-q", "--follow-tags", "origin", "main")
    return clone(bare, tmp_path / "work"), {"squash": squash, "merge": merge, "rebased": rebased}


def _outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


FIELDS = "number,state,labels,mergeCommit"


def test_the_cli_aggregates_labels_through_gh(merged, fake_gh, tmp_path, monkeypatch, capsys):
    work, sha = merged
    fake_gh.pr(21, "version:patch", merge_commit=sha["squash"])
    fake_gh.pr(22, "version:minor", "skip version", merge_commit=sha["merge"])
    fake_gh.commit_pr(sha["rebased"], 23, "version:minor")
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert rp.main(["--current-version", "1.4.2", "--repo", str(work)]) == 0
    assert _outputs(out) == {"release": "true", "bump": "minor", "version": "1.5.0", "previous": "1.4.2"}
    commands = fake_gh.commands()
    assert commands[:2] == [["pr", "view", "21", "--repo", "example/widgets", "--json", FIELDS], ["pr", "view", "22", "--repo", "example/widgets", "--json", FIELDS]]
    assert ["api", f"repos/example/widgets/commits/{sha['rebased']}/pulls"] in commands
    assert len(commands) == 4, "#21's second citation reuses the first read; the rebased and fold commits are looked up"
    assert "#22: skip version" in capsys.readouterr().out


def test_the_cli_counts_a_rebased_commits_own_pr_not_the_one_it_cites(merged, fake_gh, tmp_path, monkeypatch):
    work, sha = merged
    fake_gh.pr(21, "version:major", merge_commit=sha["squash"])
    fake_gh.pr(22, merge_commit=sha["merge"])
    fake_gh.commit_pr(sha["rebased"], 23, "version:patch")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    git(work, "tag", "v1.4.3", sha["merge"])
    assert rp.main(["--current-version", "1.4.3", "--repo", str(work)]) == 0
    assert _outputs(tmp_path / "out")["version"] == "1.4.4", "#21's version:major merged before v1.4.3"


def test_the_cli_releases_nothing_without_labels(merged, fake_gh, tmp_path, monkeypatch):
    work, sha = merged
    fake_gh.pr(21, merge_commit=sha["squash"])
    fake_gh.pr(22, "documentation", merge_commit=sha["merge"])
    out = tmp_path / "out"
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert rp.main(["--current-version", "1.4.2", "--repo", str(work)]) == 0
    assert _outputs(out) == {"release": "false", "bump": "none", "version": "", "previous": "1.4.2"}
    assert "since v1.4.2" in summary.read_text()


def test_the_cli_warns_on_a_failed_lookup_and_carries_on(merged, fake_gh, tmp_path, monkeypatch, capsys):
    work, sha = merged
    fake_gh.pr(22, "version:patch", merge_commit=sha["merge"])
    fake_gh.state["api_fail"] = [sha["rebased"]]
    fake_gh.save()
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert rp.main(["--current-version", "1.4.2", "--repo", str(work)]) == 0
    captured = capsys.readouterr()
    assert f"::warning::couldn't read the pull request behind {sha['rebased'][:12]}" in captured.err
    assert f"{sha['squash'][:12]} names #21, which didn't merge it, and no pull request did" in captured.out
    assert _outputs(out)["version"] == "1.4.3"


def test_the_cli_honors_a_tag_prefix(merged, fake_gh, tmp_path, monkeypatch):
    work, sha = merged
    git(work, "tag", "sdk-1.4.2", sha["squash"])
    fake_gh.pr(21, "version:major", merge_commit=sha["squash"])
    fake_gh.pr(22, "version:patch", merge_commit=sha["merge"])
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    assert rp.main(["--current-version", "1.4.2", "--tag-prefix", "sdk-", "--repo", str(work)]) == 0
    assert _outputs(tmp_path / "out")["version"] == "1.4.3", "#21 merged before sdk-1.4.2, so only #22 counts"


def test_the_cli_refuses_a_bad_current_version(merged, fake_gh, capsys):
    work, _ = merged
    assert rp.main(["--current-version", "v1.4.2", "--repo", str(work), "--version-type", "patch"]) == 1
    assert "isn't X.Y.Z" in capsys.readouterr().err


def test_the_cli_refuses_auto_without_a_token_before_reading_anything(merged, fake_gh, monkeypatch, capsys):
    work, _ = merged
    monkeypatch.delenv("GH_TOKEN")
    assert rp.main(["--current-version", "1.4.2", "--repo", str(work)]) == 2
    assert "github-token is required with version-type auto" in capsys.readouterr().err
    assert fake_gh.calls == []


def test_a_forced_bump_needs_no_token(merged, monkeypatch, tmp_path):
    work, _ = merged
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    assert rp.main(["--current-version", "1.4.2", "--repo", str(work), "--version-type", "minor"]) == 0
    assert _outputs(tmp_path / "out")["version"] == "1.5.0"


def test_the_stub_gh_refuses_a_token_it_wasnt_given(merged, fake_gh, tmp_path, monkeypatch, capsys):
    work, sha = merged
    fake_gh.pr(21, "version:patch", merge_commit=sha["squash"])
    monkeypatch.setenv("GH_TOKEN", "some-other-token")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    assert rp.main(["--current-version", "1.4.2", "--repo", str(work)]) == 0
    assert _outputs(tmp_path / "out")["release"] == "false"
    assert all(c.get("refused") == "token" for c in fake_gh.calls) and fake_gh.calls
    assert "Bad credentials" in capsys.readouterr().err
