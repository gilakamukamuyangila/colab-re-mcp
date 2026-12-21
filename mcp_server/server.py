"""Entry point: the FastMCP server exposing colab-re-mcp tools to Hermes / DeepSeek desktop agents.

Run with stdio (default MCP transport):
    python server.py

Tools are grouped by concern: pairing, health/sync, async jobs, and
resumable file transfer. Output fed back into the LLM context is capped
(config.output_cap) to keep token usage bounded.
"""
from __future__ import annotations

import json
import shlex
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from bridge import BridgeError, Client
from config import cap_text, load_config
from pairing import PairingError, PairingStore

cfg = load_config()
store = PairingStore(cfg.state_file)
client = Client(cfg, store.current)

mcp = FastMCP("colab-re-mcp")

_ERR = "ERROR: {}"
_OK_MAX = 200  # ms budget hint in help text, not enforced client side


def _guard(cmd: str) -> str:
    """Light guard: reject empty commands. Actual sandboxing is the Colab VM + workspace scope."""
    if not cmd or not cmd.strip():
        raise ValueError("empty command")
    return cmd


# ----------------------------- pairing ----------------------------------
@mcp.tool()
def pair_session(url: str, token: str, workspace: str = "workspace") -> str:
    """Pair MCP with the Colab worker behind a Cloudflare quick tunnel.

    Call this every time the Colab session restarts (the trycloudflare.com URL
    changes) or when you rotate the bearer token. No restart of the MCP server
    is needed; the pairing is validated with a live health check.

    Args:
        url: Base URL, e.g. https://random-words-123.trycloudflare.com (no trailing slash)
        token: Bearer token printed by the Colab bootstrap cell.
        workspace: Remote workspace dir name served by the worker (default 'workspace').
    """
    try:
        state = store.pair(url, token, workspace)
    except PairingError as e:
        return _ERR.format(e)
    # validate immediately against the live worker
    try:
        h = client.get_json("/health")
    except BridgeError as e:
        return _ERR.format(
            f"paired but health check failed: {e} (check URL/token, tunnel may be down)"
        )
    return json.dumps({
        "status": "paired",
        "session": state.public(),
        "worker": h,
    }, ensure_ascii=False, indent=1)


# ------------------------- health & sync ---------------------------------
@mcp.tool()
def health_check() -> str:
    """Ping the paired Colab worker: uptime, cpu/disk, active jobs, tunnel latency."""
    t0 = time.time()
    try:
        h = client.get_json("/health")
    except BridgeError as e:
        return _ERR.format(f"unreachable: {e}")
    h["rtt_ms"] = round((time.time() - t0) * 1000, 1)
    return json.dumps(h, ensure_ascii=False, indent=1)


@mcp.tool()
def sync_state() -> str:
    """Full state sync from the worker: jobs, checkpoints (zip/tar.zst), disk usage,
    latest tunnel info. Use after a disconnect to see what survived."""
    try:
        s = client.get_json("/state")
    except BridgeError as e:
        return _ERR.format(f"unreachable: {e}")
    return json.dumps({"pairing": store.current().public(), "worker": s},
                      ensure_ascii=False, indent=1)


# --------------------------- async jobs ----------------------------------
@mcp.tool()
def start_job(cmd: str, cwd: str = "workspace", name: str = "") -> str:
    """Start a long-running shell command inside the Colab VM (CPU) without
    blocking the tunnel. Returns a job_id immediately; poll with job_status /
    tail_log. Full stdout+stderr is tee'd into workspace/logs/job-<id>.log.

    Args:
        cmd: shell command, e.g. 'python analyze.py target.bin' (quoted via shlex rules).
        cwd: working directory relative to the workspace root (default 'workspace').
        name: optional human label for the job.
    """
    try:
        _guard(cmd)
        r = client.post_json("/job/start", {"cmd": cmd, "cwd": cwd, "name": name})
    except (BridgeError, ValueError) as e:
        return _ERR.format(e)
    return json.dumps(r, ensure_ascii=False, indent=1)


@mcp.tool()
def job_status(job_id: str) -> str:
    """Status of a job: running / done / failed / killed, exit code, runtime, log tail."""
    try:
        r = client.get_json(f"/job/status/{job_id}")
    except BridgeError as e:
        return _ERR.format(e)
    return json.dumps(r, ensure_ascii=False, indent=1)


@mcp.tool()
def tail_log(job_id: str, max_lines: int = 40) -> str:
    """Tail the full log file of a job (from Colab), newest lines last.

    Args:
        job_id: id from start_job.
        max_lines: number of trailing lines to return (default 40; capped to 500).
    """
    max_lines = max(1, min(int(max_lines), 500))
    try:
        r = client.get_json(f"/job/tail/{job_id}?max_lines={max_lines}")
    except BridgeError as e:
        return _ERR.format(e)
    text = r.get("text", "")
    return cap_text(text, cfg.output_cap, cfg.output_hard_cap)


@mcp.tool()
def cancel_job(job_id: str) -> str:
    """Terminate a running job (SIGTERM then SIGKILL after grace)."""
    try:
        r = client.post_json(f"/job/cancel/{job_id}", {})
    except BridgeError as e:
        return _ERR.format(e)
    return json.dumps(r, ensure_ascii=False, indent=1)


# ---------------------- resumable file transfer ---------------------------
@mcp.tool()
def upload_file(local_path: str, remote_path: str) -> str:
    """Upload a local binary/sample to the Colab workspace in 1MB chunks with
    sha256 verification and auto-resume from the last acked chunk.

    Args:
        local_path: absolute path on this PC.
        remote_path: destination relative to workspace/, e.g. 'samples/target.bin'.
    """
    from pathlib import Path as _P

    try:
        r = client.upload_file(_P(local_path).expanduser(), remote_path)
    except BridgeError as e:
        return _ERR.format(e)
    return json.dumps(r, ensure_ascii=False, indent=1)


@mcp.tool()
def download_file(remote_path: str, local_path: str = "") -> str:
    """Download a file from the Colab workspace (chunked, sha256-verified,
    resumable). Defaults into the configured download dir.

    Args:
        remote_path: file relative to workspace/, e.g. 'out/report.tar.zst'.
        local_path: optional local destination; default <download_dir>/<basename>.
    """
    from pathlib import Path as _P

    try:
        dest = _P(local_path).expanduser() if local_path else (
            cfg.download_dir / Path(remote_path).name
        )
        r = client.download_file(remote_path, dest)
    except BridgeError as e:
        return _ERR.format(e)
    return json.dumps(r, ensure_ascii=False, indent=1)


@mcp.tool()
def list_dir(remote_path: str = "") -> str:
    """List a directory inside the Colab workspace (name, size, mtime, is_dir).
    Path traversal outside workspace/ is rejected by the worker."""
    try:
        r = client.get_json(f"/ls?path={urllib.parse.quote(remote_path or '')}")
    except BridgeError as e:
        return _ERR.format(e)
    return json.dumps(r, ensure_ascii=False, indent=1)


@mcp.tool()
def pack_artifacts(source: str = "out", archive: str = "out/artifacts.tar.zst",
                   interval: int = 0) -> str:
    """Pack analysis artifacts on Colab now (and optionally auto-checkpoint
    periodically) into workspace/out/ so nothing is lost if the session drops.

    Args:
        source: folder under workspace/ to pack (default 'out').
        archive: output path under workspace/ ending .tar.zst or .zip.
        interval: if >0, also schedule auto-checkpoint every N seconds.
    """
    try:
        r = client.post_json("/pack", {
            "source": source, "archive": archive, "interval": int(interval),
        })
    except BridgeError as e:
        return _ERR.format(e)
    return json.dumps(r, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    mcp.run()  # stdio transport, works with Hermes/DeepSeek MCP clients
