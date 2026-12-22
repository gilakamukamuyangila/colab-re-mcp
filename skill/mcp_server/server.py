"""Entry point: the FastMCP server exposing colab-re-mcp tools to Hermes / DeepSeek desktop agents.

Run with stdio (default MCP transport):
    python server.py

Tools are grouped by concern: pairing, health/sync, async jobs, and
resumable file transfer. Output fed back into the LLM context is capped
(config.output_cap) to keep token usage bounded.
"""
from __future__ import annotations

import json
import sys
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
            "pairing saved but health check failed (state IS stored: if the "
            f"URL/token were typos, pair again with corrected values): {e}"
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


@mcp.tool()
def quick_exec(cmd: str, timeout: int = 30) -> str:
    """Run a SMALL shell command synchronously on Colab and get stdout back
    immediately (for `which`, `ls`, `file`, quick version checks...).
    Hard-capped: timeout <=300s, output <=8KB (full log stays on Colab).
    For anything long/heavy use start_job + job_status/tail_log instead.

    Args:
        cmd: shell command, e.g. 'file samples/target.bin | head -5'.
        timeout: max seconds to wait (default 30, capped 300).
    """
    try:
        _guard(cmd)
        t = min(int(timeout), 300)
        # HTTP timeout must exceed the command timeout, else a 61-300s
        # command dies in urllib first and looks like a dead tunnel
        r = client.post_json("/exec", {"cmd": cmd, "timeout": t},
                             timeout=t + 30)
    except (BridgeError, ValueError) as e:
        return _ERR.format(e)
    out = json.dumps(r, ensure_ascii=False, indent=1)
    return cap_text(out, cfg.output_cap, cfg.output_hard_cap)


@mcp.tool()
def jobs_list(limit: int = 20) -> str:
    """List recent jobs on Colab (newest first) — id, name, state, runtime.
    Handy to re-discover a job_id after the context got trimmed."""
    try:
        r = client.get_json(f"/jobs?limit={max(1, min(int(limit), 100))}")
    except BridgeError as e:
        return _ERR.format(e)
    return json.dumps(r, ensure_ascii=False, indent=1)


@mcp.tool()
def wait_job(job_id: str, timeout: int = 60) -> str:
    """Block until a job finishes or N seconds pass (server-side wait, tunnel
    friendly). Returns final status + last 20 log lines in one call.

    Args:
        job_id: id from start_job.
        timeout: max seconds to wait (default 60, capped 300).
    """
    try:
        r = client.get_json(f"/job/wait/{job_id}?timeout={min(int(timeout), 300)}",
                            timeout=min(int(timeout), 300) + 30)
    except BridgeError as e:
        return _ERR.format(e)
    text = json.dumps(r, ensure_ascii=False, indent=1)
    return cap_text(text, cfg.output_cap, cfg.output_hard_cap)


# --------------------- v2: remote file conveniences ----------------------
@mcp.tool()
def read_file(remote_path: str, max_bytes: int = 16384) -> str:
    """Read a small text file from the Colab workspace straight into the
    chat (scripts, notes, GhidraHeadless reports, decompiled snippets...).
    Capped (default 16KB, max 128KB); download_file for binaries.

    Args:
        remote_path: file relative to workspace/, e.g. 'out/report.txt'.
        max_bytes: how much to return (default 16384, capped 131072).
    """
    try:
        r = client.get_json(
            f"/file?path={urllib.parse.quote(remote_path)}&max_bytes={min(int(max_bytes), 131072)}"
        )
    except BridgeError as e:
        return _ERR.format(e)
    return json.dumps(r, ensure_ascii=False, indent=1)


@mcp.tool()
def write_file(remote_path: str, content: str) -> str:
    """Write a text file on Colab (e.g. drop an analysis script, notes, or
    a bash wrapper) without leaving the chat. Max 4MB — use upload_file for
    binaries/large files.

    Args:
        remote_path: destination relative to workspace/, e.g. 'analyze.py'.
        content: full text content of the file.
    """
    try:
        r = client.post_json("/file", {"path": remote_path, "content": content})
    except BridgeError as e:
        return _ERR.format(e)
    return json.dumps(r, ensure_ascii=False, indent=1)


@mcp.tool()
def delete_path(remote_path: str) -> str:
    """Delete a file (or an EMPTY directory) inside the Colab workspace.
    Refuses to delete non-empty dirs — delete contents first (safer against
    accidental 'rm -rf out').

    Args:
        remote_path: path relative to workspace/.
    """
    try:
        r = client._request("DELETE", f"/file?path={urllib.parse.quote(remote_path)}")
    except BridgeError as e:
        return _ERR.format(e)
    if isinstance(r, bytes):
        r = json.loads(r.decode("utf-8", "replace"))
    return json.dumps(r, ensure_ascii=False, indent=1)


@mcp.tool()
def file_info(remote_path: str) -> str:
    """Stat a file/dir on Colab: size, mtime, sha256 — check integrity or
    progress before/after big transfers."""
    try:
        r = client.get_json(f"/file/info?path={urllib.parse.quote(remote_path)}")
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
                   interval: int | None = None, download: bool = False,
                   local_path: str = "") -> str:
    """Pack analysis artifacts on Colab now (and optionally auto-checkpoint
    periodically) into workspace/out/ so nothing is lost if the session drops.

    Args:
        source: folder under workspace/ to pack (default 'out').
        archive: output path under workspace/ ending .tar.zst, .tar.gz or .zip.
        interval: >0 schedule auto-checkpoint every N seconds; 0 DISABLE the
            auto-checkpoint; omit/None leave the current setting unchanged.
        download: also fetch the finished archive to this PC (sha256-verified).
        local_path: local destination when download=True; default
            <download_dir>/<basename>.
    """
    from pathlib import Path as _P

    payload = {"source": source, "archive": archive}
    if interval is not None:
        payload["interval"] = int(interval)
    try:
        r = client.post_json("/pack", payload)
        if download:
            dest = _P(local_path).expanduser() if local_path else (
                cfg.download_dir / Path(r["archive"]).name
            )
            d = client.download_file(r["archive"], dest)
            r["downloaded"] = d
    except BridgeError as e:
        return _ERR.format(e)
    return json.dumps(r, ensure_ascii=False, indent=1)


@mcp.tool()
def install_packages(apt: list[str] | None = None, pip: list[str] | None = None) -> str:
    """Install packages on the Colab VM as a TRACKED job — poll it with
    job_status / wait_job, cancel with cancel_job, full log via tail_log.
    Runs apt-get install (and) pip install in one job; shell-quoted, so
    package names and version specs are safe.

    Args:
        apt: system packages (apt-get), e.g. ['binutils', 'strace'].
        pip: python packages (pip install), e.g. ['capstone', 'unicorn'].
    """
    apt = apt or []
    pip = pip or []
    if not apt and not pip:
        return _ERR.format("nothing to install: pass apt and/or pip lists")
    try:
        r = client.post_json("/env", {"apt": apt, "pip": pip})
    except BridgeError as e:
        return _ERR.format(e)
    return json.dumps(r, ensure_ascii=False, indent=1)


@mcp.tool()
def search_logs(pattern: str, path: str = "logs", max_hits: int = 20) -> str:
    """Grep the Colab workspace (logs, reports, code) without downloading
    files. Matches carry path:lineno:line — handy to find an error across
    job logs or locate a string in reports.

    Args:
        pattern: regex accepted by grep; plain substrings also work.
        path: dir/file under workspace/ to search (default 'logs').
        max_hits: max matches returned (default 20, capped 100).
    """
    try:
        r = client.get_json(
            f"/grep?pattern={urllib.parse.quote(pattern)}"
            f"&path={urllib.parse.quote(path)}&max_hits={min(int(max_hits), 100)}"
        )
    except BridgeError as e:
        return _ERR.format(e)
    return cap_text(json.dumps(r, ensure_ascii=False, indent=1),
                    cfg.output_cap, cfg.output_hard_cap)


if __name__ == "__main__":
    mcp.run()  # stdio transport, works with Hermes/DeepSeek MCP clients
