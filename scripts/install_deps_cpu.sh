#!/usr/bin/env bash
# Install the locked dependencies into the current Python, with CPU-only PyTorch.
# Used by CI (the Dockerfile does the same). The default Linux PyTorch build pulls ~3 GB of NVIDIA
# GPU libraries that CI machines can't use; the CPU build is ~200 MB.
set -euo pipefail
uv export --frozen --no-hashes --no-emit-project -o /tmp/requirements.txt   # includes dev tools (pytest)
grep -v -E '^(nvidia-|triton)' /tmp/requirements.txt > /tmp/requirements-cpu.txt
TORCH_VERSION=$(grep -E '^torch==' /tmp/requirements.txt | sed -E 's/^torch==([^ ;]+).*/\1/')
uv pip install --system "torch==${TORCH_VERSION}" --index-url https://download.pytorch.org/whl/cpu
uv pip install --system -r /tmp/requirements-cpu.txt
