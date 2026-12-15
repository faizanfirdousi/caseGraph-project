#!/usr/bin/env bash
# Download MultiHop-RAG (Tang & Yang, COLM 2024) from Hugging Face and verify it is
# byte-identical to the files every reported number was computed on.
set -euo pipefail
cd "$(dirname "$0")/../.."
DEST=data/raw/multihop
mkdir -p "$DEST"
BASE=https://huggingface.co/datasets/yixuantt/MultiHopRAG/resolve/main
declare -A SHA=(
  [MultiHopRAG.json]=03cfb4926461f868684903aadc8024447bdda5bb3f6804741424cce338515bff
  [corpus.json]=20b61b5ab84de84a927420c5d265b7ec8d859ae49980699958a787ade9e4d28f
)
for f in MultiHopRAG.json corpus.json; do
  [ -f "$DEST/$f" ] || curl -fsSL -o "$DEST/$f" "$BASE/$f"
  got=$(sha256sum "$DEST/$f" | cut -d' ' -f1)
  [ "$got" = "${SHA[$f]}" ] || { echo "SHA-256 mismatch for $f: $got" >&2; exit 1; }
  echo "ok  $f"
done
