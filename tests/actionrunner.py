"""A minimal runner for this repo's composite actions, so a test drives an action.yml the way a workflow step would.

It resolves inputs against their defaults, evaluates the `${{ }}` expressions the actions use (context lookups, string literals, `==`, `!=`, `&&`, `||`), runs each `run:` step with `bash --noprofile --norc -eo pipefail` as the runner does, and collects GITHUB_OUTPUT. A `uses:` step whose `if:` holds raises ActionError, since nothing here can run another action.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent

_TOKEN = re.compile(r"\s*('(?:[^']|'')*'|==|!=|&&|\|\||[A-Za-z_][\w.\-]*)")
_TEMPLATE = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")


class ActionError(Exception):
    pass


@dataclass
class Result:
    returncode: int
    outputs: dict[str, str]
    steps: dict[str, dict[str, str]]
    stdout: str = ""
    stderr: str = ""
    ran: list[str] = field(default_factory=list)


def _lookup(path: str, context: dict) -> object:
    node: object = context
    for part in path.split("."):
        if not isinstance(node, dict):
            return ""
        node = node.get(part, "")
    return node


def evaluate(expr: str, context: dict) -> object:
    tokens = _TOKEN.findall(expr)
    if "".join(tokens).replace(" ", "") != expr.replace(" ", ""):
        raise ActionError(f"unsupported expression: {expr!r}")
    pos = 0

    def operand() -> object:
        nonlocal pos
        tok = tokens[pos]
        pos += 1
        if tok.startswith("'"):
            return tok[1:-1].replace("''", "'")
        if tok in ("true", "false"):
            return tok == "true"
        return _lookup(tok, context)

    def comparison() -> object:
        nonlocal pos
        left = operand()
        if pos < len(tokens) and tokens[pos] in ("==", "!="):
            op = tokens[pos]
            pos += 1
            right = operand()
            same = str(left).casefold() == str(right).casefold()
            return same if op == "==" else not same
        return left

    def conjunction() -> object:
        nonlocal pos
        value = comparison()
        while pos < len(tokens) and tokens[pos] == "&&":
            pos += 1
            right = comparison()
            value = right if truthy(value) else value
        return value

    value = conjunction()
    while pos < len(tokens) and tokens[pos] == "||":
        pos += 1
        right = conjunction()
        value = value if truthy(value) else right
    return value


def truthy(value: object) -> bool:
    return value is not False and value != "" and value is not None


def as_string(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return "" if value is None else str(value)


def interpolate(text: object, context: dict) -> str:
    return _TEMPLATE.sub(lambda m: as_string(evaluate(m.group(1), context)), as_string(text))


def _read_outputs(path: Path) -> dict[str, str]:
    outputs: dict[str, str] = {}
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    i = 0
    while i < len(lines):
        line = lines[i]
        if "<<" in line and ("=" not in line or line.index("<<") < line.index("=")):
            key, delim = line.split("<<", 1)
            body = []
            i += 1
            while lines[i] != delim:
                body.append(lines[i])
                i += 1
            outputs[key] = "\n".join(body)
        elif "=" in line:
            key, value = line.split("=", 1)
            outputs[key] = value
        i += 1
    return outputs


def load(name: str) -> dict:
    return yaml.safe_load((ROOT / name / "action.yml").read_text(encoding="utf-8"))


# A runner never puts these in a step's environment itself; a step gets a token only through the action's own `env:` mapping.
_NOT_INHERITED = ("GH_TOKEN", "GITHUB_TOKEN")


def inherited_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _NOT_INHERITED}
    env.update({k: v for k, v in (extra or {}).items() if k not in _NOT_INHERITED})
    return env


def run_action(name: str, *, inputs: dict[str, str] | None = None, cwd: Path, env: dict[str, str] | None = None, token: str = "runner-github-token", repository: str = "example/widgets") -> Result:
    meta = load(name)
    github = {"token": token, "repository": repository, "action_path": str(ROOT / name)}
    given = dict(inputs or {})
    unknown = set(given) - set(meta.get("inputs") or {})
    if unknown:
        raise ActionError(f"{name} has no input(s) {sorted(unknown)}")
    resolved = {}
    for key, spec in (meta.get("inputs") or {}).items():
        resolved[key] = given[key] if key in given else interpolate((spec or {}).get("default", ""), {"github": github})
    context: dict = {"inputs": resolved, "github": github, "steps": {}}
    result = Result(0, {}, context["steps"])
    with tempfile.TemporaryDirectory() as tmp:
        for n, step in enumerate(meta["runs"]["steps"]):
            step_id = step.get("id", f"step{n}")
            condition = step.get("if")
            if condition is not None and not truthy(evaluate(str(condition), context)):
                context["steps"][step_id] = {"outputs": {}, "conclusion": "skipped"}
                continue
            if "uses" in step:
                raise ActionError(f"{name}: step {step.get('name')!r} uses {step['uses']}, which this runner can't run")
            output_file = Path(tmp) / f"output-{n}"
            output_file.touch()
            script = Path(tmp) / f"step-{n}.sh"
            script.write_text(step["run"], encoding="utf-8")
            step_env = {**inherited_env(env), "GITHUB_ACTIONS": "true", "GITHUB_ACTION_PATH": str(ROOT / name), "GITHUB_OUTPUT": str(output_file), "GITHUB_REPOSITORY": repository}
            step_env.update({key: interpolate(value, context) for key, value in (step.get("env") or {}).items()})
            proc = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)], cwd=cwd, env=step_env, capture_output=True, text=True, check=False)
            result.stdout += proc.stdout
            result.stderr += proc.stderr
            result.ran.append(step.get("name", step_id))
            context["steps"][step_id] = {"outputs": _read_outputs(output_file), "conclusion": "success" if proc.returncode == 0 else "failure"}
            if proc.returncode != 0:
                result.returncode = proc.returncode
                break
    result.outputs = {key: interpolate(spec.get("value", ""), context) for key, spec in (meta.get("outputs") or {}).items()}
    return result
