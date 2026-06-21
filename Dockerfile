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

# --- w-okada ---
RUN git clone --depth 1 https://github.com/w-okada/voice-changer.git /voice-changer
WORKDIR /voice-changer/server

RUN pip3 install --no-cache-dir -r requirements.txt
RUN pip3 install --no-cache-dir runpod psutil
# CRITICAL, install LAST so it wins: okada's old librosa 0.9.1 imports `pkg_resources`,
# which setuptools removed in v81+. Without this the server crashes on boot with
# "ModuleNotFoundError: No module named 'pkg_resources'".
RUN pip3 install --no-cache-dir "setuptools<81"

# Bake okada's sample voices into model_dir AT BUILD TIME using okada's own downloader.
# This registers usable RVC slots (slot 0 = a generic voice) so the worker boots ready to
# convert -- needed for latency testing. Because model_dir then exists in the image, the
# runtime boot SKIPS the slow/flaky HF sample download (fast cold start). Replace slot 0 with
# the user's trained voice later (drop it in model_dir or mount a network volume).
RUN python3 -c "from downloader.SampleDownloader import downloadInitialSamples; downloadInitialSamples('production', 'model_dir')" \
    && echo "=== baked model_dir ===" && ls -la model_dir && ls -la model_dir/0 2>/dev/null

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
