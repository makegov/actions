"""Static checks on every action.yml and workflow: the published interface, input and output wiring, and pinning."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from actionrunner import ROOT, inherited_env, load

ACTIONS = sorted(p.parent.name for p in ROOT.glob("*/action.yml"))

# The interface callers build against. Removing or renaming one of these is a breaking change: a new major tag.
CONTRACT = {
    "changelog-check": ({"github-token", "exempt-paths", "bot-allowlist", "exempt-authors", "roots", "correction-label"}, set()),
    "changelog-fold": ({"push", "app-client-id", "app-private-key", "branch", "roots", "mode", "timezone", "max-attempts", "bot-name", "bot-email"}, {"folded", "fragments"}),
    "release-plan": ({"version-type", "current-version", "tag-prefix", "github-token"}, {"release", "bump", "version", "previous"}),
    "release-cut": ({"release", "version", "changelog", "heading", "timezone", "tag-prefix", "dispatch", "dispatch-main", "github-token"}, {"tag", "committed"}),
}

_PIN = re.compile(r"uses:\s*([\w.\-]+/[\w.\-/]+)@([0-9a-f]{40})\s+#\s*v\d")


def test_every_action_is_covered():
    assert ACTIONS == sorted(CONTRACT)


@pytest.mark.parametrize("name", ACTIONS)
def test_the_contract_inputs_and_outputs_exist(name):
    meta = load(name)
    inputs, outputs = CONTRACT[name]
    assert inputs <= set(meta["inputs"])
    assert outputs <= set(meta.get("outputs") or {})


@pytest.mark.parametrize("name", ACTIONS)
def test_every_input_is_used_and_every_reference_is_declared(name):
    text = (ROOT / name / "action.yml").read_text()
    body = text[min(text.index(k) for k in ("\noutputs:", "\nruns:") if k in text) :]
    referenced = set(re.findall(r"inputs\.([\w-]+)", body))
    assert referenced == set(load(name)["inputs"])


@pytest.mark.parametrize("name", ACTIONS)
def test_every_output_reads_a_real_step(name):
    meta = load(name)
    ids = {step.get("id") for step in meta["runs"]["steps"]}
    for output, spec in (meta.get("outputs") or {}).items():
        m = re.fullmatch(r"\$\{\{ steps\.([\w-]+)\.outputs\.([\w-]+) \}\}", spec["value"])
        assert m and m.group(1) in ids and m.group(2) == output, output


@pytest.mark.parametrize("name", ACTIONS)
def test_every_input_and_output_is_described(name):
    meta = load(name)
    for key, spec in [*meta["inputs"].items(), *(meta.get("outputs") or {}).items()]:
        assert (spec or {}).get("description"), key


@pytest.mark.parametrize("name", ACTIONS)
def test_scripts_the_action_runs_exist(name):
    text = (ROOT / name / "action.yml").read_text()
    scripts = re.findall(r"\$GITHUB_ACTION_PATH/\.\./(scripts/[\w.]+\.py)", text)
    assert scripts and all((ROOT / s).is_file() for s in scripts)


@pytest.mark.parametrize("name", ACTIONS)
def test_steps_set_a_shell_and_no_reserved_variable(name):
    for step in load(name)["runs"]["steps"]:
        if "run" in step:
            assert step.get("shell") == "bash"
            assert not [k for k in step.get("env") or {} if k.startswith(("GITHUB_", "RUNNER_")) and k != "GITHUB_TOKEN"]


def test_the_required_inputs_are_the_contracts():
    required = {(name, key) for name in ACTIONS for key, spec in load(name)["inputs"].items() if (spec or {}).get("required")}
    assert required == {("release-plan", "current-version"), ("release-plan", "github-token"), ("release-cut", "release"), ("release-cut", "github-token")}


def test_no_app_or_bot_identity_is_a_default():
    fold = load("changelog-fold")["inputs"]
    assert (fold["bot-name"]["default"], fold["bot-email"]["default"]) == ("github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com")
    assert fold["app-client-id"]["default"] == "" and fold["app-private-key"]["default"] == ""


def _uses_lines() -> list[tuple[Path, str]]:
    files = [*ROOT.glob("*/action.yml"), *(ROOT / ".github" / "workflows").glob("*.yml")]
    return [(f, line.strip()) for f in files for line in f.read_text().splitlines() if re.match(r"\s*(-\s*)?uses:", line)]


def test_there_are_third_party_uses_to_check():
    assert len([line for _, line in _uses_lines() if "uses: ./" not in line]) >= 3


@pytest.mark.parametrize(("path", "line"), [pytest.param(p, line, id=f"{p.parent.name}/{p.name}:{line[:60]}") for p, line in _uses_lines() if "uses: ./" not in line])
def test_third_party_actions_are_pinned_to_a_full_sha(path, line):
    assert _PIN.search(line), f"{path}: {line}"


@pytest.mark.parametrize("path", [".mg-tools/scratch/session/notes.md", ".worktrees/branch/README.md", "scripts/__pycache__/x.pyc"])
def test_local_tooling_folders_are_ignored(path):
    """This repo is public, so session scratch and worktrees must never be addable."""
    assert subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", path], check=False).returncode == 0


def test_the_runner_hands_steps_no_token_of_its_own(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "leak")
    monkeypatch.setenv("GITHUB_TOKEN", "leak")
    env = inherited_env({"GH_TOKEN": "leak", "OTHER": "kept"})
    assert "GH_TOKEN" not in env and "GITHUB_TOKEN" not in env and env["OTHER"] == "kept"
