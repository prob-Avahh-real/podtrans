#!/usr/bin/env bash
# Verify a podtrans release: SSH signatures over dist artifacts + the git tag.
#
# Usage: tools/verify-release.sh <tag>
set -euo pipefail

VERSION="${1:?usage: tools/verify-release.sh <tag>, e.g. v0.1.0}"
ALLOWED="docs/allowed_signers"
PRINCIPAL="272769682+prob-Avahh-real@users.noreply.github.com"
NS="file"

cd "$(dirname "$0")/.."
[ -f "$ALLOWED" ] || { echo "$ALLOWED missing" >&2; exit 1; }

fail=0

# 1. Every artifact's detached SSH signature (namespace "file")
echo "== verifying artifact signatures =="
while IFS= read -r f; do
  sig="${f}.sig"
  [ -f "$sig" ] || { echo "MISSING SIGNATURE: $f" >&2; fail=1; continue; }
  if ssh-keygen -Y verify -f "$ALLOWED" -I "$PRINCIPAL" -n "$NS" \
       -s "$sig" < "$f" 2>/dev/null | grep -q "Good"; then
    echo "ok   $f"
  else
    echo "BAD  $f" >&2; fail=1
  fi
done < <(find dist -type f ! -name "*.sig" ! -name "SHA256SUMS" | sort)

# 2. Checksum manifest (itself signed, then checked)
if ssh-keygen -Y verify -f "$ALLOWED" -I "$PRINCIPAL" -n "$NS" \
     -s dist/SHA256SUMS.sig < dist/SHA256SUMS 2>/dev/null | grep -q "Good"; then
  (cd dist && sha256sum -c SHA256SUMS) || fail=1
else
  echo "BAD  dist/SHA256SUMS signature" >&2; fail=1
fi

# 3. Git tag signature
echo "== verifying tag signature =="
if git config --get gpg.ssh.allowedSignersFile >/dev/null 2>&1; then
  git tag -v "$VERSION" || fail=1
else
  echo "SKIP: gpg.ssh.allowedSignersFile not configured; run:"
  echo "  git config gpg.ssh.allowedSignersFile \"\$PWD/docs/allowed_signers\""
  fail=1
fi

[ "$fail" -eq 0 ] && echo "ALL SIGNATURES VALID" || { echo "VERIFICATION FAILED" >&2; exit 1; }
