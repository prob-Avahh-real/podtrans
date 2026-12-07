#!/usr/bin/env bash
# Sign a podtrans release: tag (SSH-signed via git) + dist artifacts.
#
# Prereqs (one-time):
#   git config gpg.format ssh
#   git config user.signingkey ~/.ssh/id_ed25519_github_sign.pub
#   git config gpg.ssh.allowedSignersFile "$PWD/docs/allowed_signers"
#
# Usage: tools/sign-release.sh v0.1.0
set -euo pipefail

VERSION="${1:?usage: tools/sign-release.sh <tag>, e.g. v0.1.0}"
KEY_PRIV="${SIGNING_KEY_PRIV:-$HOME/.ssh/id_ed25519_github_sign}"
PRINCIPAL="272769682+prob-Avahh-real@users.noreply.github.com"
NS="file"  # OpenSSH-conventional namespace for signed files

cd "$(dirname "$0")/.."
[ -f docs/allowed_signers ] || { echo "docs/allowed_signers missing" >&2; exit 1; }
[ -f "$KEY_PRIV" ] || { echo "signing key not found: $KEY_PRIV (set SIGNING_KEY_PRIV)" >&2; exit 1; }
git diff --quiet || { echo "working tree is dirty; commit or stash first" >&2; exit 1; }

# 1. Build distributables
PYTHON_BIN="${PYTHON:-python3}"
"$PYTHON_BIN" -m build --outdir dist/ 2>/dev/null \
  || { echo "python -m build failed (pip install build)"; exit 1; }

# 2. Checksum manifest + SSH signatures over every artifact
rm -f dist/*.sig dist/SHA256SUMS
(cd dist && find . -maxdepth 1 -type f ! -name SHA256SUMS ! -name '*.sig' \
   | cut -c3- | sort | xargs sha256sum > SHA256SUMS)
while IFS= read -r f; do
  ssh-keygen -Y sign -f "$KEY_PRIV" -n "$NS" "$f"
done < <(find dist -type f ! -name "*.sig" ! -name "SHA256SUMS" | sort)
ssh-keygen -Y sign -f "$KEY_PRIV" -n "$NS" dist/SHA256SUMS
echo "== signed dist/ =="
ls -1 dist/

# 3. SSH-signed git tag
if git rev-parse -q --verify "refs/tags/$VERSION" >/dev/null; then
  echo "tag $VERSION already exists; skipping tag creation"
else
  git tag -s -m "podtrans $VERSION" "$VERSION"
  echo "== tag $VERSION signed =="
fi
echo "publish: git push origin $VERSION   (artifacts: upload dist/* + *.sig)"
