#!/usr/bin/env bash
# Build a clean tmp checkout with the HF Dockerfile/README at root and push
# to https://huggingface.co/spaces/$HF_USER/$HF_SPACE.
#
# Prereqs (one-time):
#   1. Create a free account at https://huggingface.co
#   2. Create an access token (write scope) at https://huggingface.co/settings/tokens
#   3. Create the Space (SDK = Docker) at https://huggingface.co/new-space
#   4. export HF_USER=your-username
#      export HF_SPACE=greenshift            # whatever you named the Space
#      export HF_TOKEN=hf_xxx                # the write token from step 2
#
# Then from the repo root:
#   bash deploy/huggingface/deploy.sh
set -euo pipefail

: "${HF_USER:?set HF_USER (your Hugging Face username)}"
: "${HF_SPACE:=greenshift}"
: "${HF_TOKEN:?set HF_TOKEN (write-scoped token from huggingface.co/settings/tokens)}"

repo_root="$(git rev-parse --show-toplevel)"
work="$(mktemp -d -t greenshift-hf-XXXXXX)"
trap 'rm -rf "$work"' EXIT

echo "[deploy] staging repo into $work"
# rsync everything tracked by git plus untracked-but-not-ignored, minus the .git dir
rsync -a \
  --exclude='.git' \
  --exclude='.venv' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='.env' \
  --exclude='greenshift.db' \
  --exclude='node_modules' \
  "$repo_root/" "$work/"

echo "[deploy] overlaying HF Dockerfile + README at root"
cp "$repo_root/deploy/huggingface/Dockerfile" "$work/Dockerfile"
cp "$repo_root/deploy/huggingface/README.md"  "$work/README.md"
cp "$repo_root/deploy/huggingface/start.sh"   "$work/start.sh"
chmod +x "$work/start.sh"
# the Dockerfile references deploy/huggingface/start.sh — keep it there too
mkdir -p "$work/deploy/huggingface"
cp "$repo_root/deploy/huggingface/start.sh" "$work/deploy/huggingface/start.sh"
chmod +x "$work/deploy/huggingface/start.sh"

cd "$work"
git init -q -b main
git config user.email "deploy@greenshift.local"
git config user.name  "greenshift-deploy"

# Drop a .gitattributes so HF doesn't try to LFS-ify the SQLite file etc.
cat > .gitattributes <<'EOF'
*.db filter=lfs diff=lfs merge=lfs -text
*.parquet filter=lfs diff=lfs merge=lfs -text
EOF

git add -A
git commit -q -m "Deploy GreenShift to HF Spaces"

remote="https://${HF_USER}:${HF_TOKEN}@huggingface.co/spaces/${HF_USER}/${HF_SPACE}"
echo "[deploy] pushing to spaces/${HF_USER}/${HF_SPACE}"
git push -f "$remote" main

echo "[deploy] done → https://huggingface.co/spaces/${HF_USER}/${HF_SPACE}"
