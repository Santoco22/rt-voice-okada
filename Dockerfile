# okada (real-time voice changer) image for RunPod Serverless.
# This recipe was PROVEN interactively on an RTX 4090 pod (2026-06-17).
# Base: CUDA 11.8 + cuDNN8 on Ubuntu 22.04 -> system python3 is 3.10 (okada needs 3.10;
# its pins torch==2.0.1 / numpy==1.23.5 have no wheels for 3.12). This base also gives
# onnxruntime-gpu 1.13.1 the CUDA 11.x / cuDNN8 it expects.
FROM nvidia/cuda:11.8.0-cudnn8-runtime-ubuntu22.04

ARG DEBIAN_FRONTEND=noninteractive

# System deps. libportaudio2 + portaudio19-dev are REQUIRED: okada imports `sounddevice`
# at startup and crashes with "PortAudio library not found" without them.
RUN apt-get update && apt-get install -y \
    python3 python3-pip python3-dev \
    git wget curl ca-certificates ffmpeg build-essential \
    libportaudio2 portaudio19-dev iptables \
    && rm -rf /var/lib/apt/lists/*

# Tailscale: lets the worker join the user's tailnet so the phone can reach okada at the
# worker's tailnet IP directly (bypassing the public IP + exit-node hop). Started best-effort
# in the handler when TS_AUTHKEY is set; falls back to userspace-networking if no TUN device.
RUN curl -fsSL https://tailscale.com/install.sh | sh

# --- w-okada (PINNED commit for reproducibility; master can change the wire protocol) ---
RUN git init /voice-changer \
    && cd /voice-changer \
    && git remote add origin https://github.com/w-okada/voice-changer.git \
    && git fetch --depth 1 origin f1caf8e7c39fd0d6866202be27bf142790191a51 \
    && git checkout FETCH_HEAD
WORKDIR /voice-changer/server

# Run okada as a SINGLE uvicorn process. Upstream sets reload=True when run from source, which forks
# a child worker under a file-watching parent. That breaks the handler's process supervision
# (proc.poll watches the parent; kill_stale_okada's pkill misses the child still holding :18888 =>
# the warm-reuse "app_exited") and adds instability. Force reload off so the launched process IS
# the server, pkill works, and crash detection is real.
RUN sed -i 's/reload=False if hasattr(sys, "_MEIPASS") else True/reload=False/' MMVCServerSIO.py \
    && grep -n "reload=" MMVCServerSIO.py

RUN pip3 install --no-cache-dir -r requirements.txt
RUN pip3 install --no-cache-dir runpod psutil
# CRITICAL: okada's old librosa 0.9.1 imports `pkg_resources` (removed in setuptools 81+).
RUN pip3 install --no-cache-dir "setuptools<81"

# okada's requirements.txt OMITS deps its RVC pipeline actually needs (fairseq = the hubert /
# content-vec embedder; pyworld + parselmouth = f0). Without them the model load fails SILENTLY
# (slot stays -1, output is silence -- this cost a long debug). fairseq's PyPI sdist is broken
# (missing .cpp source + version.txt), so install from git, no build isolation, older build tools.
RUN pip3 install --no-cache-dir "cython<3.0" "setuptools<60" wheel
RUN pip3 install --no-cache-dir "git+https://github.com/facebookresearch/fairseq.git@v0.12.2" --no-deps --no-build-isolation
RUN pip3 install --no-cache-dir omegaconf hydra-core bitarray sacrebleu antlr4-python3-runtime \
    pyworld praat-parselmouth ffmpeg-python av

# okada serves its real-time Socket.IO over uvicorn. uvicorn only enables the WebSocket
# protocol if `websockets` is installed; without it, clients silently fall back to HTTP
# long-polling, which DROPS real-time binary audio frames (verified 2026-06-21: only ~12/46
# PCM chunks survived a stream). Mandatory for a usable real-time morph.
RUN pip3 install --no-cache-dir websockets wsproto

# Bake the TRAINED Ali voice (RVC v2 48k) as slot 0, with okada-auto-detected params, so every
# worker boots ready to convert to Allison. (repo model_dir/ -> /voice-changer/server/model_dir/)
COPY model_dir/ model_dir/
RUN ls -la model_dir/0

# OPTIONAL: bake the core weights at build time so cold-starts don't download them.
# The first real boot auto-downloads pretrain/ (hubert_base.pt, content_vec, crepe, etc.).
# Note: the rmvpe ONNX URL was flaky (HF CDN SSL EOF) during testing; harvest/crepe f0
# still work. To bake, uncomment and let it run (network permitting):
# RUN timeout 600 python3 -c "import const; from downloader.WeightDownloader import downloadWeight; \
#     from voice_changer.VoiceChangerParamsManager import VoiceChangerParamsManager" || true

COPY runpod_handler.py /runpod_handler.py
WORKDIR /
# -u = unbuffered stdout/stderr so handler logs (incl. the "ready: ws://ip:port" line)
# stream to the RunPod console in real time instead of buffering until exit.
CMD ["python3", "-u", "/runpod_handler.py"]
