# Phase 1 — Deploy the voice (okada) serverless endpoint

This folder (`backend/`) is the deployable unit. RunPod builds the image from the `Dockerfile` and runs
`runpod_handler.py`. Recipe is the one proven on the RTX 4090 (see ../REPORT.md). No local Docker needed —
RunPod builds it for you from GitHub.

Files RunPod needs (already here): `Dockerfile`, `runpod_handler.py`.

---

## Step 1 — Generate a session token (keep it secret)
Pick a long random string; you'll set it on the endpoint AND in the control-plane Worker.

PowerShell:
```powershell
-join ((48..57)+(65..90)+(97..122) | Get-Random -Count 40 | % {[char]$_})
```
Save the output — that's your `SESSION_TOKEN`.

## Step 2 — Push backend/ to a GitHub repo
From `C:\rt-voice-morph\backend`:
```bash
git init
git add Dockerfile runpod_handler.py
git commit -m "okada voice-changer serverless worker"
git branch -M main
# create an EMPTY repo on github.com first (e.g. rt-voice-okada), then:
git remote add origin https://github.com/<you>/rt-voice-okada.git
git push -u origin main
```

## Step 3 — Deploy on RunPod
1. Console → **Serverless** → **Deploy a new endpoint** → **Deploy from a GitHub repository**.
2. Authorize GitHub, pick `rt-voice-okada` / branch `main`. RunPod auto-detects the `Dockerfile`.
3. **GPU:** any 16–24 GB card (RTX 4090 / A5000 / A4000). okada is light.
4. **Configure and deploy** with these settings (this is where scale-to-zero + reachability live):

| Setting | Value | Why |
|---|---|---|
| **Expose TCP Ports** | `18888` | Surfaces `RUNPOD_PUBLIC_IP` + `RUNPOD_TCP_PORT_18888` so the phone can connect to okada. |
| **Active (min) workers** | `0` | True scale-to-zero ($0 idle). Set `1` only to kill cold starts (costs $). |
| **Max workers** | `1` | One live session at a time. |
| **FlashBoot** | **On** | Fastest warm restarts. |
| **Idle timeout** | `5 s` | Frees the worker quickly after a session ends. |
| **Execution timeout** | high / max | The handler holds the job open during a call; it enforces its own idle shutdown. |
| **Env var** | `SESSION_TOKEN` = (Step 1) | Rejects jobs without the token. |

Note the **Endpoint ID** after deploy — the control-plane Worker needs it.

## Step 4 — Verify (laptop, before the phone)
Replace `<EP>`, `<KEY>` (RunPod API key), `<TOKEN>`:
```bash
# start a session
curl -s -X POST https://api.runpod.ai/v2/<EP>/run \
  -H "Authorization: Bearer <KEY>" -H "Content-Type: application/json" \
  -d '{"input":{"token":"<TOKEN>"}}'
# -> returns {"id":"...","status":"IN_QUEUE"}

# poll until status output has ip/port (first call cold-starts + downloads weights, can take a minute)
curl -s https://api.runpod.ai/v2/<EP>/status/<JOB_ID> -H "Authorization: Bearer <KEY>"
# -> look for {"status":"ready","ip":"<IP>","port":"<PORT>", ...} in the stream output

# confirm okada is reachable on the public port
curl http://<IP>:<PORT>/api/hello        # expect HTTP 200

# stop -> scales to zero
curl -s -X POST https://api.runpod.ai/v2/<EP>/cancel/<JOB_ID> -H "Authorization: Bearer <KEY>"
```
If `/api/hello` returns 200 over the public IP:port, the voice backend is live and scale-to-zero works.

## Step 5 — Control plane
Deploy `../control-plane/worker.js` with secrets `RUNPOD_API_KEY`, `SESSION_TOKEN` (same as Step 1),
`APP_TOKEN` (what the phone sends), and `ENDPOINT_ID` from Step 3. See that folder's comments.

---
Done = a scale-to-zero voice endpoint reachable from anywhere. Next: Phase 2 (phone mic hook).
