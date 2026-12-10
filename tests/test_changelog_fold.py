from __future__ import annotations

import base64
import subprocess
from pathlib import Path

import changelog_fold as cf
import pytest
from conftest import clone, commit_all, git

# Built, not written out: a literal base64 credential trips GitHub's secret scanning even for a dummy token.
TOK_HEADER = "AUTHORIZATION: basic " + base64.b64encode(b"x-access-token:tok").decode()

# A changelog with a bare `## Unreleased` holding empty placeholder subsections.
PLACEHOLDERS = """# Changelog

## Unreleased

### Added

### Fixed

### Internal / Infra

## 2.29.1

### Fixed

- **An old fix**
"""

# Keep a Changelog, whose released sections put `### Removed` after `### Internal / Infra`.
HOUSE = """# Changelog

All notable changes are documented here.

## [Unreleased]

### Added

### Changed

- **An unreleased change**

### Fixed

- **An unreleased fix**

### Internal / Infra

## [1.1.0] - 2026-11-01

### Added

- **Something**

### Internal / Infra

- **Plumbing**

### Removed

- **An old thing**

## [1.0.0] - 2026-10-01

### Fixed

- **A fix**

### Internal / Infra

- **More plumbing**

### Removed

- **Another old thing**
"""

# Two batches of subsections stacked under one Unreleased heading.
STACKED = """## Unreleased

### Added

- **newest batch add**

### Fixed

- **newest batch fix**

### Added

- **older batch add**

### Internal / Infra

- **older infra**

## 1.0.0

### Fixed

- **x**
"""

FRONTMATTER = """---
title: Changelog
---

# Changelog

## [Unreleased]

### Changed

### Deprecated

## [1.0.0]

### Changed

- **x**
"""

DATED = """# Status log

## 2026-11-19

### Fixed

- **x**

## 2026-11-02

### Added

- **y**
"""

DATED_WITH_UNRELEASED = """# Notes

## Unreleased

## 2026-08-16

### Fixed

- **x**
"""


def _swap(text: str, old: str, new: str, nth: int = 1) -> str:
    """`text` with the `nth` occurrence of `old` replaced, failing loudly if there isn't one, so an edit to a fixture can't make an expectation vacuous."""
    at = -1
    for _ in range(nth):
        at = text.index(old, at + 1)
    return text[:at] + new + text[at + len(old) :]


def _frag(body: str, path: str = "changelog.d/feat-x.md") -> cf.Fragment:
    return cf.parse_fragment(body, path)


@pytest.fixture
def repo(git_repo):
    (git_repo / "CHANGELOG.md").write_text(PLACEHOLDERS, encoding="utf-8")
    commit_all(git_repo, "seed")
    return git_repo


# --- fragments ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ("### Improved\n\n- x\n", "unknown section `### Improved`"),
        ("## Added\n\n- x\n", "sections are `###` headings"),
        ("#### Added\n\n- x\n", "sections are `###` headings"),
        ("### Added\n\n- x\n\n### Added\n\n- y\n", "`### Added` appears twice"),
        ("Some intro.\n\n### Added\n\n- x\n", "text before the first `###` heading"),
        ("### Added\n\n", "`### Added` has no bullets"),
        ("### Added\n\n* x\n", "bullets start with `- `, not `* `"),
        ("### Added\n\n-\n", "empty bullet"),
        ("### Added\n\nA paragraph, not a bullet.\n", "expected a `- ` bullet"),
        ("", "no `###` sections"),
        ("<!-- never closed\n### Added\n\n- x\n", "never closed"),
    ],
)
def test_a_malformed_fragment_names_its_problem(body, problem):
    with pytest.raises(cf.FoldError) as e:
        _frag(body)
    assert any(problem in p for p in e.value.problems), e.value.problems


def test_every_problem_is_reported_at_once():
    with pytest.raises(cf.FoldError) as e:
        _frag("### Improved\n\n- x\n\n### Fixed\n\n* y\n")
    assert len(e.value.problems) == 2
    assert all(p.startswith("changelog.d/feat-x.md:") for p in e.value.problems)


def test_a_fragment_parses_into_canonical_sections():
    fragment = _frag("<!-- scaffold note -->\n\n### internal/infra\n\n- **one**\n\n- **two**\n  continued\n\n  ```\n  code\n  ```\n\n### Fixed\n\n- **three**\n")
    assert fragment.sections == [("Internal / Infra", ["- **one**", "- **two**", "  continued", "", "  ```", "  code", "  ```"]), ("Fixed", ["- **three**"])]


def test_a_crlf_fragment_parses():
    assert _frag("### Fixed\r\n\r\n- **x**\r\n").sections == [("Fixed", ["- **x**"])]


@pytest.mark.parametrize(("branch", "name"), [("feat/changelog-fold", "feat-changelog-fold.md"), ("fix/a/b", "fix-a-b.md"), ("plain", "plain.md")])
def test_fragment_name_turns_slashes_into_dashes(branch, name):
    assert cf.fragment_name(branch) == name


# --- Unreleased mode ---------------------------------------------------------


def test_empty_placeholders_are_filled():
    expected = _swap(PLACEHOLDERS, "### Fixed\n\n### Internal / Infra\n\n## 2.29.1", "### Fixed\n\n- **F**\n\n### Internal / Infra\n\n- **I**\n\n## 2.29.1")
    assert cf.fold_unreleased(PLACEHOLDERS, [_frag("### Fixed\n\n- **F**\n\n### Internal / Infra\n\n- **I**\n")]) == expected


def test_a_missing_subsection_is_created_in_canonical_order():
    expected = _swap(PLACEHOLDERS, "### Fixed\n\n### Internal / Infra\n", "### Fixed\n\n### Security\n\n- **S**\n\n### Internal / Infra\n")
    assert cf.fold_unreleased(PLACEHOLDERS, [_frag("### Security\n\n- **S**\n")]) == expected


def test_a_created_subsection_follows_the_changelogs_own_order():
    """The released sections put `### Removed` after `### Internal / Infra`; the canonical order alone would put it before `### Fixed`."""
    expected = _swap(HOUSE, "## [Unreleased]\n\n### Added\n\n", "## [Unreleased]\n\n### Added\n\n- **A**\n\n")
    expected = _swap(expected, "### Internal / Infra\n\n## [1.1.0]", "### Internal / Infra\n\n### Removed\n\n- **R**\n\n## [1.1.0]")
    assert cf.fold_unreleased(HOUSE, [_frag("### Added\n\n- **A**\n\n### Removed\n\n- **R**\n")]) == expected


def test_a_pair_the_changelog_never_shows_falls_back_to_canonical_order():
    """No section pairs `Removed` with `Security`, so the canonical order puts the new `Removed` above the new `Security`."""
    out = cf.fold_unreleased(HOUSE, [_frag("### Security\n\n- **S**\n\n### Removed\n\n- **R**\n")])
    assert "- **An unreleased fix**\n\n### Removed\n\n- **R**\n\n### Security\n\n- **S**\n\n### Internal / Infra\n\n## [1.1.0]" in out


def test_a_bullet_lands_above_the_existing_ones():
    expected = _swap(HOUSE, "### Changed\n\n- **An unreleased change**", "### Changed\n\n- **C**\n- **An unreleased change**")
    assert cf.fold_unreleased(HOUSE, [_frag("### Changed\n\n- **C**\n")]) == expected


def test_a_changelog_with_frontmatter():
    expected = _swap(FRONTMATTER, "### Changed\n\n### Deprecated", "### Changed\n\n- **C**\n\n### Deprecated")
    assert cf.fold_unreleased(FRONTMATTER, [_frag("### Changed\n\n- **C**\n", "docs/changelog.d/feat-x.md")]) == expected


def test_a_subsection_is_created_in_the_newest_batch_not_an_old_one():
    expected = _swap(STACKED, "\n\n### Added\n", "\n\n### Internal / Infra\n\n- **I**\n\n### Added\n", nth=2)
    assert cf.fold_unreleased(STACKED, [_frag("### Internal / Infra\n\n- **I**\n")]) == expected


def test_canonical_order_decides_when_the_changelog_never_says():
    before = "## [Unreleased]\n\n### Added\n\n### Deprecated\n\n## [1.0.0]\n"
    assert cf.fold_unreleased(before, [_frag("### Breaking\n\n- **B**\n")]) == "## [Unreleased]\n\n### Added\n\n### Breaking\n\n- **B**\n\n### Deprecated\n\n## [1.0.0]\n"


def test_house_order_counts_every_run():
    assert cf.house_order("## [1.0.0]\n\n### Fixed\n\n### Added\n\n## [0.9.0]\n\n### Fixed\n\n### Added\n\n### Fixed\n") == {("Fixed", "Added"): 2}
    assert cf.goes_before("Fixed", "Added", {("Fixed", "Added"): 2}) and not cf.goes_before("Fixed", "Added", {})


def test_later_fragments_land_above_earlier_ones():
    older, newer = _frag("### Fixed\n\n- **old**\n", "changelog.d/a.md"), _frag("### Fixed\n\n- **new**\n", "changelog.d/b.md")
    expected = _swap(PLACEHOLDERS, "### Fixed\n\n### Internal", "### Fixed\n\n- **new**\n- **old**\n\n### Internal")
    assert cf.fold_unreleased(PLACEHOLDERS, [older, newer]) == expected


def test_an_empty_unreleased_at_the_end_of_the_file():
    assert cf.fold_unreleased("# Changelog\n\n## [Unreleased]\n", [_frag("### Fixed\n\n- **F**\n")]) == "# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- **F**\n"


def test_crlf_changelogs_stay_crlf():
    before = "## [Unreleased]\r\n\r\n### Fixed\r\n\r\n## [1.0.0]\r\n"
    assert cf.fold_unreleased(before, [_frag("### Fixed\n\n- **F**\n")]) == "## [Unreleased]\r\n\r\n### Fixed\r\n\r\n- **F**\r\n\r\n## [1.0.0]\r\n"


def test_headings_inside_fenced_code_are_not_sections():
    before = "## [Unreleased]\n\n### Fixed\n\n- **old**\n\n  ```\n  ## [Unreleased]\n  ```\n\n## [1.0.0]\n"
    assert cf.fold_unreleased(before, [_frag("### Fixed\n\n- **F**\n")]).startswith("## [Unreleased]\n\n### Fixed\n\n- **F**\n- **old**\n")


@pytest.mark.parametrize(("text", "problem"), [("# Changelog\n\n## [1.0.0]\n", "no `## [Unreleased]`"), ("## [Unreleased]\n\n## Unreleased\n", "2 Unreleased headings")])
def test_the_unreleased_heading_must_exist_exactly_once(text, problem):
    with pytest.raises(cf.FoldError) as e:
        cf.fold_unreleased(text, [_frag("### Fixed\n\n- **F**\n")])
    assert problem in e.value.problems[0]


# --- dated mode --------------------------------------------------------------


def test_dated_opens_todays_section_above_the_newest():
    expected = _swap(DATED, "\n\n## 2026-11-19\n", "\n\n## 2026-12-01\n\n### Fixed\n\n- **F**\n\n## 2026-11-19\n")
    assert cf.fold_dated(DATED, [_frag("### Fixed\n\n- **F**\n")], "2026-12-01") == expected


def test_dated_merges_into_todays_section_when_it_exists():
    expected = _swap(DATED, "## 2026-11-19\n\n### Fixed\n\n", "## 2026-11-19\n\n### Added\n\n- **A**\n\n### Fixed\n\n- **F**\n")
    assert cf.fold_dated(DATED, [_frag("### Added\n\n- **A**\n\n### Fixed\n\n- **F**\n")], "2026-11-19") == expected


def test_dated_opens_todays_section_below_an_unreleased_placeholder():
    expected = _swap(DATED_WITH_UNRELEASED, "\n\n## 2026-08-16\n", "\n\n## 2026-12-01\n\n### Fixed\n\n- **F**\n\n## 2026-08-16\n")
    assert cf.fold_dated(DATED_WITH_UNRELEASED, [_frag("### Fixed\n\n- **F**\n")], "2026-12-01") == expected


def test_a_dated_changelog_with_no_dates_yet():
    assert cf.fold_dated("# Changelog\n\nIntro.\n", [_frag("### Fixed\n\n- **F**\n")], "2026-12-01") == "# Changelog\n\nIntro.\n\n## 2026-12-01\n\n### Fixed\n\n- **F**\n"


@pytest.mark.parametrize(("text", "mode"), [(DATED, "dated"), (DATED_WITH_UNRELEASED, "dated"), (HOUSE, "unreleased"), (PLACEHOLDERS, "unreleased"), (STACKED, "unreleased")])
def test_detect_mode(text, mode):
    assert cf.detect_mode(text) == mode


# --- planning, applying, and the CLI ------------------------------------------


def test_both_roots_fold_and_the_readme_stays(git_repo):
    (git_repo / "docs").mkdir()
    (git_repo / "CHANGELOG.md").write_text(HOUSE, encoding="utf-8")
    (git_repo / "docs" / "CHANGELOG.md").write_text(FRONTMATTER, encoding="utf-8")
    for folder in ("changelog.d", "docs/changelog.d"):
        (git_repo / folder).mkdir()
        (git_repo / folder / "README.md").write_text("# Fragments\n")
        (git_repo / folder / "feat-x.md").write_text("### Changed\n\n- **F**\n")
    commit_all(git_repo, "seed")
    assert cf.main(["--repo", str(git_repo), "--date", "2026-12-01"]) == 0
    assert "### Changed\n\n- **F**\n- **An unreleased change**" in (git_repo / "CHANGELOG.md").read_text()
    assert "### Changed\n\n- **F**\n\n### Deprecated" in (git_repo / "docs" / "CHANGELOG.md").read_text()
    assert not (git_repo / "changelog.d" / "feat-x.md").exists() and not (git_repo / "docs" / "changelog.d" / "feat-x.md").exists()
    assert (git_repo / "changelog.d" / "README.md").exists()


def test_fragment_mode_is_the_readme_not_the_folder(git_repo):
    root = cf.Root("changelog.d", "CHANGELOG.md")
    (git_repo / "changelog.d").mkdir()
    (git_repo / "changelog.d" / "feat-x.md").write_text("### Fixed\n\n- **F**\n")
    assert not cf.is_fragment_mode(git_repo, root)
    (git_repo / "changelog.d" / "README.md").write_text("# Changelog fragments\n")
    assert not cf.is_fragment_mode(git_repo, root), "present but untracked doesn't switch a repo"
    git(git_repo, "add", "changelog.d/README.md")
    assert cf.is_fragment_mode(git_repo, root)
    (git_repo / "changelog.d" / "README.md").unlink()
    assert not cf.is_fragment_mode(git_repo, root), "tracked but deleted from disk"


def test_fragment_mode_at_a_ref_reads_that_commit_not_the_checkout(repo):
    root = cf.Root("changelog.d", "CHANGELOG.md")
    (repo / "changelog.d").mkdir()
    (repo / "changelog.d" / "README.md").write_text("# Changelog fragments\n")
    git(repo, "add", "changelog.d/README.md")
    assert cf.is_fragment_mode(repo, root)
    assert not cf.is_fragment_mode(repo, root, ref="HEAD")
    commit_all(repo, "switch")
    (repo / "changelog.d" / "README.md").unlink()
    assert not cf.is_fragment_mode(repo, root)
    assert cf.is_fragment_mode(repo, root, ref="HEAD")
    assert not cf.is_fragment_mode(repo, root, ref="no-such-ref")
    assert not cf.is_file_at(repo, "HEAD", "changelog.d"), "a folder isn't a file"


def test_discover_roots_at_a_ref_reads_that_commit_not_the_checkout(repo):
    (repo / "docs").mkdir()
    (repo / "docs" / "CHANGELOG.md").write_text("## [Unreleased]\n")
    assert cf.discover_roots(repo, ref="HEAD") == [cf.Root("changelog.d", "CHANGELOG.md")]
    commit_all(repo, "public changelog")
    (repo / "CHANGELOG.md").unlink()
    assert cf.discover_roots(repo) == [cf.Root("docs/changelog.d", "docs/CHANGELOG.md")]
    assert cf.discover_roots(repo, ref="HEAD") == [cf.Root("changelog.d", "CHANGELOG.md"), cf.Root("docs/changelog.d", "docs/CHANGELOG.md")]


def test_is_fragment_mode_outside_a_git_repo_is_false(tmp_path):
    (tmp_path / "changelog.d").mkdir()
    (tmp_path / "changelog.d" / "README.md").write_text("# Changelog fragments\n")
    assert not cf.is_fragment_mode(tmp_path, cf.Root("changelog.d", "CHANGELOG.md"))


def test_folding_the_last_fragment_keeps_the_repo_in_fragment_mode(repo):
    (repo / "changelog.d").mkdir()
    (repo / "changelog.d" / "README.md").write_text("# Changelog fragments\n")
    (repo / "changelog.d" / "feat-x.md").write_text("### Fixed\n\n- **F**\n")
    commit_all(repo, "merge x")
    assert cf.fold_fragments(repo, stage=True) == ["changelog.d/feat-x.md"]
    git(repo, "commit", "-q", "-m", "fold")
    assert git(repo, "ls-files", "changelog.d").splitlines() == ["changelog.d/README.md"]
    assert cf.is_fragment_mode(repo, cf.Root("changelog.d", "CHANGELOG.md"))


def test_fold_fragments_without_fragments_is_a_no_op(repo):
    before = (repo / "CHANGELOG.md").read_bytes()
    assert cf.fold_fragments(repo) == []
    assert (repo / "CHANGELOG.md").read_bytes() == before


def test_a_bad_fragment_writes_nothing(repo, capsys):
    folder = repo / "changelog.d"
    folder.mkdir()
    (folder / "good.md").write_text("### Fixed\n\n- **F**\n")
    (folder / "bad.md").write_text("### Improvements\n\n- **x**\n")
    before = (repo / "CHANGELOG.md").read_bytes()
    assert cf.main(["--repo", str(repo)]) == 1
    assert (repo / "CHANGELOG.md").read_bytes() == before
    assert (folder / "good.md").exists() and (folder / "bad.md").exists()
    assert "unknown section `### Improvements`" in capsys.readouterr().err


def test_leftover_fragments_fold_in_the_order_they_reached_main(repo):
    folder = repo / "changelog.d"
    folder.mkdir()
    (folder / "zeta.md").write_text("### Fixed\n\n- **zeta, merged first**\n")
    commit_all(repo, "merge zeta")
    (folder / "alpha.md").write_text("### Fixed\n\n- **alpha, merged second**\n")
    commit_all(repo, "merge alpha")
    assert cf.add_order(repo, cf.fragment_paths(repo, cf.Root("changelog.d", "CHANGELOG.md"))) == ["changelog.d/zeta.md", "changelog.d/alpha.md"]
    assert cf.main(["--repo", str(repo)]) == 0
    assert "### Fixed\n\n- **alpha, merged second**\n- **zeta, merged first**\n" in (repo / "CHANGELOG.md").read_text()


def test_an_uncommitted_fragment_folds_after_committed_ones(repo):
    folder = repo / "changelog.d"
    folder.mkdir()
    (folder / "zeta.md").write_text("### Fixed\n\n- **z**\n")
    commit_all(repo, "merge zeta")
    (folder / "alpha.md").write_text("### Fixed\n\n- **a**\n")
    assert cf.add_order(repo, ["changelog.d/alpha.md", "changelog.d/zeta.md"]) == ["changelog.d/zeta.md", "changelog.d/alpha.md"]


def test_diff_writes_nothing(repo, capsys):
    (repo / "changelog.d").mkdir()
    (repo / "changelog.d" / "feat-x.md").write_text("### Fixed\n\n- **F**\n")
    before = (repo / "CHANGELOG.md").read_bytes()
    assert cf.main(["--repo", str(repo), "--diff"]) == 0
    out = capsys.readouterr().out
    assert "+- **F**" in out and "deleted: changelog.d/feat-x.md" in out
    assert (repo / "CHANGELOG.md").read_bytes() == before and (repo / "changelog.d" / "feat-x.md").exists()


def test_stage_records_the_fold_in_the_index(repo, tmp_path, monkeypatch):
    (repo / "changelog.d").mkdir()
    (repo / "changelog.d" / "feat-x.md").write_text("### Fixed\n\n- **F**\n")
    commit_all(repo, "merge x")
    outputs = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    assert cf.main(["--repo", str(repo), "--stage"]) == 0
    assert sorted(git(repo, "diff", "--cached", "--name-status").splitlines()) == ["D\tchangelog.d/feat-x.md", "M\tCHANGELOG.md"]
    assert outputs.read_text() == "folded=1\nfragments=changelog.d/feat-x.md\n"


def test_nothing_to_fold_is_success(repo, capsys, tmp_path, monkeypatch):
    outputs = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    assert cf.main(["--repo", str(repo)]) == 0
    assert "nothing to fold" in capsys.readouterr().out
    assert outputs.read_text() == "folded=0\nfragments=\n"


def test_a_missing_changelog_is_an_error(git_repo, capsys):
    (git_repo / "changelog.d").mkdir()
    (git_repo / "changelog.d" / "x.md").write_text("### Fixed\n\n- **F**\n")
    assert cf.main(["--repo", str(git_repo)]) == 1
    assert "CHANGELOG.md: missing" in capsys.readouterr().err


def test_explicit_roots_and_dated_mode_from_the_cli(git_repo):
    (git_repo / "notes").mkdir()
    (git_repo / "LOG.md").write_text(DATED, encoding="utf-8")
    (git_repo / "notes" / "x.md").write_text("### Fixed\n\n- **F**\n")
    assert cf.main(["--repo", str(git_repo), "--root", "notes=LOG.md", "--date", "2026-12-01"]) == 0
    assert "## 2026-12-01\n\n### Fixed\n\n- **F**\n\n## 2026-11-19" in (git_repo / "LOG.md").read_text()


def test_a_root_without_its_changelog_is_a_usage_error(git_repo):
    with pytest.raises(SystemExit) as e:
        cf.main(["--repo", str(git_repo), "--root", "changelog.d"])
    assert e.value.code == 2


def test_a_malformed_date_is_a_usage_error(git_repo):
    assert cf.main(["--repo", str(git_repo), "--date", "12/01/2026"]) == 2


def test_today_in_an_unknown_timezone_falls_back_to_utc(capsys):
    assert len(cf.today_in("Mars/Olympus_Mons")) == 10
    assert "using UTC" in capsys.readouterr().err


# --- push mode ---------------------------------------------------------------


@pytest.fixture
def origin(bare, tmp_path):
    seed = clone(bare, tmp_path / "seed")
    (seed / "CHANGELOG.md").write_text(PLACEHOLDERS, encoding="utf-8")
    (seed / "changelog.d").mkdir()
    (seed / "changelog.d" / "feat-a.md").write_text("### Fixed\n\n- **a**\n")
    commit_all(seed, "feat: a (#1)")
    git(seed, "push", "-q", "origin", "main")
    return bare


def _merge_fragment(origin: Path, workdir: Path, name: str, bullet: str) -> None:
    """Another PR merging while the fold is running."""
    other = workdir if workdir.exists() else clone(origin, workdir)
    git(other, "pull", "-q", "origin", "main")
    (other / "changelog.d").mkdir(exist_ok=True)
    (other / "changelog.d" / name).write_text(f"### Fixed\n\n- **{bullet}**\n")
    commit_all(other, f"feat: {bullet}")
    git(other, "push", "-q", "origin", "main")


ROOTS = [cf.Root("changelog.d", "CHANGELOG.md")]


def test_push_folds_commits_as_github_actions_and_pushes(origin, tmp_path):
    work = clone(origin, tmp_path / "work")
    logs: list[str] = []
    assert cf.push_fold(work, ROOTS, branch="main", token=None, log=logs.append, sleep=lambda _s: None) == ["changelog.d/feat-a.md"]
    assert git(origin, "log", "-1", "--format=%an <%ae>%n%s", "main").splitlines() == ["github-actions[bot] <41898282+github-actions[bot]@users.noreply.github.com>", "docs(changelog): fold changelog.d/feat-a.md"]
    assert "### Fixed\n\n- **a**\n\n### Internal" in git(origin, "show", "main:CHANGELOG.md")
    assert git(origin, "ls-tree", "--name-only", "main", "changelog.d/") == ""
    assert "[skip ci]" not in git(origin, "log", "-1", "--format=%B", "main")


def test_push_refolds_when_main_moves_under_it(origin, tmp_path):
    work = clone(origin, tmp_path / "work")
    calls: list[int] = []

    def race(attempt: int) -> None:
        calls.append(attempt)
        if attempt == 1:
            _merge_fragment(origin, tmp_path / "other", "feat-b.md", "b")

    logs: list[str] = []
    folded = cf.push_fold(work, ROOTS, branch="main", token=None, log=logs.append, before_push=race, sleep=lambda _s: None)
    assert calls == [1, 2]
    assert folded == ["changelog.d/feat-a.md", "changelog.d/feat-b.md"]
    assert "### Fixed\n\n- **b**\n- **a**\n" in git(origin, "show", "main:CHANGELOG.md")
    assert any("attempt 1/3" in line for line in logs)


def test_push_gives_up_after_max_attempts(origin, tmp_path):
    work = clone(origin, tmp_path / "work")

    def always_race(attempt: int) -> None:
        _merge_fragment(origin, tmp_path / "other", f"feat-race-{attempt}.md", f"race {attempt}")

    with pytest.raises(cf.FoldError) as e:
        cf.push_fold(work, ROOTS, branch="main", token=None, max_attempts=2, log=lambda _m: None, before_push=always_race, sleep=lambda _s: None)
    assert "still non-fast-forward after 2 attempts" in e.value.problems[0]


def test_a_push_refused_for_another_reason_is_not_retried(origin, tmp_path):
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'GH013: Repository rule violations found' >&2\nexit 1\n")
    hook.chmod(0o755)
    work = clone(origin, tmp_path / "work")
    calls: list[int] = []
    with pytest.raises(cf.FoldError) as e:
        cf.push_fold(work, ROOTS, branch="main", token=None, log=lambda _m: None, before_push=calls.append, sleep=lambda _s: None)
    assert calls == [1]
    assert "GH013" in e.value.problems[0]


def test_push_with_nothing_to_fold_makes_no_commit(origin, tmp_path):
    work = clone(origin, tmp_path / "work")
    assert cf.push_fold(work, ROOTS, branch="main", token=None, log=lambda _m: None) == ["changelog.d/feat-a.md"]
    head = git(origin, "rev-parse", "main")
    assert cf.push_fold(work, ROOTS, branch="main", token=None, log=lambda _m: None) == []
    assert git(origin, "rev-parse", "main") == head


def test_push_refuses_a_dirty_checkout(origin, tmp_path):
    work = clone(origin, tmp_path / "work")
    (work / "scratch.txt").write_text("someone's work\n")
    with pytest.raises(cf.FoldError) as e:
        cf.push_fold(work, ROOTS, branch="main", token=None, log=lambda _m: None)
    assert "uncommitted changes" in e.value.problems[0]
    assert (work / "scratch.txt").exists()


def test_push_in_actions_without_an_app_says_the_commit_starts_no_workflow(origin, tmp_path, monkeypatch, capsys):
    work = clone(origin, tmp_path / "work")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("CHANGELOG_FOLD_TOKEN", "ghs_fake")
    assert cf.main(["--repo", str(work), "--push", "--branch", "main"]) == 0
    assert "pushing the fold with GITHUB_TOKEN" in capsys.readouterr().out
    assert "### Fixed\n\n- **a**\n" in git(origin, "show", "main:CHANGELOG.md")


def test_push_in_actions_without_a_token_is_refused(origin, tmp_path, monkeypatch, capsys):
    work = clone(origin, tmp_path / "work")
    head = git(origin, "rev-parse", "main")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert cf.main(["--repo", str(work), "--push", "--branch", "main"]) == 2
    assert "--push needs a token" in capsys.readouterr().err
    assert git(origin, "rev-parse", "main") == head and (work / "changelog.d" / "feat-a.md").exists()


def test_push_as_an_app_says_nothing_about_github_token(origin, tmp_path, monkeypatch, capsys):
    work = clone(origin, tmp_path / "work")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("CHANGELOG_FOLD_TOKEN", "ghs_fake")
    monkeypatch.setenv("CHANGELOG_FOLD_APP", "true")
    assert cf.main(["--repo", str(work), "--push", "--branch", "main", "--bot-name", "some-app[bot]", "--bot-email", "1+some-app[bot]@users.noreply.github.com"]) == 0
    assert "GITHUB_TOKEN" not in capsys.readouterr().out
    assert git(origin, "log", "-1", "--format=%an", "main").strip() == "some-app[bot]"


def test_auth_env_appends_to_existing_git_config_pairs(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    env = cf.auth_env("tok")
    assert env["GIT_CONFIG_COUNT"] == "3"
    assert env["GIT_CONFIG_KEY_0"] == "commit.gpgsign"
    assert (env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_VALUE_1"]) == ("http.https://github.com/.extraheader", "")
    assert env["GIT_CONFIG_VALUE_2"] == TOK_HEADER


def test_auth_env_follows_an_enterprise_server(monkeypatch):
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://ghe.example.com")
    assert cf.auth_env("tok")["GIT_CONFIG_KEY_0"] == "http.https://ghe.example.com/.extraheader"


def test_auth_env_without_a_token_changes_nothing(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    assert cf.auth_env(None)["GIT_CONFIG_COUNT"] == "2"


def test_the_commit_message_lists_every_fragment():
    assert cf.commit_message(["changelog.d/a.md", "docs/changelog.d/a.md"]) == "docs(changelog): fold 2 fragments\n\n- changelog.d/a.md\n- docs/changelog.d/a.md\n"


def test_the_auth_header_carries_the_token_through_a_real_git_call(tmp_path):
    """The empty value lands after the checkout's persisted header, which is what makes git drop it and send only the token's."""
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "--add", "http.https://github.com/.extraheader", "AUTHORIZATION: basic persisted"], check=True)
    out = subprocess.run(["git", "-C", str(repo), "config", "--get-all", "http.https://github.com/.extraheader"], capture_output=True, text=True, env=cf.auth_env("tok"), check=True).stdout
    assert out.splitlines() == ["AUTHORIZATION: basic persisted", "", TOK_HEADER]
