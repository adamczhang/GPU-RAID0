# Releasing GPU-RAID0

- **Version:** `X.Y.Z` ([Semantic Versioning](https://semver.org/)); pre-releases are `X.Y.Z-rc.N`.
  The number lives only in `gpu_raid0/__init__.py`; `pyproject.toml` and `gpu-raid0 --version` read it.
- **Notes:** `CHANGELOG.md`.
- **A release** is an annotated tag `vX.Y.Z` on `main` plus a GitHub Release with a source archive.

## While developing

- Add a line under `## [Unreleased]` in `CHANGELOG.md` (Added / Changed / Fixed / Removed) for each
  change a user would notice. Write it for users: what changed and what to do, not how.
- Keep paths, host names and anything else about your own machine out of the repo. They belong in
  `~/.config/gpu-raid0/config.toml`. CI runs `scripts/check-private.sh` on every push.
- Commit with your GitHub noreply address in this repo:
  `git config user.email <id>+<login>@users.noreply.github.com`.

## Release checklist

1. **On a machine with GPUs** (CI has none), check a real raid from a clean checkout:
   ```bash
   ./gpu-raid0 start --model <small model>.rad --gpus 2
   curl -s http://127.0.0.1:8090/v1/chat/completions -H 'Content-Type: application/json' \
     -d '{"model":"default","messages":[{"role":"user","content":"hi"}],"max_tokens":8}'
   ./gpu-raid0 status && ./gpu-raid0 stop
   ```
   If the change touches the router or scheduling, also run `./gpu-raid0 bench` and compare
   against the previous release.
2. **README:** do the quick start and the option tables still match `./gpu-raid0 start --help`?
3. **CHANGELOG:** is everything user-visible under `[Unreleased]`?
4. **Cut the release:**
   ```bash
   scripts/release.sh 1.1.0           # checks, CHANGELOG + version, tests, commit, tag
   git push origin main v1.1.0        # or: scripts/release.sh 1.1.0 --push
   ```
5. **Check the result** on the repository's Releases page: notes, archive, and the Actions run.

## What `scripts/release.sh` does

1. Refuses unless you are on `main`, the tree is clean, `main` matches `origin/main`, the version is
   higher than the last release tag, and `[Unreleased]` has entries.
2. Moves the `[Unreleased]` entries to `## [1.1.0] - <date>` and sets `__version__`.
3. Runs `scripts/check-private.sh`, a compile check and `tests/run.sh` (router tests on mock replicas,
   about a minute, no GPU), and puts the files back if anything fails.
4. Commits `Release v1.1.0`, tags `v1.1.0`, and checks the new commit for personal info too.

Pushing the tag starts `.github/workflows/release.yml`. It checks that the tag matches
`__version__`, runs the tests and the personal-info check again, and publishes the GitHub Release.
The notes are the version's CHANGELOG section, and `GPU-RAID0-1.1.0.tar.gz` is attached. A version
with `-rc.N` is published as a pre-release.

## Personal information

`scripts/check-private.sh` scans every file in every commit and in the working tree (not ignored
files), plus commit names, emails and messages, for:

- home-folder and mount paths (`/home/<user>/`, `/run/media/<user>`, `/Users/<name>`, `C:\Users\`);
- emails other than noreply addresses;
- API tokens, private keys and real GPU UUIDs;
- your own words (name, host names, drive labels) from a pattern file kept outside the repo: one
  case-sensitive extended regex per line in `~/.config/gpu-raid0/private-patterns`,
  `$GPU_RAID0_PRIVATE_PATTERNS`, or a gitignored `.private-patterns`. CI does not have this file,
  so run the check locally before every push that matters.

If it finds something in an old commit, rewrite that history (for example with `git filter-repo`)
before the repository is public. Once it is public, treat anything pushed as published.

## If a release goes wrong

Delete the GitHub Release and the tag (`git push origin :refs/tags/vX.Y.Z` and `git tag -d vX.Y.Z`), fix
the problem on `main`, and release the next patch version. Do not reuse a version number that was
ever public.

## Repository settings

The repository is public, with issues on (see `CONTRIBUTING.md`) and the wiki off. Releases are
published only by `.github/workflows/release.yml`, never by hand, so each one has passed its tests.
