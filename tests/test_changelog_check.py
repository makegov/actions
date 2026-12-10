from __future__ import annotations

import json
import re
import subprocess
import urllib.error
from pathlib import Path

import changelog_check as cc
import pytest
from changelog_fold import Root

ROOT = [Root("changelog.d", "CHANGELOG.md")]
TWO_ROOTS = [Root("changelog.d", "CHANGELOG.md"), Root("docs/changelog.d", "docs/CHANGELOG.md")]
EXEMPT = re.compile(cc.DEFAULT_EXEMPT)
GOOD = "### Fixed\n\n- **x**\n"
BRANCH = "feat/thing"


def _check(changes: list[tuple[str, str]], *, files: dict[str, str] | None = None, on_base: set[str] = frozenset(), roots=ROOT, **kw) -> cc.Verdict:
    files = files if files is not None else {p: GOOD for _, p in changes if p.endswith(".md")}
    return cc.evaluate([cc.Change(s, p) for s, p in changes], branch=kw.pop("branch", BRANCH), roots=roots, exempt=kw.pop("exempt", EXEMPT), on_base=lambda p: p in on_base, read=files.get, **kw)


def test_source_with_a_fragment_passes():
    assert _check([("M", "src/app.py"), ("A", "changelog.d/feat-thing.md")]).ok


def test_source_without_a_fragment_fails_and_names_the_path():
    v = _check([("M", "src/app.py")])
    assert len(v.errors) == 1 and "Add changelog.d/feat-thing.md" in v.errors[0] and "src/app.py" in v.errors[0]


def test_a_two_root_repo_offers_both_folders():
    v = _check([("M", "src/app.py")], roots=TWO_ROOTS)
    assert "Add changelog.d/feat-thing.md or docs/changelog.d/feat-thing.md" in v.errors[0]


def test_the_public_folder_alone_satisfies_the_check():
    assert _check([("M", "src/api.py"), ("A", "docs/changelog.d/feat-thing.md")], roots=TWO_ROOTS).ok


@pytest.mark.parametrize("paths", [["docs/guide.md"], [".github/workflows/ci.yml", "README.md"], ["vendor/pkg/x.py", "uv.lock"], ["changelog.d/feat-thing.md"], []])
def test_exempt_only_changes_need_no_fragment(paths):
    assert _check([("M", p) for p in paths]).ok


def test_a_custom_exempt_list_replaces_the_default():
    assert _check([("M", "jobs/shared/paths.py")], exempt=re.compile(r"^jobs/shared/paths\.py$")).ok
    assert not _check([("M", ".github/workflows/ci.yml")], exempt=re.compile(r"^jobs/")).ok


@pytest.mark.parametrize(("changelog", "folder"), [("CHANGELOG.md", "changelog.d"), ("docs/CHANGELOG.md", "docs/changelog.d")])
def test_a_direct_changelog_edit_is_refused(changelog, folder):
    v = _check([("M", "src/app.py"), ("M", changelog), ("A", f"{folder}/feat-thing.md")], roots=TWO_ROOTS)
    assert v.errors == [f"{changelog} is edited directly. Put the entry in {folder}/feat-thing.md instead; the fold moves it into {changelog} when this PR merges. To correct a bullet already in {changelog}, label the PR `changelog: correction`."]


def test_a_docs_only_direct_edit_is_still_refused():
    assert not _check([("M", "CHANGELOG.md")]).ok


@pytest.mark.parametrize("author", ["release-bot[bot]", "app/release-bot", "Release-Bot"])
def test_an_allowlisted_bot_may_edit_the_changelog_and_that_counts_as_the_entry(author):
    v = _check([("M", "src/version.py"), ("M", "CHANGELOG.md")], author=author, bot_allowlist=["release-bot[bot]"])
    assert v.ok and "bot allowlist" in v.notes[0]


def test_the_allowlist_doesnt_cover_other_authors():
    assert not _check([("M", "CHANGELOG.md")], author="octocat", bot_allowlist=["release-bot[bot]"]).ok


def test_an_exempt_author_needs_no_fragment_but_still_cant_edit_the_changelog():
    assert _check([("M", "uv.lock"), ("M", "pyproject.toml")], author="dependabot[bot]", exempt_authors=["dependabot[bot]"]).ok
    assert not _check([("M", "CHANGELOG.md")], author="dependabot[bot]", exempt_authors=["dependabot[bot]"]).ok


@pytest.mark.parametrize("changelog", ["CHANGELOG.md", "docs/CHANGELOG.md"])
def test_the_correction_label_allows_a_direct_edit_with_a_notice(changelog):
    v = _check([("M", changelog)], roots=TWO_ROOTS, correction=True)
    assert v.ok and v.notes == [f"{changelog} is edited directly, which the `changelog: correction` label allows"]


def test_a_correction_still_needs_the_fragment_when_source_changed():
    assert not _check([("M", "src/app.py"), ("M", "CHANGELOG.md")], correction=True).ok
    assert _check([("M", "src/app.py"), ("M", "CHANGELOG.md"), ("A", "changelog.d/feat-thing.md")], correction=True).ok


def test_a_correction_still_validates_the_fragment():
    v = _check([("M", "CHANGELOG.md"), ("A", "changelog.d/thing.md")], correction=True)
    assert v.errors == ["changelog.d/thing.md isn't named after this branch. Name it changelog.d/feat-thing.md."]


def test_a_custom_correction_label_is_named_in_the_error_and_the_notice():
    assert "label the PR `fix-changelog`" in _check([("M", "CHANGELOG.md")], correction_label="fix-changelog").errors[0]
    assert "`fix-changelog` label allows" in _check([("M", "CHANGELOG.md")], correction=True, correction_label="fix-changelog").notes[0]


def test_a_fragment_not_named_after_the_branch_is_refused():
    v = _check([("M", "src/app.py"), ("A", "changelog.d/thing.md")])
    assert v.errors == ["changelog.d/thing.md isn't named after this branch. Name it changelog.d/feat-thing.md."]


def test_a_fragment_name_already_on_the_base_branch_is_refused():
    v = _check([("M", "src/app.py"), ("M", "changelog.d/feat-thing.md")], on_base={"changelog.d/feat-thing.md"})
    assert len(v.errors) == 1 and "already exists on main" in v.errors[0] and "differently named branch" in v.errors[0]


def test_a_malformed_fragment_reports_the_folds_problems():
    v = _check([("M", "src/app.py"), ("A", "changelog.d/feat-thing.md")], files={"changelog.d/feat-thing.md": "### Improvements\n\n* x\n"})
    assert any("unknown section `### Improvements`" in e for e in v.errors) and any("not `* `" in e for e in v.errors)


@pytest.mark.parametrize("path", ["changelog.d/feat-thing.txt", "changelog.d/sub/feat-thing.md"])
def test_only_md_files_directly_in_the_folder_are_fragments(path):
    v = _check([("A", path)], files={})
    assert v.errors == [f"{path}: fragments are `.md` files directly in changelog.d/"]


def test_the_readme_is_never_a_fragment():
    assert not _check([("M", "src/app.py"), ("M", "changelog.d/README.md")]).ok
    assert _check([("M", "changelog.d/README.md")]).ok


def test_a_deleted_fragment_is_noted_not_failed():
    v = _check([("D", "changelog.d/old.md")])
    assert v.ok and "never reach CHANGELOG.md" in v.notes[0]


def test_an_unreadable_fragment_fails():
    assert "can't read it" in _check([("A", "changelog.d/feat-thing.md")], files={}).errors[0]


def _switched(*folders: str):
    return lambda root: root.dir in folders


def test_an_unswitched_repo_gets_the_old_check():
    unswitched = _switched()
    assert _check([("M", "src/app.py"), ("M", "CHANGELOG.md")], fragment_mode=unswitched).ok
    assert _check([("M", "docs/guide.md")], fragment_mode=unswitched).ok
    assert _check([("M", "src/api.py"), ("M", "docs/CHANGELOG.md")], roots=TWO_ROOTS, fragment_mode=unswitched).ok
    assert _check([("M", "src/app.py")], fragment_mode=unswitched).errors == ["Source files changed (src/app.py) but CHANGELOG.md isn't updated."]


def test_an_unswitched_repo_refuses_a_fragment_nothing_would_fold():
    v = _check([("M", "src/app.py"), ("A", "changelog.d/feat-thing.md")], fragment_mode=_switched())
    assert any("hasn't switched to changelog fragments" in e for e in v.errors)


def test_deleting_a_fragment_folder_readme_fails():
    v = _check([("D", "changelog.d/README.md"), ("M", "src/app.py"), ("M", "CHANGELOG.md")], fragment_mode=_switched())
    assert v.errors == ["changelog.d/README.md is deleted. It marks changelog.d/ as a fragment folder, so deleting it would quietly switch CHANGELOG.md back to direct edits. Keep it, or switch the repo back in a PR that also removes the changelog-check action."]


def test_a_half_switched_two_root_repo_names_the_missing_folder():
    v = _check([("M", "src/api.py"), ("A", "changelog.d/feat-thing.md")], roots=TWO_ROOTS, fragment_mode=_switched("changelog.d"))
    assert len(v.errors) == 1 and v.errors[0].startswith("docs/changelog.d/README.md isn't tracked") and "docs/changelog.d=docs/CHANGELOG.md out of the action's `roots`" in v.errors[0]


def test_without_a_branch_only_the_entry_is_judged():
    assert _check([("M", "src/app.py"), ("A", "changelog.d/whatever.md")], files={}, branch=None).ok
    assert not _check([("M", "src/app.py"), ("M", "CHANGELOG.md")], branch=None).ok


def test_parse_name_status_keeps_the_new_side_of_a_rename():
    assert cc.parse_name_status("M\tsrc/a.py\nR100\told.md\tchangelog.d/new.md\n\n") == [cc.Change("M", "src/a.py"), cc.Change("R", "changelog.d/new.md")]


# --- run_ci: the action's entry point ---------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def _pr_repo(tmp_path: Path, monkeypatch, *, switched: bool) -> Path:
    """A PR branch `feat/thing` checked out against a local `origin` whose main has a changelog, and `changelog.d/README.md` when `switched`."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "CHANGELOG.md").write_text("## [Unreleased]\n")
    if switched:
        (repo / "changelog.d").mkdir()
        (repo / "changelog.d" / "README.md").write_text("# Changelog fragments\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", "-b", BRANCH)
    (repo / "app.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "feat: thing")
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def pr_checkout(tmp_path, monkeypatch):
    return _pr_repo(tmp_path, monkeypatch, switched=True)


def _env(tmp_path: Path, *, payload_draft: bool = False) -> dict[str, str]:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7, "draft": payload_draft}}))
    return {"GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": "example/widgets", "GITHUB_TOKEN": "t"}


def _pr(draft: bool, labels: tuple[str, ...] = ()) -> dict:
    return {"draft": draft, "base": {"ref": "main"}, "head": {"ref": BRANCH}, "user": {"login": "octocat"}, "labels": [{"name": n} for n in labels]}


def _correct_a_released_bullet(repo: Path) -> None:
    (repo / "changelog.d" / "feat-thing.md").write_text(GOOD)
    (repo / "CHANGELOG.md").write_text("## [Unreleased]\n\n## [1.0.0]\n\n### Fixed\n\n- **corrected**\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "correct a bullet")


def test_a_draft_is_read_from_the_api_not_the_payload(pr_checkout, tmp_path, capsys):
    assert cc.run_ci(_env(tmp_path, payload_draft=False), fetch=lambda *_a: _pr(draft=True)) == 0
    assert "is a draft" in capsys.readouterr().out


def test_a_stale_draft_flag_in_the_payload_doesnt_skip_the_check(pr_checkout, tmp_path, capsys):
    assert cc.run_ci(_env(tmp_path, payload_draft=True), fetch=lambda *_a: _pr(draft=False)) == 1
    assert "no changelog fragment" in capsys.readouterr().err


def test_ci_passes_once_the_fragment_is_committed(pr_checkout, tmp_path):
    (pr_checkout / "changelog.d" / "feat-thing.md").write_text(GOOD)
    _git(pr_checkout, "add", "-A")
    _git(pr_checkout, "commit", "-q", "-m", "changelog")
    assert cc.run_ci(_env(tmp_path), fetch=lambda *_a: _pr(draft=False)) == 0


def test_ci_reads_the_bot_allowlist_from_the_environment(pr_checkout, tmp_path):
    (pr_checkout / "CHANGELOG.md").write_text("## [Unreleased]\n\n### Changed\n\n- **bump**\n")
    _git(pr_checkout, "commit", "-q", "-am", "bump")
    pr = {**_pr(draft=False), "user": {"login": "release-bot[bot]"}}
    assert cc.run_ci({**_env(tmp_path), "CHANGELOG_BOT_ALLOWLIST": "release-bot[bot]"}, fetch=lambda *_a: pr) == 0
    assert cc.run_ci(_env(tmp_path), fetch=lambda *_a: pr) == 1


def test_ci_allows_a_direct_edit_on_a_pr_with_the_correction_label(pr_checkout, tmp_path, capsys):
    _correct_a_released_bullet(pr_checkout)
    assert cc.run_ci(_env(tmp_path), fetch=lambda *_a: _pr(draft=False, labels=("DX", "Changelog: Correction"))) == 0
    assert "::notice::CHANGELOG.md is edited directly, which the `changelog: correction` label allows" in capsys.readouterr().out


def test_ci_refuses_the_same_edit_without_the_label(pr_checkout, tmp_path, capsys):
    _correct_a_released_bullet(pr_checkout)
    assert cc.run_ci(_env(tmp_path), fetch=lambda *_a: _pr(draft=False, labels=("DX",))) == 1
    assert "label the PR `changelog: correction`" in capsys.readouterr().err


def test_ci_reads_a_custom_correction_label_from_the_environment(pr_checkout, tmp_path):
    _correct_a_released_bullet(pr_checkout)
    env = {**_env(tmp_path), "CHANGELOG_CORRECTION_LABEL": "fix-changelog"}
    assert cc.run_ci(env, fetch=lambda *_a: _pr(draft=False, labels=("fix-changelog",))) == 0
    assert cc.run_ci(env, fetch=lambda *_a: _pr(draft=False, labels=("changelog: correction",))) == 1


@pytest.mark.parametrize("rm", [["rm", "-q"], ["rm", "-q", "--cached"]], ids=["deleted", "untracked"])
def test_ci_fails_a_pr_that_drops_the_readme(pr_checkout, tmp_path, capsys, rm):
    _git(pr_checkout, *rm, "changelog.d/README.md")
    (pr_checkout / "CHANGELOG.md").write_text("## [Unreleased]\n\n### Fixed\n\n- **x**\n")
    _git(pr_checkout, "add", "CHANGELOG.md")
    _git(pr_checkout, "commit", "-q", "-m", "unswitch and edit")
    assert cc.run_ci(_env(tmp_path), fetch=lambda *_a: _pr(draft=False)) == 1
    assert "changelog.d/README.md is deleted" in capsys.readouterr().err


def test_ci_in_a_fresh_install_behaves_like_the_old_check(tmp_path, monkeypatch):
    """No README anywhere, as in a repo that hasn't switched: a CHANGELOG.md edit passes."""
    repo = _pr_repo(tmp_path, monkeypatch, switched=False)
    assert cc.run_ci(_env(tmp_path), fetch=lambda *_a: _pr(draft=False)) == 1
    (repo / "CHANGELOG.md").write_text("## [Unreleased]\n\n### Fixed\n\n- **x**\n")
    _git(repo, "commit", "-q", "-am", "entry")
    assert cc.run_ci(_env(tmp_path), fetch=lambda *_a: _pr(draft=False)) == 0


def test_local_check_runs_from_a_subdirectory(pr_checkout, monkeypatch):
    (pr_checkout / "changelog.d" / "feat-thing.md").write_text(GOOD)
    (pr_checkout / "sub").mkdir()
    monkeypatch.chdir(pr_checkout / "sub")
    assert cc.main(["--base", "origin/main"]) == 0


@pytest.mark.parametrize("api", ["http://api.github.com", "file:///etc/passwd", "ftp://api.github.com"])
def test_fetch_pr_refuses_a_non_https_api(api):
    with pytest.raises(ValueError, match="non-https"):
        cc.fetch_pr("example/widgets", 7, "t", api=api)


def test_an_unreadable_pr_fails_loudly(pr_checkout, tmp_path, capsys):
    def boom(*_a):
        raise urllib.error.URLError("no network")

    assert cc.run_ci(_env(tmp_path), fetch=boom) == 2
    assert "couldn't read PR #7" in capsys.readouterr().err


def test_a_non_pr_event_is_a_usage_error(tmp_path, capsys):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"ref": "refs/heads/main"}))
    assert cc.run_ci({"GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": "example/widgets"}, fetch=lambda *_a: _pr(False)) == 2


def test_a_shallow_or_missing_base_fails_with_a_hint(tmp_path, monkeypatch, capsys, git_repo):
    monkeypatch.chdir(git_repo)
    assert cc.run_ci(_env(tmp_path), fetch=lambda *_a: _pr(draft=False)) == 2
    assert "fetch-depth: 0" in capsys.readouterr().err


# --- local runs --------------------------------------------------------------


def test_local_correction_flag_allows_a_direct_edit(pr_checkout):
    _correct_a_released_bullet(pr_checkout)
    assert cc.main(["--base", "origin/main"]) == 1
    assert cc.main(["--base", "origin/main", "--correction"]) == 0


def test_local_check_sees_an_uncommitted_fragment(pr_checkout, capsys):
    assert cc.main(["--base", "origin/main"]) == 1
    (pr_checkout / "changelog.d" / "feat-thing.md").write_text(GOOD)
    assert cc.main(["--base", "origin/main"]) == 0
    assert cc.main(["--base", "origin/main", "--committed"]) == 1


def test_ci_reads_the_pr_from_an_enterprise_api(pr_checkout, tmp_path):
    seen: list[str] = []

    def fetch(_repo, _number, _token, api):
        seen.append(api)
        return _pr(draft=True)

    assert cc.run_ci({**_env(tmp_path), "GITHUB_API_URL": "https://ghe.example.com/api/v3"}, fetch=fetch) == 0
    assert seen == ["https://ghe.example.com/api/v3"]


def test_ci_without_a_token_is_refused_before_reading_the_pr(pr_checkout, tmp_path, capsys):
    calls: list[tuple] = []
    env = {k: v for k, v in _env(tmp_path).items() if k != "GITHUB_TOKEN"}
    assert cc.run_ci(env, fetch=lambda *a: calls.append(a) or _pr(draft=False)) == 2
    assert "github-token is required" in capsys.readouterr().err and calls == []
