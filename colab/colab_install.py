"""FULL-AUTOMATIC one-command installer for colab-re-mcp (Google Colab, CPU).

Paste this single line into a Colab cell:

    !curl -fsSL "https://raw.githubusercontent.com/gilakamukamuyangila/colab-re-mcp/main/colab/colab_install.py" -o c.py && python c.py

New filename (never CDN-cached) + fully self-healing:
  1. kills any leftover worker/tunnel from a previous failed run
  2. wipes a broken venv (no usable pip) and falls back to system python
     (Colab images often ship python3-venv without a working ensurepip)
  3. installs fastapi+uvicorn (plain pip, then --break-system-packages retry)
  4. fetches worker.py with a cache-busting query param
  5. starts worker + Cloudflare quick tunnel, prints PAIR_URL/PAIR_TOKEN

Env overrides for testing: COLAB_RE_BASE, CRE_INSTALL_ONCE (no keeper loop),
CRE_NO_TUNNEL (skip cloudflared). Options: --with-re-tools (apt RE tools).
"""
from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

BASE = Path(os.environ.get("COLAB_RE_BASE", "/content/colab_re_mcp"))
WORKSPACE = BASE / "workspace"
VENV = BASE / "venv"
WORKER = BASE / "colab" / "worker.py"
CLOUDFLARED = BASE / "bin" / "cloudflared"
PORT = 8765
REPO_RAW = os.environ.get(
    "COLAB_RE_RAW", "https://raw.githubusercontent.com/gilakamukamuyangila/colab-re-mcp/main"
)


def log(msg: str) -> None:
    print(f"[install] {msg}", flush=True)


def sh(cmd: list[str] | str, **kw) -> subprocess.CompletedProcess:
    print("+", cmd if isinstance(cmd, str) else " ".join(cmd), flush=True)
    return subprocess.run(cmd, shell=isinstance(cmd, str), check=False, **kw)


def run_quiet(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, check=False)


# ---------------------------------------------------------------- self-heal
def port_busy(port: int) -> bool:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def kill_stale() -> None:
    """Kill leftovers from a previous failed run so the port is free."""
    for pat in (f"colab_re_mcp/colab/worker.py", f"cloudflared.*{PORT}", "cloudflared"):
        run_quiet(["pkill", "-f", pat])  # best effort; ignore misses
    time.sleep(0.5)
    if port_busy(PORT):
        sys.exit(f"FATAL: port {PORT} still busy by an unknown process — "
                 "use Runtime > Restart session, then rerun this cell.")


# ---------------------------------------------------------------- runtime
def ensure_runtime() -> str:
    """Return an interpreter (venv if healthy, else system) with fastapi+uvicorn."""
    venv_py = VENV / "bin" / "python"
    py = ""

    if venv_py.exists():
        if run_quiet([str(venv_py), "-m", "pip", "--version"]).returncode == 0:
            py = str(venv_py)
        else:
            log("stale venv found (pip unusable) -> removing it")
            shutil.rmtree(VENV, ignore_errors=True)

    if not py:
        log("creating venv...")
        if run_quiet([sys.executable, "-m", "venv", str(VENV)]).returncode == 0:
            if run_quiet([str(venv_py), "-m", "pip", "--version"]).returncode == 0:
                py = str(venv_py)
        if not py:
            shutil.rmtree(VENV, ignore_errors=True)
            log("venv unusable (broken ensurepip) -> using SYSTEM python instead")
            py = sys.executable

    if run_quiet([py, "-c", "import fastapi, uvicorn"]).returncode == 0:
        log("runtime warm: fastapi+uvicorn already importable.")
        return py

    log(f"installing fastapi+uvicorn ({'venv' if py != sys.executable else 'system'})...")
    for extra in ([], ["--break-system-packages"]):
        sh([py, "-m", "pip", "install", "--prefer-binary", *extra, "fastapi", "uvicorn"])
        if run_quiet([py, "-c", "import fastapi, uvicorn"]).returncode == 0:
            return py
    sys.exit("FATAL: could not install fastapi+uvicorn (network?); rerun the cell.")


# ---------------------------------------------------------------- worker
def _worker_is_valid(p: Path) -> bool:
    """A usable worker must define the FastAPI app AND serve it (__main__)."""
    if not p.exists() or p.stat().st_size < 5000:
        return False
    text = p.read_text(errors="replace")
    return "from fastapi import" in text and "uvicorn.run" in text


def fetch_worker() -> None:
    WORKER.parent.mkdir(parents=True, exist_ok=True)
    # best: a valid copy already on disk (previous cell run)
    if _worker_is_valid(WORKER):
        return
    # next: repo checkout next to the installer (running from a local clone)
    local = Path("colab/worker.py")
    if _worker_is_valid(local):
        shutil.copy(local, WORKER)
        return
    # raw.githubusercontent is behind a ~5min CDN cache that ignores query
    # params; validate what we got and fall back to (1) a fresh codeload zip
    # (not CDN-cached, no auth needed) then (2) the GitHub contents API.
    repo = REPO_RAW.split("raw.githubusercontent.com/", 1)[1].rsplit("/", 1)[0]  # owner/repo
    for url in (
        f"{REPO_RAW}/colab/worker.py?nocache={int(time.time())}",
        f"https://codeload.github.com/{repo}/zip/refs/heads/main",
    ):
        if "codeload.github.com" in url:
            # download the whole repo zip (always fresh), extract worker.py
            r = run_quiet(["curl", "-fsSL", url, "-o", str(BASE / "repo.zip")])
            if r.returncode == 0 and (BASE / "repo.zip").stat().st_size > 1000:
                run_quiet(["unzip", "-oq", str(BASE / "repo.zip"),
                           "*/colab/worker.py", "-d", str(BASE)])
                cand = next(BASE.glob("*/colab/worker.py"), None)
                if cand and _worker_is_valid(cand):
                    shutil.copy(cand, WORKER)
                    (BASE / "repo.zip").unlink(missing_ok=True)
                    shutil.rmtree(next(BASE.glob("colab-re-mcp*"), BASE / "zz"), ignore_errors=True)
                    return
        else:
            sh(["curl", "-fsSL", url, "-o", str(WORKER)])
            if _worker_is_valid(WORKER):
                return
    sys.exit("FATAL: could not fetch a valid worker.py (CDN cache + codeload failed; retry in 5 min)")


def optional_re_tools() -> None:
    if "--with-re-tools" not in sys.argv:
        return
    log("installing RE tools (apt)...")
    sh("apt-get update -qq")
    sh("apt-get install -y -qq binutils file zstd ltrace strace")


# ---------------------------------------------------------------- run stack
def start_worker(py: str, token: str) -> subprocess.Popen:
    env = dict(os.environ, COLAB_RE_TOKEN=token, COLAB_RE_BASE=str(BASE))
    proc = subprocess.Popen(
        [py, str(WORKER)], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    time.sleep(2.5)
    if proc.poll() is not None:
        print(proc.stdout.read() if proc.stdout else "", flush=True)
        sys.exit("FATAL: worker died at startup (paste this output back if it repeats)")
    return proc


def wait_http(port: int, timeout: float = 20.0) -> bool:
    import urllib.error
    import urllib.request

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2)
            return True
        except urllib.error.HTTPError:
            return True  # 401 = alive (auth-protected)
        except Exception:
            time.sleep(0.4)
    return False


def ensure_cloudflared() -> bool:
    if os.environ.get("CRE_NO_TUNNEL"):
        return False
    if CLOUDFLARED.exists() and shutil.which(str(CLOUDFLARED)):
        return True
    CLOUDFLARED.parent.mkdir(parents=True, exist_ok=True)
    arch = "linux-amd64" if os.uname().machine == "x86_64" else "linux-386"
    url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-{arch}.tgz"
    if sh(["curl", "-fsSL", url, "-o", str(CLOUDFLARED) + ".tgz"]).returncode != 0:
        log("cloudflared download failed; running without tunnel")
        return False
    sh(["tar", "-xzf", str(CLOUDFLARED) + ".tgz", "-C", str(CLOUDFLARED.parent)])
    os.chmod(CLOUDFLARED, 0o755)
    (CLOUDFLARED.with_suffix(".tgz")).unlink(missing_ok=True)
    return True


def start_tunnel() -> subprocess.Popen:
    return subprocess.Popen(
        [str(CLOUDFLARED), "tunnel", "--url", f"http://127.0.0.1:{PORT}", "--no-autoupdate"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )


def read_tunnel_url(proc: subprocess.Popen, timeout: float = 25.0) -> str:
    import re

    out_lines: list[str] = []
    threading.Thread(
        target=lambda: [out_lines.append(l.rstrip()) for l in (proc.stdout or [])],
        daemon=True,
    ).start()
    pat = re.compile(r"https://[A-Za-z0-9-]+\.trycloudflare\.com")
    deadline = time.time() + timeout
    while time.time() < deadline:
        for line in out_lines:
            if m := pat.search(line):
                return m.group(0)
        time.sleep(0.3)
    return ""


def main() -> None:
    for p in (WORKSPACE, WORKSPACE / "out", WORKSPACE / "logs", BASE / "bin"):
        p.mkdir(parents=True, exist_ok=True)
    kill_stale()
    fetch_worker()
    py = ensure_runtime()
    optional_re_tools()

    token = secrets.token_urlsafe(32)
    log(f"session bearer token generated: {token[:6]}...")

    worker_proc = start_worker(py, token)
    if not wait_http(PORT):
        worker_proc.kill()
        sys.exit("FATAL: worker did not come up")
    log(f"worker up on 127.0.0.1:{PORT}")

    url = ""
    if ensure_cloudflared():
        url = read_tunnel_url(start_tunnel())
        if not url:
            log("tunnel URL parse failed; rerun cell or check network")

    print("\n" + "=" * 62)
    print("COLAB-RE-MCP SESSION READY (v2.0 installer)")
    print("=" * 62)
    print(f"PAIR_URL   : {url or '(no tunnel -- rerun this cell)'}")
    print(f"PAIR_TOKEN : {token}")
    print(f"WORKSPACE  : {WORKSPACE}")
    print("=" * 62)
    print("On your PC, in Hermes/DeepSeek, call the MCP tool:")
    print(f'  pair_session(url="{url}", token="{token}")')
    print("=" * 62 + "\n")

    if os.environ.get("CRE_INSTALL_ONCE"):
        log("CRE_INSTALL_ONCE set -> skipping keeper loop (test mode)")
        return
    try:  # keep the cell alive so worker/tunnel children persist
        while True:
            time.sleep(60)
            if worker_proc.poll() is not None:
                log("worker exited; stopping keeper")
                break
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
