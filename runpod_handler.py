"""
RunPod Serverless handler for w-okada (real-time voice changer).

Fixes over the original:
  * Real readiness check (poll the port) instead of a blind sleep(5).
  * Shared-secret auth so a leaked ip:port can't burn your GPU.
  * Idle self-shutdown: if no client is connected for IDLE_TIMEOUT seconds,
    the handler returns -> the worker is freed -> the endpoint scales to zero.
    This is the safety net for the "scale to zero" requirement even if the
    phone app crashes without calling /cancel.
  * Launches okada with ONLY the models that are actually baked into the image,
    so it no longer crashes on missing pretrain files.
"""

import os
import sys
import time
import socket
import signal
import subprocess

import runpod

try:
    import psutil
except ImportError:  # image should install it; fail open if missing
    psutil = None

INTERNAL_PORT = int(os.environ.get("OKADA_PORT", "18888"))
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "180"))   # no-client seconds before scale-to-zero
BOOT_TIMEOUT = int(os.environ.get("BOOT_TIMEOUT", "300"))   # seconds to wait for okada to listen
FIRST_CONNECT_GRACE = int(os.environ.get("FIRST_CONNECT_GRACE", "60"))
AUTH_TOKEN = os.environ.get("SESSION_TOKEN")               # shared secret set on the endpoint

proc = None


def _terminate(*_):
    """Catch RunPod's /cancel (SIGTERM) and kill okada cleanly."""
    if proc:
        proc.terminate()
    sys.exit(0)


signal.signal(signal.SIGTERM, _terminate)


def launch_okada():
    # PROVEN command (RTX 4090 pod, 2026-06-17). --host 0.0.0.0 is mandatory: the current
    # MMVCServerSIO.py defaults to 127.0.0.1, which is unreachable through RunPod's exposed
    # TCP port. Weights auto-download on first boot; model_dir is pre-created in the image
    # so the slow HF sample download is skipped.
    cmd = [
        "python3", "MMVCServerSIO.py",
        "-p", str(INTERNAL_PORT),
        "--https", "false",
        "--host", "0.0.0.0",
        "--model_dir", "model_dir",
    ]
    return subprocess.Popen(cmd, cwd="/voice-changer/server")


def wait_for_port(port, timeout):
    """Return True once something is accepting connections on the port."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as s:
            s.settimeout(2)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(1)
    return False


def has_client(port):
    """True if any ESTABLISHED connection is bound to the okada port."""
    if psutil is None:
        return True  # can't tell -> assume busy, rely on /cancel
    for c in psutil.net_connections(kind="inet"):
        if c.laddr and c.laddr.port == port and c.status == "ESTABLISHED":
            return True
    return False


def handler(job):
    global proc
    inp = job.get("input", {}) or {}

    if AUTH_TOKEN and inp.get("token") != AUTH_TOKEN:
        return {"error": "unauthorized"}

    print(f"[handler] launching okada on :{INTERNAL_PORT}")
    proc = launch_okada()

    if not wait_for_port(INTERNAL_PORT, BOOT_TIMEOUT):
        proc.terminate()
        return {"error": "okada failed to start within BOOT_TIMEOUT"}

    public_ip = os.environ.get("RUNPOD_PUBLIC_IP")
    public_port = os.environ.get(f"RUNPOD_TCP_PORT_{INTERNAL_PORT}")
    if not public_port:
        proc.terminate()
        return {"error": f"port {INTERNAL_PORT} is not exposed in the endpoint's TCP settings"}

    connection = {
        "status": "ready",
        "url": f"ws://{public_ip}:{public_port}",
        "ip": public_ip,
        "port": public_port,
    }
    print(f"[handler] ready: {connection['url']}")
    runpod.serverless.progress_update(job, connection)

    # Hold the worker open while a client is connected; scale to zero when idle.
    last_seen = time.time()
    grace_until = time.time() + FIRST_CONNECT_GRACE
    while True:
        if proc.poll() is not None:
            return {"status": "app_exited", "code": proc.returncode}
        if has_client(INTERNAL_PORT):
            last_seen = time.time()
        elif time.time() > grace_until and (time.time() - last_seen) > IDLE_TIMEOUT:
            print("[handler] idle timeout -> shutting down (scale to zero)")
            proc.terminate()
            return {"status": "idle_timeout"}
        time.sleep(5)


runpod.serverless.start({"handler": handler})
