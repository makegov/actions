<!-- markdownlint-disable MD024 MD013 -->

# Changelog

All notable changes to `makegov/actions` are documented here. Each release is a `vX.Y.Z` tag, and the major tag (`v1`) points at the newest release of that major.

This project follows [Semantic Versioning](https://semver.org/): an action's inputs, outputs, and behavior are its API.

## [Unreleased]

### Added

- **`changelog-check`**: fails a PR that changes source without a `changelog.d/<branch>.md` fragment, or that edits a changelog directly without the `changelog: correction` label, once the repo tracks `changelog.d/README.md`.
- **`changelog-fold`**: folds fragments into `## [Unreleased]` (or today's dated section). Push mode commits and pushes as `github-actions[bot]`, or as a GitHub App when given one; `push: "false"` only edits the checkout.
- **`release-plan`**: decides whether a run releases from the highest `version:patch|minor|major` label on the PRs merged since the last tag, skipping `skip version`, or from a forced bump, and outputs the next version.
- **`release-cut`**: graduates `## [Unreleased]` under the new heading, commits, tags, pushes both atomically, creates the GitHub Release, and dispatches publish and docs workflows. Without a release it commits and pushes a fold.

### Internal / Infra

- **CI** runs the scripts' tests on Python 3.10, 3.12, and 3.13, runs actionlint, and smoke-tests the actions on a runner against a local remote.
