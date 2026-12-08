"""gpu-raid0: run one Radiance model as N side-by-side replicas behind one API port.

    gpu-raid0 cards                                   list the GPUs (HIP number, bus, UUID, VRAM in use)
    gpu-raid0 start --model M.rad --gpus 4            four TP1 replicas of any .rad, router on :8090
    gpu-raid0 start --profile profiles/X.toml         a saved profile (model settings, cards, ports)
    gpu-raid0 start ... --cards 0,2 --slots 64 --set num-speculative-tokens=2
    gpu-raid0 status | stop | logs [--name N]         a running raid (the only one, or --name)
    gpu-raid0 bench [--concurrency 128,256] [--requests N] [--full]
    gpu-raid0 check | render DIR                      validate / write configs, load nothing

Each replica is its own `radiance` process, pinned to its card(s) with ROCR_VISIBLE_DEVICES
(GPU UUIDs) and run as a transient systemd user service; `router.py` is the single
OpenAI-compatible front. Every option has a profile key of the same name (dashes -> underscores).
"""

import argparse
import copy
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from pathlib import Path

import yaml

GIB = 1024**3
RAM_FLOOR = 6 * GIB
PKG = Path(__file__).resolve().parent
ROOT = PKG.parent
KFD = Path("/sys/class/kfd/kfd/topology/nodes")
SYS_PCI = Path("/sys/bus/pci/devices")
SYSTEMCTL = ["systemctl", "--user"]
CONFIG = Path(os.environ.get("GPU_RAID0_CONFIG",
                            Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "gpu-raid0/config.toml"))


def machine_config():
    """This machine's settings (~/.config/gpu-raid0/config.toml or $GPU_RAID0_CONFIG): the same keys as a
    profile, applied under every profile. Paths in it are relative to its own folder."""
    if not CONFIG.is_file():
        return {}
    doc = tomllib.loads(CONFIG.read_text())
    for key in ("radiance", "radiance_home", "betterbench", "compact_report", "model_dir"):
        if doc.get(key):
            doc[key] = str((CONFIG.parent / os.path.expanduser(str(doc[key]))).resolve())
    return doc


def _default_radiance():
    if os.environ.get("GPU_RAID0_RADIANCE"):
        return os.environ["GPU_RAID0_RADIANCE"]
    return shutil.which("radiance") or str(ROOT.parent / "Radiance/build/bin/radiance")


def default_betterbench():
    return (os.environ.get("GPU_RAID0_BETTERBENCH") or machine_config().get("betterbench")
            or str(ROOT.parent / "BetterBench"))


DEFAULTS = {
    "card_order": [],                # preferred card order; cards not listed follow by number
    "slots": 32,                     # max-num-seqs per replica = router slots per replica
    "gateway_host": "127.0.0.1",     # this machine only; 0.0.0.0 serves the network (use an API key)
    "gateway_port": 8090,
    "worker_base_port": 8111,
    "load_ram_gib": 0,               # host RAM a replica needs free before it loads (0 = skip)
    "settle_seconds": 10,            # pause after each load before the next one
    "load_timeout_seconds": 920,
}


def runtime_root():
    return Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))


# ---------------------------------------------------------------- cards
@dataclass(frozen=True)
class Card:
    hip: int
    bus: str
    uuid: str

    @property
    def vram_used(self):
        return int((SYS_PCI / self.bus / "mem_info_vram_used").read_text())

    @property
    def vram_total(self):
        return int((SYS_PCI / self.bus / "mem_info_vram_total").read_text())

    @property
    def drm(self):
        d = SYS_PCI / self.bus / "drm"
        names = sorted(p.name for p in d.iterdir() if re.fullmatch(r"card\d+", p.name)) if d.exists() else []
        return names[0] if names else None


def discover_cards():
    """GPUs in KFD node order, which is the order HIP numbers them."""
    cards = []
    for node in sorted((p for p in KFD.iterdir() if p.name.isdigit()), key=lambda p: int(p.name)):
        props = dict(l.split() for l in (node / "properties").read_text().splitlines() if l.strip())
        if int(props.get("simd_count", 0)) == 0:
            continue
        loc, dom = int(props["location_id"]), int(props.get("domain", 0))
        bus = f"{dom:04x}:{loc >> 8:02x}:{(loc >> 3) & 0x1f:02x}.{loc & 7}"
        uid_path = SYS_PCI / bus / "unique_id"
        uid = int(uid_path.read_text().strip(), 16) if uid_path.exists() else 0
        cards.append(Card(len(cards), bus, f"GPU-{uid:016x}" if uid else ""))
    return cards


def ram_available():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("cannot read MemAvailable")


# ---------------------------------------------------------------- config
@dataclass(frozen=True)
class Worker:
    index: int
    cards: tuple
    port: int

    @property
    def label(self):
        return "gpu" + "+".join(str(c.hip) for c in self.cards)


def parse_value(text):
    return text if text in ("on", "off", "yes", "no") else yaml.safe_load(text)


def sanitize(name):
    return re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:40] or "raid"


class Raid:
    """Everything one raid needs, from a profile and/or command-line options."""

    def __init__(self, args):
        prof, base = {}, Path.cwd()
        mc = machine_config()
        if args.profile:
            path = Path(args.profile).resolve()
            prof, base = tomllib.loads(path.read_text()), path.parent
            self.profile = str(path)
        else:
            self.profile = None
        opt = lambda key: getattr(args, key, None)
        get = lambda key: opt(key) if opt(key) is not None else prof.get(key, mc.get(key, DEFAULTS.get(key)))
        resolve = lambda p: (base / os.path.expanduser(str(p))).resolve() if p else None
        merged = lambda key: {**mc.get(key, {}), **prof.get(key, {})}

        self.radiance = resolve(get("radiance") or _default_radiance())
        self.radiance_home = resolve(get("radiance_home")) or self.radiance.parent.parent / "radiance_home"
        self.workdir = resolve(get("working_directory")) or self.radiance.parent.parent
        self.template = resolve(get("template"))
        model = get("model")
        if model and not re.fullmatch(r"[\w.-]+/[\w.-]+", str(model)):
            m = Path(os.path.expanduser(str(model)))
            model_dir = get("model_dir")   # relative model paths: under model_dir when one is set
            self.model = (Path(model_dir) / m).resolve() if model_dir and not m.is_absolute() else resolve(m)
        else:
            self.model = model
        if not (self.template or self.model):
            raise ValueError("give --model PATH.rad (or a profile with model = ...), or a template config")
        stem = Path(str(self.model)).stem if self.model else self.template.stem
        self.name = sanitize(get("name") or stem)
        self.model_options = dict(prof.get("model_options", {}))
        for item in opt("set") or []:
            k, _, v = item.partition("=")
            self.model_options[k.strip()] = parse_value(v.strip())
        self.extra = {k: merged(k) for k in ("server", "memory", "scheduler", "defaults") if k in prof or k in mc}
        self.env = {k: str(v) for k, v in merged("env").items()}
        self.slots = int(get("slots"))
        self.gateway_host = get("gateway_host")
        self.api_key_env = get("api_key_env")
        self.gateway_port = int(get("gateway_port"))
        self.base_port = int(get("worker_base_port"))
        self.card_memory = {int(k): int(v) for k, v in merged("card_memory_mib").items()}
        for item in opt("card_memory") or []:
            k, _, v = item.partition("=")
            self.card_memory[int(k)] = int(v)
        self.load_ram_gib = int(get("load_ram_gib"))
        self.settle = int(get("settle_seconds"))
        self.load_timeout = int(get("load_timeout_seconds"))
        self.router = dict(prof.get("router", {}))
        self.title = get("title")
        self.workers = self._workers(get("cards"), get("gpus"), get("tp") or 1, get("card_order"),
                                     bool(opt("skip_busy")))
        ports = [w.port for w in self.workers] + [self.gateway_port]
        if len(set(ports)) != len(ports):
            raise ValueError("gateway_port collides with a worker port")

    def _workers(self, cards_spec, gpus, tp, order, skip_busy):
        cards = [c for c in discover_cards() if c.uuid]
        by_hip = {c.hip: c for c in cards}
        if cards_spec is not None:  # explicit: [0, 2], "0,2", "0+2,1+3", [[0, 2], [1, 3]]
            if isinstance(cards_spec, str):
                groups = [[int(x) for x in g.split("+")] for g in cards_spec.split(",") if g]
            else:
                groups = [[g] if isinstance(g, int) else list(g) for g in cards_spec]
        else:  # a count (default: every usable card), taken in the preferred order
            ranked = [by_hip[h] for h in order if h in by_hip] + [c for c in cards if c.hip not in order]
            if skip_busy:
                ranked = [c for c in ranked if c.vram_used < GIB]
            tp = int(tp)
            n = int(gpus) if gpus not in (None, "all") else len(ranked) // tp
            if n < 1 or n * tp > len(ranked):
                raise ValueError(f"asked for {n} replica(s) x {tp} card(s); {len(ranked)} usable card(s)"
                                 + (" free" if skip_busy else ""))
            groups = [[c.hip for c in ranked[i * tp:(i + 1) * tp]] for i in range(n)]
        flat = [c for g in groups for c in g]
        if not groups or len(flat) != len(set(flat)):
            raise ValueError("each card may serve one replica only")
        if len({len(g) for g in groups}) != 1:
            raise ValueError("every replica must use the same number of cards")
        for c in flat:
            if c not in by_hip:
                raise ValueError(f"HIP card {c} not usable (usable: {sorted(by_hip)})")
        return tuple(Worker(i, tuple(by_hip[c] for c in g), self.base_port + i) for i, g in enumerate(groups))

    # ---- names
    @property
    def runtime(self):
        return runtime_root() / f"gpu-raid0-{self.name}"

    def unit(self, w):
        return f"gpu-raid0-{self.name}-w{w.index}.service"

    @property
    def router_unit(self):
        return f"gpu-raid0-{self.name}-router.service"

    @property
    def probe_host(self):
        return "127.0.0.1" if self.gateway_host in ("0.0.0.0", "::") else self.gateway_host

    @property
    def tp(self):
        return len(self.workers[0].cards)

    @property
    def model_file(self):
        return Path(str(self.model)).name if self.model else "?"

    def report_title(self):
        stem = Path(self.model_file).stem if self.model else self.name
        return self.title or f"{stem} --{len(self.workers)}card GPU-RAID0"

    # ---- rendering
    def base_doc(self):
        if self.template:
            doc = yaml.safe_load(self.template.read_text())
            if self.model:  # a model path given alongside a template replaces every model's file
                for spec in doc.get("models", {}).values():
                    spec["model"] = str(self.model)
        else:
            stem = Path(str(self.model)).stem
            doc = {"models": {self.name: {"aliases": sorted({"default", stem} - {self.name}),
                                          "model": str(self.model)}}}
        for section, values in self.extra.items():
            doc.setdefault(section, {}).update(values)
        doc.setdefault("scheduler", {}).setdefault("load-timeout", f"{self.load_timeout - 20}s")
        for spec in doc.get("models", {}).values():
            spec.setdefault("max-num-seqs", self.slots)
            spec.update(self.model_options)
        return doc

    def worker_yaml(self, w, base):
        doc = copy.deepcopy(base)
        server = doc.setdefault("server", {})
        key_env = server.pop("api-key-env", None)
        server.pop("api-key", None)
        server.update({"host": "127.0.0.1", "port": w.port})
        doc["cards"] = list(range(len(w.cards)))
        caps = [self.card_memory[c.hip] for c in w.cards if c.hip in self.card_memory]
        if caps:
            mem = doc.setdefault("memory", {})
            mem.pop("gpu-headroom-mib", None)  # radiance takes one or the other
            mem["gpu-memory-mib"] = min(caps)
        models = doc.get("models") or {}
        if not models:
            raise ValueError("the config names no models")
        for spec in models.values():
            spec["tp"] = len(w.cards)
            spec.pop("cards", None)
        head = (f"# GPU-RAID0 '{self.name}' replica {w.index} on HIP {[c.hip for c in w.cards]} "
                f"({', '.join(c.bus for c in w.cards)})\n")
        return head + yaml.safe_dump(doc, sort_keys=False), key_env

    def files(self):
        base = self.base_doc()
        out, key_env = {}, None
        for w in self.workers:
            out[f"worker-{w.index}.yaml"], key_env = self.worker_yaml(w, base)
        seqs = [m.get("max-num-seqs", 0) for m in base["models"].values()]
        slots = min(seqs) if all(isinstance(s, int) and s > 0 for s in seqs) else 0
        router = {"listen_host": self.gateway_host, "listen_port": self.gateway_port,
                  "workers": [{"name": w.label, "host": "127.0.0.1", "port": w.port, "slots": slots}
                              for w in self.workers]}
        router.update(self.router)
        key_env = self.api_key_env or key_env
        if key_env:
            router["api_key_env"] = key_env
        out["router.json"] = json.dumps(router, indent=2) + "\n"
        state = {"name": self.name, "model": str(self.model), "model_file": self.model_file,
                 "profile": self.profile, "radiance": str(self.radiance), "tp": self.tp,
                 "slots": slots, "gateway_port": self.gateway_port, "probe_host": self.probe_host,
                 "title": self.report_title(), "model_names": list(base["models"]),
                 "workers": [{"index": w.index, "label": w.label, "port": w.port, "unit": self.unit(w),
                              "cards": [c.__dict__ for c in w.cards]} for w in self.workers],
                 "router_unit": self.router_unit, "options": base["models"][next(iter(base["models"]))]}
        out["state.json"] = json.dumps(state, indent=2) + "\n"
        return out, key_env

    def worker_env(self, w):
        env = dict(self.env)
        env["ROCR_VISIBLE_DEVICES"] = ",".join(c.uuid for c in w.cards)
        env["HIP_VISIBLE_DEVICES"] = ",".join(str(i) for i in range(len(w.cards)))
        env.setdefault("RADIANCE_HOME", str(self.radiance_home))
        return env


def write_files(folder, files):
    folder.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (folder / name).write_text(content)


# ---------------------------------------------------------------- systemd + probes
def run(args, **kw):
    return subprocess.run([str(a) for a in args], check=True, **kw)


def state(unit):
    return subprocess.run([*SYSTEMCTL, "is-active", unit], capture_output=True, text=True).stdout.strip() or "unknown"


def http_get(host, port, path, timeout=2):
    c = HTTPConnection(host, port, timeout=timeout)
    try:
        c.request("GET", path)
        r = c.getresponse()
        return r.status, r.read()
    except (OSError, HTTPException):
        return None, b""
    finally:
        c.close()


def healthy(host, port):
    return http_get(host, port, "/health")[0] == 200


def wait_healthy(unit, host, port, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if state(unit) not in ("active", "activating"):
            raise RuntimeError(f"{unit} exited before it was ready: journalctl --user -u {unit}")
        if healthy(host, port):
            return
        time.sleep(2)
    raise RuntimeError(f"{unit} gave no /health within {seconds} s")


def port_free(host, port):
    """Nothing listening there. (Not a bind test: closed connections leave TIME-WAIT sockets for
    60 s that a plain bind trips on, while radiance and the router bind with SO_REUSEADDR.)"""
    probe = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex((probe, port)) != 0


def require_free_port(host, port, grace=20):
    """A server that was just stopped can hold its port for a few seconds while it exits."""
    deadline = time.monotonic() + grace
    while not port_free(host, port):
        if time.monotonic() > deadline:
            raise RuntimeError(f"cannot bind {host}:{port}: address in use (another server?)")
        time.sleep(1)


def launch(unit, argv, properties=(), env=None):
    subprocess.run([*SYSTEMCTL, "reset-failed", unit], capture_output=True)
    opts = [f"--property={p}" for p in properties] + [f"--setenv={k}={v}" for k, v in (env or {}).items()]
    run(["systemd-run", "--user", "--collect", "--quiet", f"--unit={unit}", *opts, "--", *argv])


def stop_units(units):
    errors = []
    for unit in units:
        try:
            if state(unit) in ("active", "activating", "reloading"):
                run([*SYSTEMCTL, "stop", unit])
            left = state(unit)
            if left not in ("inactive", "failed", "unknown"):
                errors.append(f"{unit} is still {left}")
        except subprocess.CalledProcessError as e:
            errors.append(f"{unit}: {e}")
    return errors


# ---------------------------------------------------------------- actions
def validate(raid, folder, key_env):
    for tool in ("systemctl", "systemd-run"):
        if not shutil.which(tool):
            raise RuntimeError(f"missing command: {tool}")
    if not os.access(raid.radiance, os.X_OK):
        raise RuntimeError(f"Radiance executable not found: {raid.radiance} (set --radiance or GPU_RAID0_RADIANCE)")
    if raid.model and isinstance(raid.model, Path) and not raid.model.is_file():
        raise RuntimeError(f"model file not found: {raid.model}")
    if key_env and not os.environ.get(key_env):
        raise RuntimeError(f"the config asks for api-key-env {key_env}; export it before start")
    for w in raid.workers:
        r = subprocess.run([raid.radiance, "--config", folder / f"worker-{w.index}.yaml", "--check"],
                           env=os.environ | raid.worker_env(w), cwd=raid.workdir, capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"radiance --check failed for replica {w.index}:\n{(r.stderr or r.stdout)[-2000:]}")
        print(f"replica {w.index}: HIP {[c.hip for c in w.cards]} {[c.bus for c in w.cards]} "
              f"-> 127.0.0.1:{w.port}  check ok", flush=True)


def start(raid):
    folder = raid.runtime
    files, key_env = raid.files()
    router_up = state(raid.router_unit) == "active"
    running = {w for w in raid.workers if state(raid.unit(w)) == "active"}
    if (running or router_up) and any(not (folder / n).is_file() or (folder / n).read_text() != c
                                      for n, c in files.items() if n != "state.json"):
        raise RuntimeError(f"raid '{raid.name}' is running with a different configuration; stop it first")
    write_files(folder, files)
    validate(raid, folder, key_env)
    if not router_up:
        require_free_port(raid.gateway_host, raid.gateway_port)
    for w in raid.workers:
        if w not in running:
            require_free_port("127.0.0.1", w.port)
            for c in w.cards:
                if c.vram_used >= GIB:
                    raise RuntimeError(f"HIP {c.hip} ({c.bus}) already holds {c.vram_used / GIB:.1f} GiB: "
                                       "another GPU job is running (pick other cards, or --skip-busy)")
    started = []
    try:
        for w in raid.workers:
            unit = raid.unit(w)
            if w in running:
                continue
            need = raid.load_ram_gib * GIB + RAM_FLOOR
            if raid.load_ram_gib and ram_available() < need:
                raise RuntimeError(f"{ram_available() / GIB:.1f} GiB host RAM free; replica {w.index} needs {need / GIB:.0f}")
            print(f"starting replica {w.index} on HIP {[c.hip for c in w.cards]} ...", flush=True)
            t0 = time.monotonic()
            launch(unit, [raid.radiance, "--config", folder / f"worker-{w.index}.yaml"],
                   properties=(f"WorkingDirectory={raid.workdir}", "LimitMEMLOCK=infinity",
                               "SendSIGKILL=no", "TimeoutStopSec=120s"), env=raid.worker_env(w))
            started.append(unit)
            wait_healthy(unit, "127.0.0.1", w.port, raid.load_timeout)
            print(f"  ready in {time.monotonic() - t0:.0f} s", flush=True)
            if raid.settle and w is not raid.workers[-1]:
                time.sleep(raid.settle)
                if not healthy("127.0.0.1", w.port):
                    raise RuntimeError(f"{unit} lost /health while settling")
            for c in w.cards:
                cap = raid.card_memory.get(c.hip)
                if cap and c.vram_used > (cap + 512) << 20:
                    raise RuntimeError(f"replica {w.index} exceeds HIP {c.hip}'s {cap} MiB cap")
        if not router_up:
            launch(raid.router_unit, [sys.executable, "-m", "gpu_raid0.router", "--config", folder / "router.json"],
                   properties=("Restart=on-failure", "TimeoutStopSec=10s", f"WorkingDirectory={ROOT}"),
                   env={"PYTHONPATH": str(ROOT), **({key_env: os.environ[key_env]} if key_env else {})})
            started.append(raid.router_unit)
        wait_healthy(raid.router_unit, raid.probe_host, raid.gateway_port, 30)
    except (OSError, RuntimeError, subprocess.CalledProcessError, KeyboardInterrupt):
        for err in stop_units(reversed(started)):
            print(f"rollback: {err}", file=sys.stderr)
        raise
    model_id = next(iter(raid.base_doc()["models"]))
    print(f"GPU-RAID0 '{raid.name}': {len(raid.workers)} x TP{raid.tp} replicas, "
          f"OpenAI base URL http://{raid.probe_host}:{raid.gateway_port}/v1 (model id: {model_id})")
    if raid.probe_host != raid.gateway_host:
        auth = "API key required" if json.loads((folder / "router.json").read_text()).get("api_key_env") \
            else "NO API key: anyone who can reach this port can use it (see --api-key-env)"
        print(f"listening on all interfaces ({raid.gateway_host}:{raid.gateway_port}); {auth}")


# ---- commands that act on a running raid (found by its state file)
def running_states():
    out = []
    for d in sorted(runtime_root().glob("gpu-raid0-*")):
        f = d / "state.json"
        if f.is_file():
            st = json.loads(f.read_text())
            if any(state(w["unit"]) in ("active", "activating") for w in st["workers"]) or state(st["router_unit"]) == "active":
                out.append(st)
    return out


def find_state(name):
    if name:
        f = runtime_root() / f"gpu-raid0-{sanitize(name)}" / "state.json"
        if not f.is_file():
            raise RuntimeError(f"no raid named '{name}' has been started")
        return json.loads(f.read_text())
    live = running_states()
    if len(live) != 1:
        raise RuntimeError("no raid is running" if not live else
                           "several raids are running; pick one with --name: " + ", ".join(s["name"] for s in live))
    return live[0]


def status(st):
    print(f"GPU-RAID0 '{st['name']}'  {st['model_file']}  {len(st['workers'])} x TP{st['tp']}, "
          f"{st['slots'] or '-'} slots a replica, port {st['gateway_port']}")
    for w in st["workers"]:
        vram = ", ".join(f"{int((SYS_PCI / c['bus'] / 'mem_info_vram_used').read_text()) / GIB:.1f}" for c in w["cards"])
        print(f"  replica {w['index']} {w['label']:<8} :{w['port']} {state(w['unit']):<9} "
              f"health={'ok' if healthy('127.0.0.1', w['port']) else 'down':<4} VRAM {vram} GiB")
    print(f"  router :{st['gateway_port']} {state(st['router_unit'])}")
    code, body = http_get(st["probe_host"], st["gateway_port"], "/router/status")
    if code == 200:
        doc = json.loads(body)
        print(f"  {doc['requests']} requests, {doc['workers_up']} of {len(doc['workers'])} up, "
              f"{doc.get('queued', 0)} queued; " + "; ".join(
                  f"{x['name']} {x['inflight']}/{x.get('slots') or '-'} in flight, {x['total']} total"
                  for x in doc["workers"]))


def stop(st):
    errors = stop_units([st["router_unit"], *(w["unit"] for w in reversed(st["workers"]))])
    if errors:
        raise RuntimeError("\n".join(errors))
    # Wait until every replica has really let go of its port and its cards' VRAM.
    deadline = time.monotonic() + 60
    busy = lambda: [w for w in st["workers"] if not port_free("127.0.0.1", w["port"]) or any(
        int((SYS_PCI / c["bus"] / "mem_info_vram_used").read_text()) >= GIB for c in w["cards"])]
    while busy() and time.monotonic() < deadline:
        time.sleep(1)
    left = busy()
    print(f"GPU-RAID0 '{st['name']}' stopped" + (f" (still releasing: {', '.join(w['label'] for w in left)})" if left else ""))


def logs(st, replica, lines):
    unit = st["router_unit"] if replica is None else st["workers"][replica]["unit"]
    subprocess.run(["journalctl", "--user", "-u", unit, "--no-pager", "-n", str(lines), "-o", "cat"])


def lock(name):
    import fcntl
    d = runtime_root() / f"gpu-raid0-{name}"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    f = (d / "operation.lock").open("a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as e:
        raise RuntimeError(f"another gpu-raid0 command is running for '{name}'") from e
    return f


def add_raid_options(p):
    g = p.add_argument_group("raid options (each overrides the profile key of the same name)")
    g.add_argument("--profile", help="a TOML profile (see profiles/)")
    g.add_argument("--model", help="the .rad file every replica serves")
    g.add_argument("--template", help="a working Radiance YAML config to clone per replica, instead of --model's defaults")
    g.add_argument("--name", help="raid name (default: the model file's name)")
    g.add_argument("--gpus", help="number of replicas (default: every usable card), taken in card_order")
    g.add_argument("--cards", help="exact cards: 0,2 (TP1 replicas) or 0+2,1+3 (TP2 replicas)")
    g.add_argument("--tp", type=int, help="cards per replica when --gpus counts (default 1)")
    g.add_argument("--skip-busy", action="store_true", help="with --gpus, skip cards already holding VRAM")
    g.add_argument("--slots", type=int, help="max-num-seqs per replica (default 32)")
    g.add_argument("--set", action="append", metavar="KEY=VALUE", help="a Radiance model option, e.g. kv-cache-dtype=i8")
    g.add_argument("--card-memory", action="append", metavar="HIP=MIB", help="cap one card's VRAM, e.g. 3=30720")
    g.add_argument("--gateway-port", dest="gateway_port", type=int, help="API port (default 8090)")
    g.add_argument("--gateway-host", dest="gateway_host", help="API listen address (default 127.0.0.1; 0.0.0.0 = the network)")
    g.add_argument("--api-key-env", dest="api_key_env", metavar="VAR",
                   help="require the API key held in environment variable VAR (Bearer or X-Api-Key)")
    g.add_argument("--worker-base-port", dest="worker_base_port", type=int, help="first replica port (default 8111)")
    g.add_argument("--radiance", help="the radiance binary (default: $GPU_RAID0_RADIANCE, the config file, radiance on PATH, "
                   "or ../Radiance/build/bin/radiance)")
    g.add_argument("--title", help="report title (default '<model> --Ncard GPU-RAID0')")


def main(argv=None):
    p = argparse.ArgumentParser(prog="gpu-raid0", description=__doc__.split("\n")[0],
                                epilog=__doc__.split("\n", 2)[2], formatter_class=argparse.RawDescriptionHelpFormatter)
    from . import __version__
    p.add_argument("--version", action="version", version=f"gpu-raid0 {__version__}")
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("cards", help="list GPUs (HIP number, PCI bus, UUID, VRAM in use)")
    for name, text in (("check", "write the configs and run radiance --check on them; load nothing"),
                       ("start", "load the replicas one by one, then start the router")):
        add_raid_options(sub.add_parser(name, help=text))
    r = sub.add_parser("render", help="write the configs to a folder")
    add_raid_options(r)
    r.add_argument("directory", type=Path)
    for name, text in (("status", "replicas, health, VRAM and router counters"),
                       ("stop", "stop the router and replicas; waits until VRAM and ports are free")):
        sub.add_parser(name, help=text).add_argument("--name", help="which raid, when more than one runs")
    sub.add_parser("ls", help="list running raids")
    lg = sub.add_parser("logs", help="router log, or a replica's with --replica N")
    lg.add_argument("--name")
    lg.add_argument("--replica", type=int, help="a replica's log instead of the router's")
    lg.add_argument("-n", type=int, default=60)
    b = sub.add_parser("bench", help="BetterBench through a running raid")
    b.add_argument("--name")
    b.add_argument("--concurrency", default="128,256", help="levels, e.g. 1,64 or 128,256")
    b.add_argument("--requests", type=int, default=1280, help="requests at each level")
    b.add_argument("--full", action="store_true", help="also single-stream decode and the prefill sweep to 128K")
    b.add_argument("--title")
    b.add_argument("--note", action="append", default=[], metavar="KEY=VALUE")
    b.add_argument("--betterbench", default=None, help="BetterBench checkout (default: $GPU_RAID0_BETTERBENCH, "
                   "the config file, or ../BetterBench)")
    args = p.parse_args(argv)

    if args.action == "cards":
        for c in discover_cards():
            used = f"{c.vram_used / GIB:5.1f} / {c.vram_total / GIB:.0f} GiB" if c.uuid else ""
            print(f"HIP {c.hip}  {c.bus}  {c.uuid or '(no UUID: not usable)':<22} {used}")
        return
    if args.action == "ls":
        for st in running_states():
            print(f"{st['name']:<24} {len(st['workers'])} x TP{st['tp']}  :{st['gateway_port']}  {st['model_file']}")
        return
    if args.action in ("status", "stop", "logs", "bench"):
        st = find_state(args.name)
        if args.action == "status":
            return status(st)
        if args.action == "logs":
            return logs(st, args.replica, args.n)
        if args.action == "bench":
            from .bench import bench
            return bench(st, args)
        with lock(st["name"]):
            return stop(st)
    raid = Raid(args)
    if args.action == "render":
        write_files(args.directory, raid.files()[0])
        print(f"wrote {len(raid.workers)} replica configs + router.json to {args.directory}")
        return
    with lock(raid.name):
        if args.action == "check":
            with tempfile.TemporaryDirectory(dir=raid.runtime) as scratch:
                files, key_env = raid.files()
                write_files(Path(scratch), files)
                validate(raid, Path(scratch), key_env)
        else:
            start(raid)


def entry():
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as e:
        print(f"gpu-raid0: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
