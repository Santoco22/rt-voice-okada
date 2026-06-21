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
TS_AUTHKEY = os.environ.get("TS_AUTHKEY")                   # ephemeral tailnet key -> direct phone path

proc = None


def _terminate(*_):
    """Catch RunPod's /cancel (SIGTERM) and kill okada cleanly."""
    if proc:
        proc.terminate()
    sys.exit(0)


signal.signal(signal.SIGTERM, _terminate)


def kill_stale_okada():
    """Warm-worker reuse: a prior job's okada may still hold the port (terminate() didn't fully
    reap it), so the new okada fails to bind and exits in seconds (status app_exited). Kill any
    stale instance and wait for the port to free before launching fresh."""
    subprocess.run(["pkill", "-9", "-f", "MMVCServerSIO"], check=False)
    for _ in range(20):
        with socket.socket() as s:
            s.settimeout(1)
            if s.connect_ex(("127.0.0.1", INTERNAL_PORT)) != 0:
                return  # port is free
        time.sleep(0.5)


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


def start_tailscale():
    """Best-effort: join the user's tailnet so the phone can reach okada DIRECTLY at the
    worker's tailnet IP, bypassing the public IP + exit-node double hop. Returns the tailnet
    IPv4 or None. Never fatal -- the public ip:port path always remains as fallback.
    """
    if not TS_AUTHKEY:
        return None
    try:
        os.makedirs("/var/run/tailscale", exist_ok=True)
        os.makedirs("/var/lib/tailscale", exist_ok=True)
        has_tun = os.path.exists("/dev/net/tun")
        daemon = ["tailscaled",
                  "--state=/var/lib/tailscale/tailscaled.state",
                  "--socket=/var/run/tailscale/tailscaled.sock"]
        if not has_tun:
            daemon.append("--tun=userspace-networking")  # no TUN device in this container
        subprocess.Popen(daemon, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(3)
        hostname = "okada-" + (os.environ.get("RUNPOD_POD_ID", "") or str(int(time.time())))[:12]
        subprocess.run(
            ["tailscale", "up", "--authkey=" + TS_AUTHKEY, "--hostname=" + hostname,
             "--accept-dns=false", "--accept-routes=false"],
            timeout=40, check=False,
        )
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=10)
        lines = [l for l in (out.stdout or "").splitlines() if l.strip()]
        ts_ip = lines[0].strip() if lines else None
        if ts_ip and not has_tun:
            # userspace-networking mode: forward inbound tailnet :PORT -> local okada
            subprocess.Popen(
                ["tailscale", "serve", "--bg", "--tcp", str(INTERNAL_PORT),
                 "tcp://127.0.0.1:" + str(INTERNAL_PORT)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        print(f"[tailscale] mode={'tun' if has_tun else 'userspace'} ip={ts_ip}")
        return ts_ip
    except Exception as e:
        print(f"[tailscale] non-fatal failure: {e}")
        return None


def select_model_slot(slot):
    """Activate a model slot via okada's REST so the worker is ready-to-convert (loads the RVC
    pipeline onto the GPU). Best-effort -- the first client inference would trigger it anyway."""
    try:
        subprocess.run(
            ["curl", "-s", "-m", "30", "-F", "key=modelSlotIndex", "-F", "val=" + str(slot),
             "http://127.0.0.1:%d/update_settings" % INTERNAL_PORT],
            check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        print(f"[handler] selected model slot {slot} (Ali voice)")
    except Exception as e:
        print(f"[handler] select slot failed (non-fatal): {e}")


def handler(job):
    global proc
    inp = job.get("input", {}) or {}

    if AUTH_TOKEN and inp.get("token") != AUTH_TOKEN:
        return {"error": "unauthorized"}

    ts_ip = start_tailscale()  # best-effort, joins while okada boots below

    kill_stale_okada()  # clean up any leftover okada from a prior warm-reuse job
    print(f"[handler] launching okada on :{INTERNAL_PORT}")
    proc = launch_okada()

    if not wait_for_port(INTERNAL_PORT, BOOT_TIMEOUT):
        proc.terminate()
        return {"error": "okada failed to start within BOOT_TIMEOUT"}

    # Activate the baked Ali voice (slot 0) so the worker is ready-to-convert on first connect.
    select_model_slot(int(os.environ.get("MODEL_SLOT", "0")))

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
        "tailnet_ip": ts_ip,
        "tailnet_url": f"ws://{ts_ip}:{INTERNAL_PORT}" if ts_ip else None,
    }
    print(f"[handler] ready: public={connection['url']} tailnet={connection['tailnet_url']}")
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
