#!/usr/bin/env bash
# Router tests on mock workers (ports 9101-9104, 9121-9122, routers 9190/9191). About a minute, light CPU.
set -u
T=$(dirname "$(readlink -f "$0")"); ROOT=$(dirname "$T"); cd "$T"
PIDS=()
cleanup() { kill "${PIDS[@]}" 2>/dev/null; wait 2>/dev/null; }
trap cleanup EXIT INT TERM
for p in 9101 9102 9103; do python3 mock_basic.py $p >/dev/null 2>&1 & PIDS+=($!); done
for p in 9121 9122; do python3 mock_slots.py $p 4 >/dev/null 2>&1 & PIDS+=($!); done
PYTHONPATH=$ROOT python3 -m gpu_raid0.router --config router-basic.json >/dev/null 2>&1 & PIDS+=($!)
PYTHONPATH=$ROOT python3 -m gpu_raid0.router --config router-slots.json >/dev/null 2>&1 & PIDS+=($!)
python3 - <<'PY' || { echo "routers did not come up"; exit 1; }
import json, time, urllib.request
deadline = time.time() + 20
for port, want in ((9190, 3), (9191, 2)):   # live mock workers each router must see (9104 stays dead)
    while True:
        try:
            st = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/router/status", timeout=1))
            if st["workers_up"] >= want:
                break
        except OSError:
            pass
        if time.time() > deadline:
            raise SystemExit(1)
        time.sleep(0.2)
PY
RC=0
echo "== basic"; python3 test_basic.py > basic.out 2>&1 || RC=1; sed -n '1,8p' basic.out | cut -c1-120; rm -f basic.out
echo "== slots, queue and edge cases"; python3 test_slots.py > slots.out 2>&1 || RC=1; grep -vE '^PASS' slots.out | cut -c1-160; rm -f slots.out
[ $RC = 0 ] && echo "ALL PASSED" || echo "FAILED"
exit $RC
