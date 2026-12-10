# actions

Shared GitHub Actions for MakeGov repositories, public and private. Four composite actions take a repo from changelog fragments to label-driven releases:

| Action | What it does |
| --- | --- |
| [`changelog-check`](#changelog-check) | Fails a PR that changes source without a `changelog.d/<branch>.md` fragment. |
| [`changelog-fold`](#changelog-fold) | Folds fragments into `CHANGELOG.md`, in the checkout or as a pushed commit. |
| [`release-plan`](#release-plan) | Decides whether a run releases, from the `version:*` labels on the PRs merged since the last tag. |
| [`release-cut`](#release-cut) | Graduates `## [Unreleased]`, commits, tags, pushes, creates the GitHub Release, and dispatches workflows. |

Each runs a stdlib-only Python script with the runner's `python3` (3.10 or newer), `git`, and `gh`, all preinstalled on GitHub's Ubuntu runners. Nothing is installed at run time.

## Pinning

Use the major tag:

```yaml
- uses: makegov/actions/release-plan@v1
```

- `vX.Y.Z` tags are immutable releases, and `v1` moves to the newest `v1.Y.Z`. To freeze an action completely, pin a full commit SHA with a `# v1.2.3` comment.
- An action's inputs, outputs, and behavior are its API. A fix or an added input is a minor or patch release under the same major tag.
- A breaking change (a renamed or removed input or output, a changed default, or behavior a caller relies on) ships as a new major tag, `v2`. `v1` stays where it is, so callers move when they choose.

## A version workflow

The four actions together, as a repo's `.github/workflows/version.yml`. Every merge to `main` folds fragments, and a merge whose PRs carry a `version:*` label also releases:

```yaml
name: Version and release

on:
  push:
    branches: [main]
  workflow_dispatch:
    inputs:
      version_type:
        type: choice
        options: [auto, patch, minor, major]
        default: auto

# Queued, never cancelled: a cancelled run would drop the fold or the tag it was about to push.
concurrency:
  group: version
  cancel-in-progress: false

permissions:
  contents: write
  pull-requests: read
  actions: write

jobs:
  version:
    runs-on: ubuntu-latest
    steps:
      # `main`, not the triggering SHA: a run queued behind another starts from that run's commit.
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          ref: main
          fetch-depth: 0
      - uses: makegov/actions/changelog-fold@v1
        with:
          push: "false"
      - id: current
        run: echo "version=$(cat VERSION)" >> "$GITHUB_OUTPUT"
      - id: plan
        uses: makegov/actions/release-plan@v1
        with:
          version-type: ${{ inputs.version_type || 'auto' }}
          current-version: ${{ steps.current.outputs.version }}
          github-token: ${{ github.token }}
      # The repo's own bump, and any check that must pass before a tag exists.
      - if: steps.plan.outputs.release == 'true'
        env:
          VERSION: ${{ steps.plan.outputs.version }}
        run: echo "$VERSION" > VERSION
      - uses: makegov/actions/release-cut@v1
        with:
          release: ${{ steps.plan.outputs.release }}
          version: ${{ steps.plan.outputs.version }}
          dispatch: publish.yml
          dispatch-main: docs.yml
          github-token: ${{ github.token }}
```

`GITHUB_TOKEN` pushes the commit and the tag and creates the release, so no App or secret is needed, provided the branch doesn't require PRs or reviews. A push, tag, or release made with `GITHUB_TOKEN` starts no other workflow, which is why `release-cut` dispatches the publish and docs workflows itself; each needs a `workflow_dispatch` trigger. The release commit carries `[skip ci]`.

The labels are `version:patch`, `version:minor`, `version:major`, and `skip version`, matched by exact name. They mean what SemVer says, before 1.0 too: `version:major` on `0.4.0` gives `1.0.0`, so a repo that wants a pre-1.0 breaking change to stay `0.x` labels it `version:minor` and says so in its contributor docs.

## changelog-check

Fails a PR whose source changed without `changelog.d/<branch>.md` (the branch name with each `/` turned into `-`). A repo switches to fragments by tracking `changelog.d/README.md`; copy [this repo's](changelog.d/README.md). Until it does, the check asks for a `CHANGELOG.md` edit instead. Once switched, the check also refuses:

- a direct changelog edit, unless the PR carries `correction-label` (a correction still needs the fragment when source changed) or its author is on `bot-allowlist`;
- a fragment not named after the branch, a name that already exists on the base branch, or a fragment the fold couldn't fold;
- a repo where only some fragment folders have their README, and a PR that deletes one.

Draft PRs pass untested; draft status and labels are read from the live PR, so a re-run after labeling sees the label. A second changelog folds from its own folder: `docs/changelog.d/` into `docs/CHANGELOG.md`, discovered when `docs/CHANGELOG.md` exists.

| Input | Default | Purpose |
| --- | --- | --- |
| `github-token` | `github.token` | Reads the PR; the check refuses to run without one. |
| `exempt-paths` | `.github/`, `.claude/`, `docs/`, `README.md`, `CHANGELOG.md`, `.gitignore`, `vendor/`, `uv.lock` | A regex of changed paths that need no entry. |
| `bot-allowlist` | empty | Authors who may edit a changelog directly; their edit counts as the entry. |
| `exempt-authors` | empty | Authors whose PRs need no entry, e.g. `dependabot[bot]`. |
| `roots` | discovered | Fragment folders and their changelogs as `DIR=FILE`, space-separated. |
| `correction-label` | `changelog: correction` | The label that allows a direct changelog edit. |

Permissions: `contents: read`, `pull-requests: read`. Check out with `fetch-depth: 0`, since the check diffs against the base branch.

```yaml
name: changelog-check
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
permissions:
  contents: read
  pull-requests: read
jobs:
  changelog:
    name: Changelog check
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
      - uses: makegov/actions/changelog-check@v1
```

The job has no `if:`, since a skipped job passes a required check, and it leaves out the `labeled` trigger, which fires for every label a PR gets.

## changelog-fold

Moves each fragment's bullets to the top of the matching `###` subsection of `## [Unreleased]`, creating a missing subsection where the changelog's own sections put it, then deletes the fragment. In a changelog grouped by date (`## YYYY-MM-DD`), the bullets go under today's section instead. Every fragment is parsed before anything is written, so one bad fragment fails the run with the tree untouched.

- **`push: "false"`** folds the checkout in place, staging the changelog and the fragment deletions, for a workflow that commits them itself (`release-cut` does).
- **`push: "true"`** fetches the branch, folds, commits, and pushes, re-folding from a fresh fetch when another merge lands first. Without an App it pushes with `github-token`, and that commit starts no other workflow; with neither, it refuses to push. With `app-client-id` and `app-private-key` it pushes as the App, whose commit does trigger workflows; pass the App's `bot-name` and `bot-email` too.

| Input | Default | Purpose |
| --- | --- | --- |
| `push` | `true` | Push mode, or fold the checkout only. |
| `app-client-id`, `app-private-key` | empty | Optional GitHub App to push as. |
| `github-token` | `github.token` | The push token when no App is given. |
| `branch` | the workflow's branch | Branch to fold and push. |
| `roots` | discovered | `DIR=FILE` pairs, space- or newline-separated. |
| `mode` | `auto` | `unreleased`, `dated`, or `auto`, which picks `dated` when the changelog has `## YYYY-MM-DD` sections. |
| `timezone` | `America/New_York` | Today's date in dated mode. |
| `max-attempts` | `3` | Push attempts while the branch keeps moving. |
| `bot-name`, `bot-email` | `github-actions[bot]` | The fold commit's author. |

| Output | Value |
| --- | --- |
| `folded` | How many fragments were folded. |
| `fragments` | Their paths, space-separated. |

Permissions: `contents: read` without push, `contents: write` with it.

```yaml
- uses: makegov/actions/changelog-fold@v1
  with:
    push: "false"
```

## release-plan

Decides whether this run releases. With `version-type: auto` it reads every PR merged into the checked-out branch since the last `<tag-prefix>X.Y.Z` tag reachable from `HEAD` (all history when there is none) and takes the highest `version:patch|minor|major` label; a PR labeled `skip version` doesn't count, and no label means no release. Counting since the last tag means a failed run is caught up by the next one. `patch`, `minor`, or `major` forces that bump without reading labels.

PRs come from the branch's first-parent history. A merge commit's `Merge pull request #N` or a squash commit's trailing `(#N)` counts only when PR #N's merge commit is that commit; every other commit, including a rebase-merged one whose `(#N)` cites an issue or an older PR, is looked up through the API, so each PR counts once. A commit it can't look up is a warning, not a failure. Without `github-token`, `auto` refuses before reading anything.

| Input | Default | Purpose |
| --- | --- | --- |
| `version-type` | `auto` | `auto`, or `patch`, `minor`, or `major` to force. |
| `current-version` | required | The repo's version now, `X.Y.Z`, read from its own version source. |
| `tag-prefix` | `v` | What precedes `X.Y.Z` in a release tag. A moving `v1` or a `v1.2.0-rc1` never matches. |
| `github-token` | required | Reads the PRs' labels; `auto` refuses without it. |

| Output | Value |
| --- | --- |
| `release` | `true` or `false`. |
| `bump` | `patch`, `minor`, `major`, or `none`. |
| `version` | The next `X.Y.Z`; empty when not releasing. |
| `previous` | `current-version`. |

Permissions: `contents: read`, `pull-requests: read`. Check out with `fetch-depth: 0` so the tags and history are there.

```yaml
- id: plan
  uses: makegov/actions/release-plan@v1
  with:
    current-version: ${{ steps.current.outputs.version }}
    github-token: ${{ github.token }}
```

## release-cut

With `release: "true"`, it:

1. Graduates `## [Unreleased]` into `heading`: the entries move under the new heading, a subsection left with no entries is dropped (and a parent heading whose subsections were all dropped), and a fresh empty `## [Unreleased]` stays on top. Nothing is merged or reordered.
2. Stages every tracked change (`git add -u`, so the caller's bump goes in) and commits `chore(release): <tag> [skip ci]` as `github-actions[bot]`.
3. Creates an annotated tag and pushes the branch and the tag in one `git push --atomic`, so neither lands if the branch moved.
4. Creates the GitHub Release with the graduated section as its notes, plus a compare link to the previous tag.
5. Runs each `dispatch` workflow at the tag and each `dispatch-main` workflow on the branch.

It refuses, writing nothing, when `github-token` is empty, when `[Unreleased]` has no bullets at any depth, when the heading or the tag already exists, or when the checkout is shallow. The token check comes first because the checkout's own credentials would otherwise push the commit and the tag, leaving a tag with no release. Once the tag is pushed, steps 4 and 5 all run even if one fails, and the run then fails naming each, since a rerun would find nothing to release.

With `release: "false"`, it commits any tracked change in the working tree (the fold) as `docs(changelog): fold fragments [skip ci]`, pushes it, and runs `dispatch-main` if it committed anything. No tag, no release.

| Input | Default | Purpose |
| --- | --- | --- |
| `release` | required | `release-plan`'s `release` output. |
| `version` | empty | `release-plan`'s `version` output. |
| `changelog` | `CHANGELOG.md` | The changelog to graduate. |
| `heading` | `## [{version}] - {date}` | The release heading; `{version}`, `{tag}`, and `{date}` are filled in. |
| `timezone` | `America/New_York` | The timezone of `{date}`. |
| `tag-prefix` | `v` | What precedes `X.Y.Z` in the tag. |
| `dispatch` | empty | Workflow files to run at the new tag, one per line. |
| `dispatch-main` | empty | Workflow files to run on the branch after any commit, one per line. |
| `branch` | the default branch | Branch to push. |
| `github-token` | required | Pushes, tags, releases, and dispatches. |

| Output | Value |
| --- | --- |
| `tag` | The tag pushed; empty when not releasing. |
| `committed` | `true` when the run pushed a commit. |

Permissions: `contents: write`, `actions: write` for the dispatches. Check out with `fetch-depth: 0`.

```yaml
- uses: makegov/actions/release-cut@v1
  with:
    release: ${{ steps.plan.outputs.release }}
    version: ${{ steps.plan.outputs.version }}
    heading: "## [{version}] — {date}"
    dispatch: release.yml
    github-token: ${{ github.token }}
```

## Development

```bash
uv run --no-project --with pytest --with pyyaml pytest -q tests
actionlint
```

The tests drive each `action.yml` through a small composite-action runner (`tests/actionrunner.py`) against throwaway repos, a bare remote, and a stubbed `gh`, so nothing reaches GitHub. This repo takes changelog fragments too: add `changelog.d/<branch>.md` with your PR.

## License

[MIT](LICENSE)
