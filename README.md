# GPU-RAID0

Serve one [Radiance](https://codeberg.org/StillDeadcode/radiance) model from several AMD GPUs at once,
behind one OpenAI-compatible API.

GPU-RAID0 starts one copy of the model (a *replica*) on each GPU and puts a small router in front of
them. Clients see a single endpoint; the router spreads requests over the cards. As with RAID 0 for
disks, capacity adds up: four cards serve about four times the requests of one, while each request
still runs on one card at full single-card speed.

```
clients ──► :8090  GPU-RAID0 router ──► replica 0 (GPU 0)  radiance, TP1
                     (one API)       ├─► replica 1 (GPU 1)  radiance, TP1
                                     ├─► replica 2 (GPU 2)  radiance, TP1
                                     └─► replica 3 (GPU 3)  radiance, TP1
```

It is an out-of-tree companion to Radiance, not a Radiance engine plugin: it does not patch or
rebuild Radiance. It runs your existing `radiance` binary several times with generated configs.

### When it helps

- **Many users or parallel agents, and a model that fits on one card.** Total throughput grows with
  the card count. Measured with BetterBench on 4 × Radeon AI PRO R9700 (32 GiB), Radiance 2.6.0:

  | model | cards | concurrent requests | output tok/s |
  | --- | --- | --- | --- |
  | Qwen4-35B-A3B IQ4R-V4, MTP 2 | 1 | 64 | 1,700 |
  | Qwen4-35B-A3B IQ4R-V4, MTP 2 | 4 | 256 | 6,800 |
  | MiniCPM5 2B IQ8R | 2 | 64 | 6,214 |

- **Not for a single user who wants faster replies.** One request still runs on one card. To make
  a single stream faster, or to fit a model too big for one card, use Radiance's own tensor
  parallelism (`tp: 2` or `tp: 4`) instead. GPU-RAID0 can also run TP-N replicas (`--cards 0+1,2+3`).

## Requirements

- Linux with systemd (replicas run as systemd *user* services).
- AMD GPUs with ROCm. Cards are found through `/sys/class/kfd`; a card without a GPU UUID (usually
  an integrated GPU) is skipped.
- A working [Radiance](https://codeberg.org/StillDeadcode/radiance) build (tested with 2.6.0) and a
  `.rad` model it can serve on one card.
- Python 3.11 or newer with PyYAML (`sudo apt install python3-yaml` or `pip install pyyaml`).
- Optional: [BetterBench](https://github.com/GGZ14/BetterBench) for `gpu-raid0 bench`.

## Install

Clone and run it in place:

```bash
git clone https://github.com/adamczhang/GPU-RAID0.git
cd GPU-RAID0
./gpu-raid0 --version
```

Or install the `gpu-raid0` command with pipx: `pipx install git+https://github.com/adamczhang/GPU-RAID0.git`.

## Quick start

1. **Look at your cards.** HIP numbers are the GPU numbers used everywhere below.

   ```bash
   ./gpu-raid0 cards
   # HIP 0  0000:03:00.0  GPU-1a2b3c4d...   0.1 / 32 GiB
   # HIP 1  0000:06:00.0  GPU-5e6f7a8b...   0.1 / 32 GiB
   ```

2. **Tell it where Radiance is**, unless `radiance` is on your `PATH` or the Radiance checkout sits
   next to this folder (`../Radiance/build/bin/radiance`):

   ```bash
   export GPU_RAID0_RADIANCE=/path/to/radiance/build/bin/radiance
   ```

3. **Start a raid.** With no other options every usable card gets one replica, and the API is on
   `127.0.0.1:8090`. Replicas load one after another; `start` returns once all are ready.

   ```bash
   ./gpu-raid0 start --model /models/my-model.rad --gpus 2
   # GPU-RAID0 'my-model': 2 x TP1 replicas, OpenAI base URL http://127.0.0.1:8090/v1 (model id: my-model)
   ```

4. **Use it** like any OpenAI-compatible server. The model id is the raid's name (the model file's
   name unless you pass `--name`); `default` also works.

   ```bash
   curl http://127.0.0.1:8090/v1/chat/completions -H 'Content-Type: application/json' \
     -d '{"model": "default", "messages": [{"role": "user", "content": "Hello"}]}'
   ```

5. **Watch and stop it.**

   ```bash
   ./gpu-raid0 status            # each replica's health and VRAM, requests in flight, queue
   ./gpu-raid0 logs -n 50        # router log; --replica 1 for a replica's radiance log
   ./gpu-raid0 stop              # stops everything and waits until the cards' VRAM is free
   ```

## Commands

| command | what it does |
| --- | --- |
| `cards` | list GPUs: HIP number, PCI bus, UUID, VRAM in use |
| `start` | write the configs, check them, load the replicas one by one, start the router |
| `check` | write the configs and run `radiance --check` on each; loads nothing |
| `render DIR` | write the replica configs and `router.json` to `DIR` for inspection |
| `status`, `logs`, `stop` | act on the running raid (add `--name N` when more than one runs) |
| `ls` | list running raids |
| `bench` | run BetterBench against the running raid (see [Benchmarking](#benchmarking)) |

`./gpu-raid0 start --help` lists every option. The ones you will use most:

| option | meaning |
| --- | --- |
| `--model PATH` | the `.rad` file every replica serves |
| `--gpus N` | number of replicas, on the first N cards of `card_order` |
| `--cards 0,2` | exact cards; `0+1,2+3` makes two TP2 replicas |
| `--skip-busy` | with `--gpus`, pass over cards that already hold VRAM |
| `--slots N` | concurrent requests a replica serves (Radiance `max-num-seqs`, default 32) |
| `--set KEY=VALUE` | any Radiance per-model option, e.g. `--set kv-cache-dtype=i8` |
| `--card-memory HIP=MIB` | cap one card's VRAM, e.g. a card that also drives a display |
| `--gateway-host`, `--gateway-port` | API address (default `127.0.0.1:8090`) |
| `--api-key-env VAR` | require the key stored in environment variable `VAR` |
| `--name NAME` | raid name, used for the model id and the systemd unit names |
| `--worker-base-port P` | first replica port (default 8111; replicas use P, P+1, ...) |
| `--profile FILE` | read settings from a TOML profile |

## Tuning the model

By default each replica gets only `model`, `tp: 1` and `max-num-seqs`; everything else is Radiance's
default. There are three ways to change that, from quickest to most complete:

1. `--set KEY=VALUE` on the command line, any number of times. Keys are Radiance's per-model
   config keys, e.g. `--set num-speculative-tokens=2 --set kv-cache-dtype=i8`.
2. A **profile**: a TOML file with the model, slot count and Radiance options in one place. See
   [`profiles/example.toml`](profiles/example.toml) for every key and
   [`profiles/qwen4-35b-a3b-iq4r-mtp.toml`](profiles/qwen4-35b-a3b-iq4r-mtp.toml) for a tuned one.
   Its `[model_options]` table holds Radiance per-model options, and `[memory]`, `[scheduler]` and
   `[server]` are passed through to Radiance's top-level sections.
3. `--template FILE`: a complete Radiance YAML config that already works at TP1, cloned for each
   replica.

Whichever you use, GPU-RAID0 sets each replica's port, cards, `tp` and VRAM cap itself, and the
router (not the replicas) checks API keys.

`--slots` matters most for throughput: it is both Radiance's `max-num-seqs` and the number of
requests the router sends to a replica at once. Raise it until a single card stops gaining tok/s,
then start the raid with that value.

## Serving other machines

The API listens on `127.0.0.1` unless you choose otherwise. To serve your network, set an API key
and open the address:

```bash
export RAID_KEY=$(openssl rand -hex 24)
./gpu-raid0 start --model M.rad --gateway-host 0.0.0.0 --api-key-env RAID_KEY
# clients send:  Authorization: Bearer <key>   (or X-Api-Key: <key>)
```

Replicas always listen on `127.0.0.1` only. Without `--api-key-env`, `start` warns that anyone who
can reach the port can use it.

## Configuration

Settings come from four places; the first one that sets a key wins:

1. the command line
2. the profile (`--profile`)
3. the machine config: `~/.config/gpu-raid0/config.toml`, or the file named by `$GPU_RAID0_CONFIG`
4. built-in defaults

The machine config is for things that belong to one computer rather than to a model: the Radiance
path, where models live (`model_dir`, so profiles can use relative model paths), the BetterBench
checkout, the preferred card order, per-card VRAM caps and extra environment variables. Keeping
those out of profiles keeps profiles shareable. Start from
[`profiles/config.example.toml`](profiles/config.example.toml).

`card_order` is worth setting on machines whose cards sit in unequal PCIe slots: list the fastest
first, and `--gpus 2` takes the first two.

## How the router works

The router (`gpu_raid0/router.py`) is one Python asyncio process using only the standard library.
At 256 concurrent streams on four replicas it uses about 2.5% of one CPU core and adds about 0.1 ms
to the time to first token.

- **Slots:** each replica takes at most `slots` requests at once. A request reserves its slot in
  the same step that picks the replica, so bursts spread evenly instead of piling onto one replica.
- **Least loaded:** a new conversation goes to the replica with the smallest share of its slots in
  use, then the least estimated work.
- **Prefix affinity:** a continuing conversation (same system prompt and first user turn, or the
  same `X-Session-Id` / `X-Affinity-Key` header) returns to the replica that holds its prefix
  cache, unless that replica is full or well above its fair share (`load_slack`).
- **Queue:** when every slot is busy, requests wait in a first-in, first-out queue in the router,
  and each freed slot goes to the oldest waiting request.
- **Failover:** a replica that refuses connections is marked down and the request goes elsewhere;
  429 and 503 answers are retried on another replica. Health is checked every 2 s.
- **Streaming:** server-sent events pass straight through. A client that disconnects cancels its
  request on the replica at once.
- **Visibility:** each response carries `X-Gpu-Raid0-Worker` naming the replica. `/health` is 200
  while any replica is up, and `/router/status` returns per-replica counters as JSON.

Router settings go in a profile's `[router]` table: `affinity` (true), `load_slack` (1.25),
`queue_when_full` (true), `queue_timeout_s` (600), `retry_busy` (true), `health_interval` (2.0),
`fall` (2), `max_body_mib` (512), `max_sessions` (200000).

## Benchmarking

`gpu-raid0 bench` runs [BetterBench](https://github.com/GGZ14/BetterBench) against the running raid.
It records GPU telemetry and run notes, and titles the report `<model> --Ncard GPU-RAID0`.

```bash
./gpu-raid0 bench --concurrency 128,256 --requests 1280    # concurrency levels only
./gpu-raid0 bench --full                                  # plus single-stream decode and prefill
```

BetterBench is found from `--betterbench`, `$GPU_RAID0_BETTERBENCH`, the machine config, or
`../BetterBench`. Reports go to its `runs/` folder.

The [BigCodeBench comparison](docs/bigcodebench.md) runs four TP1 Qwen4 replicas at C128 on
one shared pinned n-gram table and compares Radiance Looper on and off.

## Limits

- **Each replica holds its own copy of the model and its own KV cache.** Radiance sizes the KV
  cache to fill the card, so each card in the raid is fully used. Two raids cannot share a card.
- **The model is loaded once per card,** so start-up takes N loads (they run one after another).
- **Conversation state that lives on the server** (`previous_response_id`, server-side sessions)
  stays on the replica that created it. Send the whole conversation each turn, as most clients do.
- **Replicas are systemd user services.** If you start a raid over SSH and log out, systemd stops
  them unless lingering is on: `loginctl enable-linger $USER`.

## Troubleshooting

| symptom | fix |
| --- | --- |
| `Radiance executable not found` | set `GPU_RAID0_RADIANCE`, `--radiance`, or `radiance` in the machine config |
| `cannot bind ...: address in use` | another server holds the port: `--gateway-port` / `--worker-base-port`, or stop it |
| a card is already busy | `--skip-busy`, or `--cards` to choose free ones |
| a replica fails to load or runs out of memory | `./gpu-raid0 logs --replica N`; lower `--slots`, cap it with `--card-memory`, or add `[memory] gpu-headroom-mib` |
| Radiance cannot find ROCm libraries | add `LD_LIBRARY_PATH` under `[env]` in the machine config |
| `start` fails partway | it stops what it started; fix the cause and run `start` again |

`gpu-raid0 render DIR --model M.rad` writes the exact configs it would use, without touching the GPUs.

## Questions and bugs

Open an issue on GitHub. See [CONTRIBUTING.md](CONTRIBUTING.md) for what to include.

## Development

- `tests/run.sh` tests the router against mock replicas (no GPU needed, about a minute; uses ports
  9101–9122 and 9190–9191).
- `scripts/check-private.sh` checks the whole history for personal paths, emails and tokens.
- Changes are listed in [CHANGELOG.md](CHANGELOG.md); [RELEASING.md](RELEASING.md) describes how a
  release is made.

## License

[Apache License 2.0](LICENSE).
