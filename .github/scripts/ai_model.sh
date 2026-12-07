#!/usr/bin/env bash
# notam-ai-fix.yml の共通手順: AI モデル(GGUF)を用意し、llama-cpp-python(CPU)を入れる。IN_MODEL = 7b | 3b
set -euo pipefail
mkdir -p "$RUNNER_TEMP/models"
if [ "${IN_MODEL:-7b}" = "3b" ]; then
  M="$RUNNER_TEMP/models/qwen2.5-3b-instruct-q4_k_m.gguf"
  URL=https://huggingface.co/Qwen/Qwen2.5-3B-Instruct-GGUF/resolve/main/qwen2.5-3b-instruct-q4_k_m.gguf
else
  M="$RUNNER_TEMP/models/Qwen2.5-7B-Instruct-Q4_K_M.gguf"
  URL=https://huggingface.co/bartowski/Qwen2.5-7B-Instruct-GGUF/resolve/main/Qwen2.5-7B-Instruct-Q4_K_M.gguf
fi
if [ ! -s "$M" ]; then
  curl -fL --retry 4 -o "$M" "$URL"
fi
ls -la "$RUNNER_TEMP/models"
echo "AI_MODEL=$M" >> "$GITHUB_ENV"
pip install -q --prefer-binary "llama-cpp-python>=0.3,<0.4" \
  --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu
