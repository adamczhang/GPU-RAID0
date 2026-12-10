# Changelog

All notable changes to GPU-RAID0. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and versions follow [Semantic Versioning](https://semver.org/). `scripts/release.sh` turns the
`[Unreleased]` section into the release's section, and that section becomes the GitHub Release notes.

## [Unreleased]

## [1.0.1] - 2026-12-10

### Documentation

- Document the 4,096-token BigCodeBench comparison with Radiance Looper and four R9700s at
  C128. Include the shared pinned n-gram configuration and the measured accuracy, throughput,
  and request-run wall time. [Benchmark results and setup](https://github.com/adamczhang/GPU-RAID0/blob/main/docs/bigcodebench.md)

## [1.0.0] - 2026-12-07

### Added
- `gpu-raid0` command: `cards`, `start`, `check`, `render`, `status`, `logs`, `stop`, `ls`, `bench`.
- Serve any `.rad` model as N replicas with no config file (`--model`, `--gpus N`); exact cards or
  TP-N replicas (`--cards 0,2`, `--cards 0+1,2+3`); `--skip-busy`, `--slots`, `--set KEY=VALUE`,
  per-card VRAM caps, TOML profiles and Radiance config templates.
- Router: slot reservation when a replica is picked, first-in first-out queue when every slot is
  busy, prefix and session affinity, failover, 429/503 retry, streaming with cancel on client
  disconnect, `/health` and `/router/status`.
- API key for the router (`--api-key-env`). The API listens on `127.0.0.1` unless `--gateway-host`
  says otherwise, and `start` warns when the port is open to the network without a key.
- Machine config file (`~/.config/gpu-raid0/config.toml`) for paths, card order and card caps.
- `pipx install` support (`pyproject.toml`).
- `gpu-raid0 bench`: BetterBench runs titled `<model> --Ncard GPU-RAID0`, with GPU telemetry.
- Example profile for Qwen4-35B-A3B IQ4R-V4 with MTP.
- Router tests on mock replicas, the personal-info check, and GitHub Actions for CI and releases.
- Apache License 2.0; issue template and contribution guide.

