from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import release_cut as rc
from conftest import clone, commit_all, git

KEEP = """# Changelog

## [Unreleased]

### Added

- **Widgets**: a new resource.

### Changed

### Fixed

- **A fix**
  with a continuation line.

### Internal / Infra

<!-- nothing yet -->

## [1.4.2] - 2026-11-01

### Fixed

- **An old fix**
"""

EM_DASH = "## [{version}] — {date}"


def _grad(text: str, version: str = "1.5.0", template: str = rc.DEFAULT_HEADING, date: str = "2026-12-10") -> rc.Graduation:
    return rc.graduate(text, version=version, tag=f"v{version}", template=template, date=date)


def test_graduation_moves_the_entries_and_drops_empty_subsections():
    grad = _grad(KEEP)
    assert grad.text == """# Changelog

## [Unreleased]

## [1.5.0] - 2026-12-10

### Added

- **Widgets**: a new resource.

### Fixed

- **A fix**
  with a continuation line.

## [1.4.2] - 2026-11-01

### Fixed

- **An old fix**
"""
    assert grad.notes == "### Added\n\n- **Widgets**: a new resource.\n\n### Fixed\n\n- **A fix**\n  with a continuation line.\n"


def test_an_unreleased_with_no_bullets_is_refused():
    text = "# Changelog\n\n## [Unreleased]\n\n### Added\n\n### Fixed\n\n<!-- placeholder -->\n\n## [1.4.2] - 2026-11-01\n\n### Fixed\n\n- **x**\n"
    with pytest.raises(rc.CutError, match="has no entries"):
        _grad(text)


def test_prose_without_bullets_is_still_no_entries():
    with pytest.raises(rc.CutError, match="has no entries"):
        _grad("## [Unreleased]\n\nNothing to see.\n\n## [1.0.0]\n")


@pytest.mark.parametrize(
    "existing",
    ["## [1.5.0] - 2026-12-10", "## [1.5.0] - 2026-11-30", "## [1.5.0] — 2026-11-30", "## [1.5.0]"],
)
def test_an_existing_heading_for_the_version_is_refused(existing):
    text = f"## [Unreleased]\n\n### Fixed\n\n- **x**\n\n{existing}\n\n### Fixed\n\n- **y**\n"
    with pytest.raises(rc.CutError, match="already exists"):
        _grad(text)


def test_a_similar_version_is_not_mistaken_for_this_one():
    text = "## [Unreleased]\n\n### Fixed\n\n- **x**\n\n## [11.5.0] - 2026-01-01\n\n## [1.5.0-rc1] - 2026-01-01\n"
    assert "## [1.5.0] - 2026-12-10" in _grad(text).text


def test_a_custom_heading_with_an_em_dash():
    text = "## [Unreleased]\n\n### Fixed\n\n- **x**\n\n## [0.4.0] — 2026-10-29\n\n### Fixed\n\n- **y**\n"
    assert _grad(text, "0.5.0", EM_DASH).text == "## [Unreleased]\n\n## [0.5.0] — 2026-12-10\n\n### Fixed\n\n- **x**\n\n## [0.4.0] — 2026-10-29\n\n### Fixed\n\n- **y**\n"


def test_a_custom_heading_refuses_its_own_version_on_another_date():
    text = "## [Unreleased]\n\n### Fixed\n\n- **x**\n\n## v0.5.0 (2026-11-01)\n"
    with pytest.raises(rc.CutError, match="already exists"):
        _grad(text, "0.5.0", "## {tag} ({date})")


def test_crate_blocks_and_flat_folded_sections_both_graduate():
    """A crate block with one empty and one filled `####`, an all-empty crate block, then a flat `### Added` the fold appended after them."""
    text = """# Changelog

## [Unreleased]

### `widgets`

#### Added

#### Fixed

- **Crate fix**

### `widgets-webhooks`

#### Added

#### Changed

### Added

- **Folded from a fragment**

## [0.4.0] — 2026-10-29

### `widgets`

#### Added

- **Old**
"""
    grad = _grad(text, "0.5.0", EM_DASH)
    assert grad.text == """# Changelog

## [Unreleased]

## [0.5.0] — 2026-12-10

### `widgets`

#### Fixed

- **Crate fix**

### Added

- **Folded from a fragment**

## [0.4.0] — 2026-10-29

### `widgets`

#### Added

- **Old**
"""
    assert grad.notes.startswith("### `widgets`\n\n#### Fixed\n")


def test_a_bullet_at_any_depth_counts():
    text = "## [Unreleased]\n\n### crate\n\n#### Fixed\n\n- **deep**\n\n## [0.1.0]\n"
    assert "## [0.2.0] - 2026-12-10\n\n### crate\n\n#### Fixed\n\n- **deep**\n" in _grad(text, "0.2.0").text


def test_content_before_the_first_subsection_is_kept():
    text = "## [Unreleased]\n\n- **A loose bullet**\n\n### Added\n\n## [1.0.0]\n"
    assert _grad(text).text == "## [Unreleased]\n\n## [1.5.0] - 2026-12-10\n\n- **A loose bullet**\n\n## [1.0.0]\n"


def test_the_bare_unreleased_form_graduates():
    assert _grad("## Unreleased\n\n### Fixed\n\n- **x**\n").text == "## Unreleased\n\n## [1.5.0] - 2026-12-10\n\n### Fixed\n\n- **x**\n"


def test_crlf_stays_crlf():
    text = "## [Unreleased]\r\n\r\n### Fixed\r\n\r\n- **x**\r\n\r\n## [1.0.0]\r\n"
    assert _grad(text).text == "## [Unreleased]\r\n\r\n## [1.5.0] - 2026-12-10\r\n\r\n### Fixed\r\n\r\n- **x**\r\n\r\n## [1.0.0]\r\n"


def test_headings_in_fenced_code_stay_put():
    text = "## [Unreleased]\n\n### Fixed\n\n- **x**, for example:\n\n  ```\n  ## [1.5.0] - 2026-12-10\n  ### Empty\n  ```\n\n## [1.0.0]\n"
    assert "  ```\n  ## [1.5.0] - 2026-12-10\n  ### Empty\n  ```\n" in _grad(text).text


@pytest.mark.parametrize(("text", "problem"), [("# Changelog\n\n## [1.0.0]\n", "no `## [Unreleased]`"), ("## [Unreleased]\n\n- x\n\n## Unreleased\n", "2 Unreleased headings")])
def test_the_unreleased_heading_must_exist_exactly_once(text, problem):
    with pytest.raises(rc.CutError, match=problem.replace("[", r"\[").replace("]", r"\]")):
        _grad(text)


@pytest.mark.parametrize(("template", "problem"), [("### [{version}]", "must be a `## ` heading"), ("## Release - {date}", "names neither")])
def test_a_bad_heading_template_is_refused(template, problem):
    with pytest.raises(rc.CutError, match=problem):
        _grad(KEEP, template=template)


# --- against a fake remote ---------------------------------------------------


@pytest.fixture
def origin(bare, tmp_path):
    """A remote whose main has a released v1.4.2, then a merged PR whose fold is staged in the work clone."""
    seed = clone(bare, tmp_path / "seed")
    (seed / "VERSION").write_text("1.4.2\n")
    (seed / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n## [1.4.2] - 2026-11-01\n\n### Fixed\n\n- **An old fix**\n")
    commit_all(seed, "chore(release): v1.4.2 [skip ci]")
    git(seed, "tag", "-a", "v1.4.2", "-m", "v1.4.2")
    git(seed, "push", "-q", "--follow-tags", "origin", "main")
    return bare


@pytest.fixture
def work(origin, tmp_path):
    repo = clone(origin, tmp_path / "work")
    (repo / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n### Added\n\n- **Widgets**\n\n## [1.4.2] - 2026-11-01\n\n### Fixed\n\n- **An old fix**\n")
    (repo / "VERSION").write_text("1.5.0\n")
    return repo


def _cut(work: Path, *extra: str) -> int:
    return rc.main(["--repo", str(work), "--date", "2026-12-10", *extra])


def _outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def test_a_release_commits_tags_pushes_releases_and_dispatches(work, origin, fake_gh, tmp_path, monkeypatch):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert _cut(work, "--release", "true", "--version", "1.5.0", "--branch", "main", "--dispatch", "publish.yml\n", "--dispatch-main", "docs-dispatch.yml\nsite.yml") == 0
    assert git(origin, "log", "-1", "--format=%an <%ae>%n%s", "main").splitlines() == [f"{rc.BOT_NAME} <{rc.BOT_EMAIL}>", "chore(release): v1.5.0 [skip ci]"]
    assert git(origin, "cat-file", "-t", "v1.5.0").strip() == "tag", "annotated"
    assert git(origin, "rev-parse", "v1.5.0^{commit}") == git(origin, "rev-parse", "main")
    assert git(origin, "show", "main:VERSION") == "1.5.0\n", "git add -u stages the caller's bump"
    assert "## [Unreleased]\n\n## [1.5.0] - 2026-12-10\n\n### Added\n\n- **Widgets**\n\n## [1.4.2]" in git(origin, "show", "main:CHANGELOG.md")
    calls = fake_gh.calls
    assert [c["args"] for c in calls] == [
        ["release", "create", "v1.5.0", "--title", "v1.5.0", "--notes-file", calls[0]["args"][6], "--verify-tag", "--repo", "example/widgets"],
        ["workflow", "run", "publish.yml", "--ref", "v1.5.0", "--repo", "example/widgets"],
        ["workflow", "run", "docs-dispatch.yml", "--ref", "main", "--repo", "example/widgets"],
        ["workflow", "run", "site.yml", "--ref", "main", "--repo", "example/widgets"],
    ]
    assert calls[0]["notes"] == "### Added\n\n- **Widgets**\n\n**Full changelog:** https://github.com/example/widgets/compare/v1.4.2...v1.5.0\n"
    assert _outputs(out) == {"tag": "v1.5.0", "committed": "true"}


def test_the_first_release_has_no_compare_link(bare, tmp_path, fake_gh):
    repo = clone(bare, tmp_path / "first")
    (repo / "CHANGELOG.md").write_text("## [Unreleased]\n\n### Added\n\n- **Everything**\n")
    commit_all(repo, "initial commit")
    git(repo, "push", "-q", "origin", "main")
    assert _cut(repo, "--release", "true", "--version", "0.1.0", "--branch", "main") == 0
    assert fake_gh.calls[0]["notes"] == "### Added\n\n- **Everything**\n"


def test_the_branch_defaults_to_the_repositorys_default_branch(work, origin, fake_gh, tmp_path, monkeypatch):
    git(work, "checkout", "-q", "-b", "detached-work")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"repository": {"default_branch": "main"}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    assert _cut(work, "--release", "true", "--version", "1.5.0") == 0
    assert git(origin, "log", "-1", "--format=%s", "main").strip() == "chore(release): v1.5.0 [skip ci]"


def test_a_moved_branch_pushes_neither_the_commit_nor_the_tag(work, origin, fake_gh, tmp_path):
    other = clone(origin, tmp_path / "other")
    (other / "late.txt").write_text("merged mid-run\n")
    commit_all(other, "fix: late (#30)")
    git(other, "push", "-q", "origin", "main")
    head = git(origin, "rev-parse", "main")
    assert _cut(work, "--release", "true", "--version", "1.5.0", "--branch", "main", "--dispatch", "publish.yml") == 3
    assert git(origin, "rev-parse", "main") == head
    assert git(origin, "tag", "--list", "v1.5.0") == ""
    assert fake_gh.calls == [], "nothing is released or dispatched after a refused push"


def test_an_existing_tag_is_refused_with_nothing_written(work, fake_gh, capsys):
    git(work, "tag", "v1.5.0")
    before = (work / "CHANGELOG.md").read_text()
    assert _cut(work, "--release", "true", "--version", "1.5.0", "--branch", "main") == 1
    assert "tag v1.5.0 already exists" in capsys.readouterr().err
    assert (work / "CHANGELOG.md").read_text() == before
    assert git(work, "log", "-1", "--format=%s").strip() == "chore(release): v1.4.2 [skip ci]"


def test_an_empty_unreleased_is_refused_with_nothing_written(origin, tmp_path, fake_gh, capsys):
    repo = clone(origin, tmp_path / "empty")
    assert _cut(repo, "--release", "true", "--version", "1.4.3", "--branch", "main") == 1
    assert "has no entries" in capsys.readouterr().err
    assert git(repo, "status", "--porcelain") == "" and fake_gh.calls == []


def test_a_failed_release_still_dispatches_and_fails_the_run(work, origin, fake_gh, monkeypatch, capsys):
    fake_gh.fail("release", "HTTP 502")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert _cut(work, "--release", "true", "--version", "1.5.0", "--branch", "main", "--dispatch", "publish.yml") == 1
    assert git(origin, "tag", "--list", "v1.5.0").strip() == "v1.5.0"
    assert ["workflow", "run", "publish.yml", "--ref", "v1.5.0", "--repo", "example/widgets"] in fake_gh.commands()
    assert "::error::gh release create v1.5.0 failed: HTTP 502" in capsys.readouterr().err


def test_a_custom_heading_tag_prefix_and_changelog(origin, tmp_path, fake_gh):
    repo = clone(origin, tmp_path / "custom")
    (repo / "docs").mkdir()
    (repo / "docs" / "HISTORY.md").write_text("## [Unreleased]\n\n### Fixed\n\n- **x**\n")
    commit_all(repo, "add history")
    assert _cut(repo, "--release", "true", "--version", "2.0.0", "--branch", "main", "--tag-prefix", "sdk-", "--changelog", "docs/HISTORY.md", "--heading", EM_DASH) == 0
    assert git(origin, "show", "main:docs/HISTORY.md") == "## [Unreleased]\n\n## [2.0.0] — 2026-12-10\n\n### Fixed\n\n- **x**\n"
    assert git(origin, "tag", "--list", "sdk-*").split() == ["sdk-2.0.0"]


def test_without_a_release_the_fold_is_committed_and_pushed(origin, tmp_path, fake_gh, monkeypatch):
    repo = clone(origin, tmp_path / "fold")
    (repo / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- **folded**\n\n## [1.4.2] - 2026-11-01\n")
    (repo / "untracked.txt").write_text("left alone\n")
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert _cut(repo, "--release", "false", "--branch", "main", "--dispatch", "publish.yml", "--dispatch-main", "docs-dispatch.yml") == 0
    assert git(origin, "log", "-1", "--format=%an%n%s", "main").splitlines() == [rc.BOT_NAME, "docs(changelog): fold fragments [skip ci]"]
    assert git(origin, "ls-tree", "--name-only", "main").split() == ["CHANGELOG.md", "VERSION"]
    assert git(origin, "tag", "--list").split() == ["v1.4.2"]
    assert fake_gh.commands() == [["workflow", "run", "docs-dispatch.yml", "--ref", "main", "--repo", "example/widgets"]]
    assert _outputs(out) == {"tag": "", "committed": "true"}


def test_without_a_release_or_a_change_nothing_happens(origin, tmp_path, fake_gh, monkeypatch):
    repo = clone(origin, tmp_path / "idle")
    head = git(origin, "rev-parse", "main")
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert _cut(repo, "--release", "false", "--branch", "main", "--dispatch-main", "docs-dispatch.yml") == 0
    assert git(origin, "rev-parse", "main") == head and fake_gh.calls == []
    assert _outputs(out) == {"tag": "", "committed": "false"}


def test_a_shallow_checkout_is_refused(origin, tmp_path, fake_gh, capsys):
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{origin}", str(shallow)], check=True)
    assert _cut(shallow, "--release", "false", "--branch", "main") == 1
    assert "fetch-depth: 0" in capsys.readouterr().err


def test_release_must_be_true_or_false(work):
    with pytest.raises(SystemExit) as e:
        _cut(work, "--release", "maybe")
    assert e.value.code == 2


def test_a_release_needs_a_version(work, capsys):
    assert _cut(work, "--release", "true") == 2
    assert "needs --version" in capsys.readouterr().err


def test_dispatch_lists_skip_blank_lines_and_comments():
    assert rc._split_list("publish.yml\n\n  # not yet: docs.yml\n release.yml \n") == ["publish.yml", "release.yml"]


@pytest.mark.parametrize("release", ["true", "false"])
def test_no_token_is_refused_before_anything_is_written(work, origin, fake_gh, monkeypatch, capsys, release):
    monkeypatch.delenv("GH_TOKEN")
    head = git(origin, "rev-parse", "main")
    before = (work / "CHANGELOG.md").read_text()
    assert _cut(work, "--release", release, "--version", "1.5.0", "--branch", "main", "--dispatch-main", "docs-dispatch.yml") == 2
    assert "github-token is required" in capsys.readouterr().err
    assert git(origin, "rev-parse", "main") == head and git(origin, "tag", "--list").split() == ["v1.4.2"]
    assert (work / "CHANGELOG.md").read_text() == before and git(work, "log", "-1", "--format=%s").strip() == "chore(release): v1.4.2 [skip ci]"
    assert git(work, "tag", "--list").split() == ["v1.4.2"] and fake_gh.calls == []
