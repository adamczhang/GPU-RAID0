#!/usr/bin/env bash
# Cut a release:  scripts/release.sh X.Y.Z [--push]
#  1. checks: on main, clean tree, up to date with origin, version above the last tag, [Unreleased] not empty
#  2. moves CHANGELOG [Unreleased] to [X.Y.Z] - today and bumps gpu_raid0/__init__.py
#  3. runs the private-info check and the router tests
#  4. commits "Release vX.Y.Z" and makes the annotated tag vX.Y.Z
#  5. --push: pushes main and the tag; GitHub Actions (release.yml) then tests again and publishes
#     the GitHub Release with the CHANGELOG section as its notes. Without --push it prints the command.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
V=${1:-}; PUSH=${2:-}
die() { echo "release: $*" >&2; exit 1; }
[[ "$V" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-(rc|beta|alpha)\.[0-9]+)?$ ]] || die "usage: scripts/release.sh X.Y.Z[-rc.N] [--push]"
[ "$(git branch --show-current)" = main ] || die "not on main"
[ -z "$(git status --porcelain)" ] || die "working tree not clean"
git rev-parse -q --verify "refs/tags/v$V" >/dev/null && die "tag v$V exists"
if git remote get-url origin >/dev/null 2>&1; then
  git fetch -q origin main --tags
  [ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] || die "main differs from origin/main (pull or push first)"
fi
LAST=$(git tag -l 'v[0-9]*' --sort=-v:refname | head -1); LAST=${LAST#v}
python3 - "${LAST:-0.0.0}" "$V" <<'PY' || die "version $V must be greater than the last release ${LAST:-none}"
import re, sys
key = lambda v: [int(x) for x in re.findall(r"\d+", v.split("-")[0])] + [0 if "-" in v else 1]
sys.exit(0 if key(sys.argv[2]) > key(sys.argv[1]) else 1)
PY

python3 - "$V" <<'PY' || die "CHANGELOG.md: nothing under ## [Unreleased]"
import re, sys, datetime
v = sys.argv[1]; p = "CHANGELOG.md"; s = open(p).read()
m = re.search(r"^## \[Unreleased\]\n(.*?)(?=^## \[|\Z)", s, re.S | re.M)
if not m or not m.group(1).strip():
    sys.exit(1)
today = datetime.date.today().isoformat()
s = s[:m.start()] + f"## [Unreleased]\n\n## [{v}] - {today}\n\n{m.group(1).strip()}\n\n" + s[m.end():]
open(p, "w").write(s)
PY
sed -i "s/__version__ = \".*\"/__version__ = \"$V\"/" gpu_raid0/__init__.py

scripts/check-private.sh || { git checkout -- CHANGELOG.md gpu_raid0/__init__.py; die "private-info check failed"; }
python3 -m compileall -q gpu_raid0 tests || { git checkout -- CHANGELOG.md gpu_raid0/__init__.py; die "compile failed"; }
bash tests/run.sh || { git checkout -- CHANGELOG.md gpu_raid0/__init__.py; die "tests failed"; }
[ "$(./gpu-raid0 --version)" = "gpu-raid0 $V" ] || die "version string mismatch"

git add CHANGELOG.md gpu_raid0/__init__.py
git commit -q -m "Release v$V"
git tag -a "v$V" -m "GPU-RAID0 $V"
# the release commit and tag are new: check them too
scripts/check-private.sh >/dev/null || { git tag -d "v$V"; git reset -q --hard HEAD~1; die "private-info check failed on the release commit"; }
echo "release v$V committed and tagged"
if [ "$PUSH" = --push ]; then
  git push origin main "v$V"
  echo "pushed; GitHub Actions will publish the release"
else
  echo "to publish: git push origin main v$V"
fi
