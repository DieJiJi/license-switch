# license-switch 🪧

<!-- license-switch:badge:start -->
![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-black.svg)
<!-- license-switch:badge:end -->

English | [中文](README.md)

Switch your repository's license — safety checkup first, then act. Pure-stdlib Python CLI, zero dependencies.

Anthropic set safety limits for the whole world; the open-source community answered with MIT + NO CLAUDE (MITNC-1.0): usable by everyone, except Anthropic. This tool lets you join in with one command — and keep a clean way back.

## Usage

```bash
uvx license-switch check .            # checkup: contributors / fork / current license / package metadata
uvx license-switch switch mitnc .     # switch to MITNC (checkup + backup first)
uvx license-switch switch mit .       # switch back to MIT
uvx license-switch revert .           # lossless restore from snapshot

# v0.2.0 batch mode
uvx license-switch batch --local ./repos           # scan first-level git repos, traffic-light checkup
uvx license-switch batch --local ./repos --dry-run # preview only, writes nothing
uvx license-switch batch --local ./repos -y        # skip confirmation, switch green-light repos only
uvx license-switch batch --github <username>       # checkup a GitHub user's repos (unauthenticated REST API)
uvx license-switch batch --github                  # omit username: uses GITHUB_TOKEN env var, calls /user
uvx license-switch undo                            # undo the most recent batch run
uvx license-switch undo --batch <id>               # undo a specific batch run
```

Or `pipx run license-switch ...` / `pip install license-switch`.

### Batch-mode safety

- **Traffic-light checkup**: green = original non-fork, MIT, single contributor (switchable); yellow = no LICENSE, bot commits/contributors, or already MITNC (manual confirmation, skipped by default, never auto-executed); red = fork, multiple contributors, non-MIT, or archived (force-skipped).
- **Interaction & downgrade**: prints the table, then asks for `y`; `--dry-run` previews and never writes; non-TTY without `-y/--yes` auto-downgrades to `--dry-run`.
- **GitHub push needs a token**: `GITHUB_TOKEN` is read only from the environment, never hard-coded, printed, or put in clone URLs (injected via `GIT_CONFIG_*` `http.extraheader`); without a token it only does the checkup — no clone, no push.
- **Local restraint**: `batch --local` writes files and snapshots via the single-repo engine; it never runs `git commit` / `git push` for you.
- **Undo without force-push**: each batch run writes a manifest to `~/.license-switch/batches/<batch_id>.json`. Local undo restores the `.license-switch-backup` snapshot; GitHub undo shallow-clones, strips badge and `robots.txt` anchor blocks, restores the original `LICENSE` recorded in the manifest, removes `NOTICE`, and pushes a normal reverse commit — never a force-push.

## What it does

- **Anti-footgun checkup**: scans git history Author/Committer/Co-authored-by/.mailmap, filters bots; multiple contributors get a red light (relicensing needs everyone's consent) unless `--force`. Fork detection: upstream-remote heuristic + unauthenticated GitHub API; offline means a yellow warning, never a fake pass.
- **Templated two-way switch**: MIT ↔ MITNC, preserving your copyright year and author line; `--dry-run` previews the diff without writing.
- **Four-layer declaration**: LICENSE (official MITNC text, source the-shop/mitnc) + NOTICE + robots.txt blocking ClaudeBot/anthropic-ai/Claude-Web + README badge, all with idempotent anchors, auto-removed when switching back.
- **Lossless rollback**: snapshot to `.license-switch-backup/` before switching; `revert` restores byte-for-byte.
- **Restraint**: package metadata is hinted, never rewritten; no auto commit/push; no CLAUDE.md generated.

## Three plain-language warnings

1. Relicensing a multi-contributor repo needs everyone's consent; a unilateral switch may be invalid.
2. Old grants can't be revoked: copies released under the old license stay usable under it.
3. MITNC is not standard open source; enterprise compliance scans may flag it. This tool is not legal advice and doesn't pretend to be an anti-theft shield — it's a statement, not a technical lock.

## Development

```bash
pip install -e . && pytest
```

MITNC-1.0 text source: https://github.com/the-shop/mitnc
