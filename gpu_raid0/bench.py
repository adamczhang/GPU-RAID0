"""BetterBench through a running GPU-RAID0 raid; the report is titled '<model> --Ncard GPU-RAID0'."""

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from .cli import SYS_PCI, default_betterbench, http_get, machine_config


def _telemetry(cards, path, stop):
    hw = []
    for c in cards:
        dev = SYS_PCI / c["bus"]
        mons = list((dev / "hwmon").glob("hwmon*")) if (dev / "hwmon").exists() else []
        hw.append((c["hip"], dev, mons[0] if mons else None))
    read = lambda p, div=1: int(p.read_text()) // div if p and p.exists() else -1
    with open(path, "w") as f:
        f.write("time,hip,busy_pct,power_w,junction_c,sclk_mhz\n")
        while not stop.wait(1.0):
            t = int(time.time())
            for hip, dev, h in hw:
                f.write(f"{t},{hip},{read(dev / 'gpu_busy_percent')},{read(h and h / 'power1_average', 10**6)},"
                        f"{read(h and h / 'temp2_input', 1000)},{read(h and h / 'freq1_input', 10**6)}\n")
            f.flush()


def _power_cap(cards):
    try:
        h = next((SYS_PCI / cards[0]["bus"] / "hwmon").glob("hwmon*"))
        return str(int((h / "power1_cap").read_text()) // 10**6)
    except (StopIteration, OSError, ValueError):
        return "?"


def _engine(radiance):
    src = Path(radiance).resolve().parent.parent.parent
    try:
        ver = subprocess.run(["git", "-C", src, "describe", "--tags"], capture_output=True, text=True).stdout.strip()
        sha = subprocess.run(["git", "-C", src, "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
        return f"radiance {ver} ({sha})" if sha else "radiance"
    except OSError:
        return "radiance"


def bench(st, args):
    bb = Path(args.betterbench or default_betterbench())
    if not (bb / "betterbench").is_dir():
        raise RuntimeError(f"BetterBench not found at {bb} (set --betterbench or GPU_RAID0_BETTERBENCH)")
    host, port = st["probe_host"], st["gateway_port"]
    if http_get(host, port, "/health")[0] != 200:
        raise RuntimeError(f"raid '{st['name']}' is not answering on :{port}")
    levels = [int(x) for x in args.concurrency.split(",") if x]
    n = len(st["workers"])
    title = args.title or st["title"]
    slug = f"{Path(st['model_file']).stem}--{n}card-GPU-RAID0-c{'c'.join(map(str, levels))}"
    run = bb / "runs" / f"{datetime.now():%Y%m%d-%H%M%S}-{slug}"
    run.mkdir(parents=True)
    cfg = {"warmup": 2, "runs_per_category": 6, "concurrency_levels": levels,
           "concurrency_requests": args.requests, "prefill_depths": [2000, 8000, 32000, 128000],
           "prefill_runs": 3, "prefill_warmup": 1, "timeout_s": 1800.0}
    (run / "config.json").write_text(json.dumps(cfg, indent=2))
    opts = st.get("options", {})
    cards = [c for w in st["workers"] for c in w["cards"]]
    notes = {
        "server": f"radiance x{n} + GPU-RAID0 router", "server_engine": _engine(st["radiance"]), "os": "linux",
        "model_file": st["model_file"], "tp": f"{st['tp']} x{n} replicas (GPU-RAID0)",
        "cards": ", ".join(f"HIP {'+'.join(str(c['hip']) for c in w['cards'])}" for w in st["workers"]),
        "max_num_seqs": f"{st['slots']} a replica ({st['slots'] * n if st['slots'] else '?'} total)",
        "kv_dtype": str(opts.get("kv-cache-dtype", "default")),
        "speculation": str(opts.get("num-speculative-tokens", "auto")), "power_cap_w": _power_cap(cards),
        "router": "GPU-RAID0: slot reservation, FIFO queue, session affinity",
    }
    for item in args.note:
        k, _, v = item.partition("=")
        notes[k] = v
    model_id = st["model_names"][0]
    cmd = [sys.executable, "-X", "utf8", "-m", "betterbench.cli", "run", "--endpoint", f"http://{host}:{port}/v1",
           "--model", model_id, "--name", slug, "--out", str(run / "results.json"), "--config", str(run / "config.json"),
           "--max-model-len", str(opts.get("max-model-len", 200000))]
    for k, v in notes.items():
        cmd += ["--note", f"{k}={v}"]
    if not args.full:
        cmd.append("--concurrency")
    env = os.environ | {"BETTERBENCH_NO_UPDATE_CHECK": "1", "PYTHONPATH": str(bb), "PYTHONUNBUFFERED": "1"}
    stop = threading.Event()
    tele = threading.Thread(target=_telemetry, args=(cards, run / "cards.csv", stop), daemon=True)
    tele.start()
    (run / "router-before.json").write_bytes(http_get(host, port, "/router/status")[1])
    print(f"BetterBench '{title}': concurrency {levels} x {args.requests}{' + decode + prefill' if args.full else ''}"
          f" -> {run}", flush=True)
    with open(run / "bench.log", "w") as log:
        rc = subprocess.run(cmd, cwd=bb, env=env, stdout=log, stderr=subprocess.STDOUT).returncode
    stop.set()
    (run / "router-after.json").write_bytes(http_get(host, port, "/router/status")[1])
    if rc:
        raise RuntimeError(f"BetterBench failed (exit {rc}); see {run / 'bench.log'}")
    res = json.loads((run / "results.json").read_text())
    res["env"]["model"] = title
    (run / "results.json").write_text(json.dumps(res, indent=2))
    sys.path.insert(0, str(bb))
    from betterbench.html_report import render_html
    (run / "results.html").write_text(render_html(res))
    post = os.environ.get("GPU_RAID0_REPORT_HOOK") or machine_config().get("compact_report")
    if post and Path(post).is_file():   # optional: a script that restyles results.html in place
        subprocess.run([sys.executable, "-I", post, str(run / "results.html")], capture_output=True)
    for c in res.get("concurrency", []):
        t = sorted(c["ttft_ms"])
        print(f"c{c['level']}: {c['aggregate_tps']:.1f} tok/s aggregate, {c['ok']}/{c['requests']} ok, "
              f"TTFT p50 {t[len(t) // 2]:.0f} ms")
    print(f"report: {run / 'results.html'}")
