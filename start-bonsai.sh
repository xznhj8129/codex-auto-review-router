#!/usr/bin/env bash
# Ternary-Bonsai-27B (Q2_0) — fast reasoning/chat model, THINKING ON.
# Reasoning is ON so the model has a scratchpad to track literal state (exact
# paths/filenames) across agentic tool turns instead of one-shotting each command
# from fuzzy recall. Flip to 'off' for faster non-agentic chat.
#
# Requires the PrismML fork build (custom Q2_0 kernels at llama.cpp-prism/).
# Mainline llama.cpp and Ollama CANNOT load this quant — fork binary only.
#
# Runs fully on the GPU (-ngl 99, no CPU offload). With 4-bit KV cache, 64K
# context fits at ~10.65GB VRAM (~1.6GB headroom), ~26 tok/s. Hybrid attention
# keeps KV cheap: 96K still fits (~11.45GB) if you want to push it — raise -c.
# Sampling values are PrismML's recommended defaults (match them in API calls too).
# PrismML doesn't ship a repetition penalty; without one this quant loops hard on
# repetitive agentic output (e.g. thousands of #define lines, or a plan repeated
# verbatim). DRY + a light repeat-penalty below are server defaults the client
# won't override, so they apply even when opencode sets its own temp/top_p.
#
# NOTE: a 12GB GPU can't hold Bonsai and Igor at once, so this STOPS any running
# llama-server first. Switch back to Igor (opencode workhorse) with:
#     nohup ~/AI/start-qwen.sh > ~/AI/llama-server.log 2>&1 &
#
# Vision is available but off by default; append these to turn it on for ~0 VRAM:
#     --mmproj ~/AI/models/Ternary-Bonsai-27B-mmproj-Q8_0.gguf --no-mmproj-offload
pkill -f llama-server 2>/dev/null; sleep 3
exec /home/anon/AI/llama.cpp-prism/build/bin/llama-server \
  -m /home/anon/AI/models/Ternary-Bonsai-27B-Q2_0.gguf \
  --alias ternary-bonsai-27b \
  -ngl 99 \
  -c 64000 -fa on --cache-type-k q4_0 --cache-type-v q4_0 \
  --jinja --reasoning on \
  --temp 0.5 --top-p 0.85 --top-k 20 --min-p 0.0 \
  --repeat-penalty 1.05 --repeat-last-n 256 \
  --dry-multiplier 0.8 --dry-base 1.75 --dry-allowed-length 2 \
  --host 127.0.0.1 --port 8080 "$@"
