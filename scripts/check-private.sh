#!/usr/bin/env bash
# Fail if personal information is in the repo: every file of every commit, the working tree
# (tracked and untracked, not ignored), and commit metadata.
#   scripts/check-private.sh            (run by scripts/release.sh and CI)
# Generic checks: home-folder paths, mount paths, emails that are not noreply addresses, tokens,
# private keys, GPU UUIDs.
# Personal names, host names and drive labels go in a pattern file that stays OUT of the repo
# (one case-sensitive extended regex per line, # comments allowed):
#   $GPU_RAID0_PRIVATE_PATTERNS, ~/.config/gpu-raid0/private-patterns, or ./.private-patterns (gitignored)
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
fail=0
PATTERNS=(
  '/home/[a-z][a-z0-9_.-]*/'
  '/run/media/[a-z]'
  '/Users/[A-Za-z]'
  '[A-Za-z]:\\\\Users\\\\'
  '(ghp_|gho_|github_pat_|glpat-|xox[bp]-)[A-Za-z0-9_]{10,}'
  '-----BEGIN [A-Z ]*PRIVATE KEY-----'
  'GPU-[0-9a-f]{16}'                     # a real GPU UUID (hardware serial)
)
for f in "${GPU_RAID0_PRIVATE_PATTERNS:-}" "${XDG_CONFIG_HOME:-$HOME/.config}/gpu-raid0/private-patterns" .private-patterns; do
  [ -n "$f" ] && [ -f "$f" ] || continue
  while IFS= read -r line; do
    [[ -z "$line" || "$line" == \#* ]] || PATTERNS+=("$line")
  done < "$f"
  echo "using local patterns: $f"
done
EMAIL='[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'
ALLOWED_EMAIL='(noreply|no-reply)[@.]|@example\.(com|org)|users\.noreply\.github\.com'
SELF='scripts/check-private.sh'

revs=$(git rev-list --all)
for pat in "${PATTERNS[@]}"; do
  # shellcheck disable=SC2086
  hits=$( { git grep -I -n -E -e "$pat" $revs -- . ":!$SELF" 2>/dev/null | cut -d: -f2-
            git grep -I -n -E --untracked -e "$pat" -- . ":!$SELF" 2>/dev/null; } | sort -u | head -20 || true)
  if [ -n "$hits" ]; then echo "FOUND /$pat/:"; echo "$hits" | cut -c1-160 | sed 's/^/  /'; fail=1; fi
done
# shellcheck disable=SC2086
emails=$( { git grep -I -h -o -E -e "$EMAIL" $revs -- . ":!$SELF" 2>/dev/null
             git grep -I -h -o -E --untracked -e "$EMAIL" -- . ":!$SELF" 2>/dev/null; } | grep -v -E "$ALLOWED_EMAIL" | sort -u || true)
if [ -n "$emails" ]; then echo "FOUND emails in files:"; echo "$emails" | sed 's/^/  /'; fail=1; fi

meta=$(git log --all --format='%an <%ae>%n%cn <%ce>' | sort -u)
bad=$(echo "$meta" | grep -v -E "$ALLOWED_EMAIL" || true)
if [ -n "$bad" ]; then echo "FOUND commit author/committer emails that are not noreply:"; echo "$bad" | sed 's/^/  /'; fail=1; fi
msgs=$(git log --all --format='%an%n%cn%n%B')
for pat in "${PATTERNS[@]}"; do
  if echo "$msgs" | grep -q -E -e "$pat"; then echo "FOUND /$pat/ in commit messages or names"; fail=1; fi
done
if echo "$msgs" | grep -o -E "$EMAIL" | grep -q -v -E "$ALLOWED_EMAIL"; then echo "FOUND a non-noreply email in commit messages"; fail=1; fi

if [ $fail = 0 ]; then echo "private-info check: clean ($(echo "$revs" | wc -l) commits, ${#PATTERNS[@]} patterns)"; fi
exit $fail
