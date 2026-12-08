# Contributing

GPU-RAID0 is maintained as a small personal project and shared as-is.

## Issues: welcome

Bug reports, questions and ideas are welcome as GitHub issues. For a bug, please include:

- `gpu-raid0 --version` and your Radiance version (`radiance --version`);
- your GPUs (`gpu-raid0 cards`) and Linux distribution;
- the exact command you ran;
- the end of `gpu-raid0 logs` (and `gpu-raid0 logs --replica N` if a replica failed).

Remove anything private (paths with your user name, host names, API keys) before posting.

## Pull requests: ask first

Pull requests are reviewed case by case, so please open an issue to discuss a change before writing
it. A pull request that is accepted needs:

- `bash tests/run.sh` passing (router tests on mock replicas; no GPU needed);
- `scripts/check-private.sh` passing (no personal paths, emails or tokens in any commit);
- a line under `## [Unreleased]` in `CHANGELOG.md` for anything a user would notice;
- for changes to how replicas start or how the router schedules: a note on what you tested on real GPUs.

By submitting a pull request you agree that your contribution is licensed under the
[Apache License 2.0](LICENSE).
