# Changelog fragments

Each PR adds its changelog entry here as one file instead of editing the changelog. When the PR merges, the [changelog-fold](https://github.com/makegov/actions#changelog-fold) action moves the entry into `CHANGELOG.md` and deletes the file.

🚨 Keep this README. Git tracking it is what tells the [changelog-check](https://github.com/makegov/actions#changelog-check) action that this folder takes fragments. Git drops an empty folder, so without it the repo silently goes back to editing the changelog directly.

## Writing one

Name the file after your branch with each `/` turned into `-`: branch `fix/sourcemap-compression` writes `changelog.d/fix-sourcemap-compression.md`.

```markdown
### Fixed

- **What changed, in bold**: why it matters, in one line.
```

- One `###` heading per section the PR touches: `Added`, `Changed`, `Breaking`, `Deprecated`, `Removed`, `Fixed`, `Security`, or `Internal / Infra`.
- Dash bullets under each, in the changelog's usual style. A bullet may carry indented continuation lines.
- Don't edit the changelog itself; the check refuses it. The exception is correcting a bullet already there: edit it on a PR labeled `changelog: correction`.
