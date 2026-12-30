# Publishing `omarchy-gardecam` to GitHub and omarchyplugins.com

This repository is already prepared for the Omarchy plugin marketplace (`omarchyplugins.com`,
source repo `omacom/omarchy-plugin-marketplace`) and passes their official local checks:

- `manifest.json` at repository root with lowercase namespaced ID `io.github.moistpalone.gardecam`
- Root `README.md` (install, usage, dependencies, removal) and MIT `LICENSE`
- Root `preview.png` screenshot
- Official `validateManifest(..., { community: true })`, `checkQmlCompatibility`,
  `checkRepositoryReadiness`, and security baseline all pass with **outcome `passed`**
  (zero findings, zero capabilities — eligible for automatic `Verified`).

Plugin IDs on the marketplace are **permanent and never reused**, even if retired or renamed.
Confirm you are happy with `io.github.moistpalone.gardecam` and repository name `omarchy-gardecam`
before pushing/submitting.

## 1. Install and authenticate GitHub CLI

1. Install the `github-cli` package (search `github-cli` in Omarchy's **Install Package** menu,
   or use pacman).
2. Run interactive login in a terminal:

   ```bash
   gh auth login
   ```

   Choose **GitHub.com**, **HTTPS**, authenticate with browser/device flow, and allow it to
   configure git credentials (`gh auth setup-git` if prompted or to be sure).

## 2. Push this repository to GitHub

From the root of this repository on branch `main`:

```bash
git status
gh repo create omarchy-gardecam --public --source=. --remote=origin --push
```

If you prefer creating the repo manually on github.com instead: create an **empty public** repo
named `omarchy-gardecam` under `MoistPalone` (do not initialize README/LICENSE on GitHub), then run:

```bash
git remote add origin https://github.com/MoistPalone/omarchy-gardecam.git
git push -u origin main
```

## 3. Point the installed widget at GitHub (optional but recommended)

If you installed the widget from a local folder (rather than the GitHub URL), its checkout in
`~/.config/omarchy/plugins/io.github.moistpalone.gardecam` has a local `origin` remote. After
pushing to GitHub you can switch its upstream remote so
`omarchy plugin update io.github.moistpalone.gardecam` pulls from GitHub:

```bash
git -C ~/.config/omarchy/plugins/io.github.moistpalone.gardecam remote set-url origin https://github.com/MoistPalone/omarchy-gardecam.git
```

(Keeping a local folder remote also works fine for offline updates.)

## 4. Submit to omarchyplugins.com

Before submitting, personally confirm every checklist statement below is true (ownership of code
and preview asset, no unwanted config overwrites, understanding of review terms).

Run (with `gh` authenticated):

```bash
gh issue create \
  --repo omacom/omarchy-plugin-marketplace \
  --title "[Plugin]: GardePro Camera" \
  --body-file docs/submission-body.md
```

`docs/submission-body.md` in this repository contains the exact pre-filled body required by
`SUBMISSION.md` (repository URL, category `Widgets`, tags `bar, media, quickshell`, checklist).

### After opening the issue

- Their bot posts two comments: automated validation and Automated Security Baseline.
- A `passed` baseline becomes automatically `Verified` once maintainers approve; maintainers still
  apply `approved-and-verified` before it appears in the marketplace.
- If validation asks for changes: edit files in your local clone of the repo, commit, push to
  GitHub, then edit the issue body (or follow bot instructions) to trigger re-validation. Do **not**
  open duplicate issues.
- Later updates to the plugin do not require new marketplace issues — push commits to the GitHub repo;
  users update with `omarchy plugin update io.github.moistpalone.gardecam`. Check the marketplace's
  update-verification flow if you want the `Verified` badge refreshed for a new commit.
