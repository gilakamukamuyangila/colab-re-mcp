"""One-command bootstrap for Google Colab (CPU runtime).

Paste this single line into a Colab cell:

    !curl -fsSL https://raw.githubusercontent.com/<you>/colab-re-mcp/main/colab/bootstrap_colab.py -o b.py && python b.py

Or, if you prefer to run from an uploaded copy:
    !python colab/bootstrap_colab.py

What it does (all idempotent, pre-warmed, cache-first):
  1. Creates an isolated venv at /content/colab_re_mcp/venv (reuses if warm).
  2. Installs fastapi+uvicorn only if not importable (uses pip cache).
  3. Generates a fresh Bearer token for this session (never committed).
  4. Starts the FastAPI worker on 127.0.0.1:8765.
  5. Downloads cloudflared (cached) and starts a quick tunnel.
  6. Prints the TUNNEL URL and TOKEN in copy-paste friendly lines.

RE-friendly apt tools (binutils/ghidra deps) are optional and off by
default to keep the bootstrap fast; run `python b.py --with-re-tools` to
add apt-cached binutils, radare2 install is left to jobs.
"""
from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

BASE = Path("/content/colab_re_mcp")
WORKSPACE = BASE / "workspace"
VENV = BASE / "venv"
WORKER = BASE / "colab" / "worker.py"
CLOUDFLARED = BASE / "bin" / "cloudflared"
PORT = 8765
REPO_RAW = os.environ.get(
    "COLAB_RE_RAW", "https://raw.githubusercontent.com/gilakamukamuyangila/colab-re-mcp/main"
)


def sh(cmd: list[str] | str, **kw) -> subprocess.CompletedProcess:
    print("+", cmd if isinstance(cmd, str) else " ".join(cmd), flush=True)
    return subprocess.run(cmd, shell=isinstance(cmd, str), check=False, **kw)


def log(msg: str) -> None:
    print(f"[bootstrap] {msg}", flush=True)


def ensure_dirs() -> None:
    for p in (WORKSPACE, WORKSPACE / "out", WORKSPACE / "logs", BASE / "bin"):
        p.mkdir(parents=True, exist_ok=True)


def fetch_worker() -> None:
    """Get worker.py next to the bootstrap (repo copy preferred, curl fallback)."""
    if WORKER.exists():
        return
    WORKER.parent.mkdir(parents=True, exist_ok=True)  # curl needs the dir to exist first
    local = Path("colab/worker.py")
    if local.exists():
        shutil.copy(local, WORKER)
        return
    r = sh(["curl", "-fsSL", f"{REPO_RAW}/colab/worker.py", "-o", str(WORKER)])
    if r.returncode != 0 or not WORKER.exists():
        sys.exit("FATAL: could not fetch worker.py (check repo URL)")


def ensure_venv() -> None:
    if not (VENV / "bin" / "python").exists():
        log("creating venv (first run only)...")
        sh([sys.executable, "-m", "venv", str(VENV)])
    py = str(VENV / "bin" / "python")
    r = subprocess.run(
        [py, "-c", "import fastapi, uvicorn"], capture_output=True
    )
    if r.returncode != 0:
        log("installing fastapi+uvicorn into venv (pip cache)...")
        sh([py, "-m", "pip", "install", "--prefer-binary", "fastapi", "uvicorn"])
    else:
        log("venv warm: fastapi+uvicorn already importable.")


def optional_re_tools() -> None:
    if "--with-re-tools" not in sys.argv:
        return
    log("installing RE tools (apt, cached where possible)...")
    sh("apt-get update -qq")
    sh("apt-get install -y -qq binutils file zstd ltrace strace")


def start_worker(token: str) -> subprocess.Popen:
    env = dict(os.environ, COLAB_RE_TOKEN=token, COLAB_RE_BASE=str(BASE))
    proc = subprocess.Popen(
        [str(VENV / "bin" / "python"), str(WORKER)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    # give it a moment and fail fast on import errors
    time.sleep(2.5)
    if proc.poll() is not None:
        print(proc.stdout.read() if proc.stdout else "", flush=True)
        sys.exit("FATAL: worker died at startup")
    return proc


def wait_http(port: int, timeout: float = 20.0) -> bool:
    import urllib.request
    import urllib.error

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2)
            return True
        except urllib.error.HTTPError:
            return True  # auth-protected: alive is all we need
        except Exception:
            time.sleep(0.4)
    return False


def ensure_cloudflared() -> bool:
    if CLOUDFLARED.exists() and shutil.which(str(CLOUDFLARED)):
        return True
    CLOUDFLARED.parent.mkdir(parents=True, exist_ok=True)
    arch = "linux-amd64" if os.uname().machine == "x86_64" else "linux-386"
    url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-{arch}.tgz"
    r = sh(["curl", "-fsSL", url, "-o", str(CLOUDFLARED) + ".tgz"])
    if r.returncode != 0:
        log("cloudflared download failed; will run without tunnel")
        return False
    sh(["tar", "-xzf", str(CLOUDFLARED) + ".tgz", "-C", str(CLOUDFLARED.parent)])
    os.chmod(CLOUDFLARED, 0o755)
    (CLOUDFLARED.with_suffix(".tgz")).unlink(missing_ok=True)
    return True


def start_tunnel() -> subprocess.Popen:
    proc = subprocess.Popen(
        [str(CLOUDFLARED), "tunnel", "--url", f"http://127.0.0.1:{PORT}", "--no-autoupdate"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    return proc


def read_tunnel_url(proc: subprocess.Popen, timeout: float = 25.0) -> str:
    import re

    out_lines: list[str] = []
    deadline = time.time() + timeout

    def _pump() -> None:
        assert proc.stdout
        for line in proc.stdout:
            out_lines.append(line.rstrip())

    threading.Thread(target=_pump, daemon=True).start()
    pat = re.compile(r"https://[A-Za-z0-9-]+\.trycloudflare\.com")
    while time.time() < deadline:
        for line in out_lines:
            m = pat.search(line)
            if m:
                return m.group(0)
        time.sleep(0.3)
    return ""


def main() -> None:
    ensure_dirs()
    fetch_worker()
    ensure_venv()
    optional_re_tools()

    token = secrets.token_urlsafe(32)
    log(f"session bearer token generated: {token[:6]}...")

    worker_proc = start_worker(token)
    if not wait_http(PORT):
        worker_proc.kill()
        sys.exit("FATAL: worker did not come up")
    log(f"worker up on 127.0.0.1:{PORT}")

    url = ""
    if ensure_cloudflared():
        tunnel_proc = start_tunnel()
        url = read_tunnel_url(tunnel_proc)
        if not url:
            log("tunnel URL parse failed; printing cloudflared log tail below")
            time.sleep(3)

    print("\n" + "=" * 62)
    print("COLAB-RE-MCP SESSION READY")
    print("=" * 62)
    print(f"PAIR_URL   : {url or '(no tunnel -- check cloudflared log above)'}")
    print(f"PAIR_TOKEN: {token}")
    print(f"WORKSPACE : {WORKSPACE}")
    print("=" * 62)
    print("On your PC, in Hermes/DeepSeek, call the MCP tool:")
    print(f'  pair_session(url="{url}", token="{token}")')
    print("=" * 62 + "\n")
    # keep this cell's process alive so the worker/tunnel children persist
    try:
        while True:
            time.sleep(60)
            if worker_proc.poll() is not None:
                log("worker exited; stopping keeper")
                break
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
