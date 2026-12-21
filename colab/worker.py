"""Colab-side worker: FastAPI app exposing the compute bridge to the MCP server.

Security model:
  * every endpoint requires `Authorization: Bearer <token>` (constant-time compare)
  * all filesystem access is jailed to <base>/workspace via a path guard
  * stdout returned to callers is capped; full logs are kept on disk

The app is meant to be started by colab/bootstrap.py inside the Colab VM,
sitting behind a Cloudflare quick tunnel.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import shutil
import subprocess
import tarfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response

# ---------------------------------------------------------------------------
# Paths & runtime knobs
# ---------------------------------------------------------------------------
BASE_DIR = Path(os.environ.get("COLAB_RE_BASE", "/content/colab_re_mcp"))
WORKSPACE = BASE_DIR / "workspace"
OUT_DIR = WORKSPACE / "out"
LOGS_DIR = WORKSPACE / "logs"
TMP_DIR = BASE_DIR / "tmp"

CHUNK_SIZE = int(os.environ.get("COLAB_RE_CHUNK_SIZE", str(1024 * 1024)))
LOG_TAIL_CAP = 500          # lines
TEXT_CAP = int(os.environ.get("COLAB_RE_OUTPUT_CAP", str(8 * 1024)))  # bytes to LLM

TOKEN = os.environ.get("COLAB_RE_TOKEN", "")
if not TOKEN:  # dev convenience; bootstrap always sets a strong random one
    TOKEN = secrets.token_urlsafe(32)

STARTED_AT = time.time()

for _p in (WORKSPACE, OUT_DIR, LOGS_DIR, TMP_DIR):
    _p.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="colab-re-mcp worker", version="1.0")

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def _auth(authorization: str | None) -> None:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    supplied = authorization[7:].strip()
    if not hmac.compare_digest(supplied, TOKEN):
        raise HTTPException(401, "invalid bearer token")


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    if request.url.path in ("/health", "/state"):  # still token-protected below
        pass
    try:
        _auth(request.headers.get("authorization"))
    except HTTPException as e:
        return JSONResponse({"detail": e.detail}, status_code=e.status_code)
    return await call_next(request)


# ---------------------------------------------------------------------------
# Path traversal guard -- everything is jailed to workspace/
# ---------------------------------------------------------------------------

def safe_path(relative: str | None, base: Path = WORKSPACE) -> Path:
    rel = (relative or "").strip()
    if rel == "":
        return base
    # reject null bytes and absolute-looking components early
    if "\x00" in rel:
        raise HTTPException(400, "null byte in path")
    p = (base / rel).resolve()
    base_r = base.resolve()
    if p != base_r and base_r not in p.parents:
        raise HTTPException(400, f"path escapes workspace: {relative!r}")
    return p


# ---------------------------------------------------------------------------
# Job runner
# ---------------------------------------------------------------------------

class Job:
    def __init__(self, cmd: str, cwd: Path, name: str):
        self.id = uuid.uuid4().hex[:12]
        self.cmd = cmd
        self.cwd = cwd
        self.name = name or cmd[:40]
        self.state = "running"
        self.exit_code: int | None = None
        self.started = time.time()
        self.finished: float | None = None
        self.proc: subprocess.Popen | None = None
        self.log_path = LOGS_DIR / f"job-{self.id}.log"

    def run(self) -> None:
        with open(self.log_path, "ab") as log:
            log.write(f"$ {self.cmd}\n".encode())
            log.flush()
            self.proc = subprocess.Popen(
                ["bash", "-lc", self.cmd],
                cwd=str(self.cwd),
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                preexec_fn=os.setsid,  # own process group -> killable tree
            )
        self.exit_code = self.proc.wait()
        self.finished = time.time()
        self.state = "done" if self.exit_code == 0 else "failed"

    def kill(self) -> None:
        if self.proc and self.state == "running":
            import signal

            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                for _ in range(10):
                    if self.proc.poll() is not None:
                        break
                    time.sleep(0.5)
                if self.proc.poll() is None:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                self.state = "killed"
            except ProcessLookupError:
                pass

    def info(self) -> dict:
        return {
            "job_id": self.id,
            "name": self.name,
            "cmd": self.cmd,
            "state": self.state,
            "exit_code": self.exit_code,
            "runtime_s": round((self.finished or time.time()) - self.started, 1),
            "log": str(self.log_path.relative_to(WORKSPACE)),
        }


class JobRunner:
    def __init__(self, workers: int = 4):
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=workers)

    def start(self, cmd: str, cwd_rel: str, name: str) -> dict:
        if cwd_rel in ("", ".", "workspace"):
            cwd = WORKSPACE  # workspace root itself
        else:
            cwd = safe_path(cwd_rel)
        if not cwd.is_dir():
            raise HTTPException(400, f"cwd not a dir: {cwd_rel!r}")
        job = Job(cmd, cwd, name)
        with self.lock:
            self.jobs[job.id] = job
        self.pool.submit(job.run)
        return job.info()

    def get(self, job_id: str) -> Job:
        with self.lock:
            job = self.jobs.get(job_id)
        if not job:
            raise HTTPException(404, f"unknown job: {job_id}")
        return job

    def tail(self, job_id: str, max_lines: int) -> str:
        job = self.get(job_id)
        if not job.log_path.exists():
            return ""
        with open(job.log_path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))  # cap tail read to 256KB
            text = f.read().decode("utf-8", "replace")
        lines = text.splitlines()[-max_lines:]
        out = "\n".join(lines)
        return out[:TEXT_CAP]


runner = JobRunner()

# ---------------------------------------------------------------------------
# Job endpoints
# ---------------------------------------------------------------------------

@app.post("/job/start")
async def job_start(request: Request):
    body = await request.json()
    cmd = (body.get("cmd") or "").strip()
    if not cmd:
        raise HTTPException(400, "empty cmd")
    return runner.start(cmd, body.get("cwd", "workspace"), body.get("name", ""))


@app.get("/job/status/{job_id}")
def job_status(job_id: str):
    return runner.get(job_id).info()


@app.get("/job/tail/{job_id}")
def job_tail(job_id: str, max_lines: int = 40):
    return {"job_id": job_id, "text": runner.tail(job_id, max_lines)}


@app.post("/job/cancel/{job_id}")
def job_cancel(job_id: str):
    job = runner.get(job_id)
    job.kill()
    return job.info()

# ---------------------------------------------------------------------------
# Chunked, resumable transfers
# ---------------------------------------------------------------------------

_transfers: dict[str, dict] = {}


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


@app.post("/upload/init")
async def upload_init(req: Request):
    body = await req.json()
    target = safe_path(body["path"])
    target.parent.mkdir(parents=True, exist_ok=True)
    upload_id = uuid.uuid4().hex[:12]
    part = TMP_DIR / f"up-{upload_id}.part"
    received = 0
    if part.exists():  # resume a previous attempt of the same id is not possible; fresh
        part.unlink()
    _transfers[upload_id] = {
        "target": str(target), "size": int(body["size"]),
        "sha256": body["sha256"], "part": str(part),
        "received": 0, "chunks": {}, "created": time.time(),
    }
    return {"upload_id": upload_id, "chunk_size": CHUNK_SIZE, "received": received}


@app.put("/upload/chunk/{upload_id}/{idx}")
async def upload_chunk(upload_id: str, idx: int, request: Request):
    t = _transfers.get(upload_id)
    if not t:
        raise HTTPException(404, "unknown upload")
    data = await request.body()
    offset = idx * CHUNK_SIZE
    if offset != t["received"]:
        return JSONResponse(
            {"received": t["received"], "error": "offset mismatch, resume from received"},
            status_code=409,
        )
    with open(t["part"], "ab") as f:
        f.write(data)
    t["received"] += len(data)
    t["chunks"][idx] = len(data)
    return {"received": t["received"], "next_index": t["received"] // CHUNK_SIZE}


@app.post("/upload/finish")
async def upload_finish(request: Request):
    body = await request.json()
    t = _transfers.get(body["upload_id"])
    if not t:
        raise HTTPException(404, "unknown upload")
    part = Path(t["part"])
    if not part.exists():
        raise HTTPException(400, "no data uploaded")
    if part.stat().st_size != t["size"]:
        raise HTTPException(400, f"size mismatch: {part.stat().st_size} != {t['size']}")
    sha = _sha256_file(part)
    if sha != t["sha256"]:
        part.unlink(missing_ok=True)
        raise HTTPException(400, f"sha256 mismatch: {sha} != {t['sha256']}")
    target = Path(t["target"])
    target.parent.mkdir(parents=True, exist_ok=True)
    part.replace(target)
    _transfers.pop(body["upload_id"], None)
    return {"path": str(target.relative_to(WORKSPACE)), "size": t["size"], "sha256": sha}


@app.post("/download/init")
async def download_init(request: Request):
    body = await request.json()
    src = safe_path(body["path"])
    if not src.is_file():
        raise HTTPException(404, f"no file: {body['path']}")
    download_id = uuid.uuid4().hex[:12]
    _transfers[download_id] = {"path": str(src), "created": time.time()}
    return {
        "download_id": download_id, "size": src.stat().st_size,
        "sha256": _sha256_file(src), "chunk_size": CHUNK_SIZE,
        "name": src.name,
    }


@app.get("/download/chunk/{download_id}/{idx}")
def download_chunk(download_id: str, idx: int):
    t = _transfers.get(download_id)
    if not t:
        raise HTTPException(404, "unknown download; call download/init first")
    src = Path(t["path"])
    offset = idx * CHUNK_SIZE
    with open(src, "rb") as f:
        f.seek(offset)
        data = f.read(CHUNK_SIZE)
    return Response(content=data, media_type="application/octet-stream")


# ---------------------------------------------------------------------------
# Filesystem listing
# ---------------------------------------------------------------------------

@app.get("/ls")
def ls(path: str = ""):
    target = safe_path(path)
    if not target.is_dir():
        raise HTTPException(400, f"not a directory: {path!r}")
    entries = []
    for child in sorted(target.iterdir()):
        st = child.stat()
        entries.append({
            "name": child.name,
            "is_dir": child.is_dir(),
            "size": st.st_size,
            "mtime": round(st.st_mtime, 1),
        })
    return {"path": path or ".", "count": len(entries), "entries": entries}


# ---------------------------------------------------------------------------
# Packing / auto-checkpoint
# ---------------------------------------------------------------------------

_checkpoint_lock = threading.Lock()
_checkpoint_interval: int | None = None


def pack(source_rel: str, archive_rel: str) -> dict:
    with _checkpoint_lock:
        src = safe_path(source_rel)
        if not src.is_dir():
            raise HTTPException(400, f"not a directory: {source_rel!r}")
        archive = safe_path(archive_rel)
        if archive.suffix not in (".zip", ".zst") and not archive_rel.endswith((".tar.zst", ".zip")):
            raise HTTPException(400, "archive must end with .tar.zst or .zip")
        archive.parent.mkdir(parents=True, exist_ok=True)
        tmp = archive.with_suffix(archive.suffix + ".tmp")
        if archive_rel.endswith(".tar.zst"):
            with tarfile.open(tmp, "w") as tar:  # uncompressed tar first
                for child in sorted(src.rglob("*")):
                    tar.add(child, arcname=str(child.relative_to(src)))
            import shutil as _sh

            if _sh.which("zstd"):  # binary path (Colab default)
                import subprocess as sp

                with open(tmp, "rb") as fin, open(archive, "wb") as fout:
                    sp.run(["zstd", "-T2", "-19", "-f", "-", "-o", "/dev/stdout"],
                           stdin=fin, stdout=fout, check=True)
            else:  # python fallback (local sandboxes without zstd binary)
                import zstandard

                cctx = zstandard.ZstdCompressor(level=19, threads=-1)
                with open(tmp, "rb") as fin, open(archive, "wb") as fout:
                    cctx.copy_stream(fin, fout)
            tmp.unlink(missing_ok=True)
        else:
            import zipfile

            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as z:
                for child in sorted(src.rglob("*")):
                    if child.is_file():
                        z.write(child, str(child.relative_to(src)))
            tmp.replace(archive)
        sha = _sha256_file(archive)
        return {
            "archive": str(archive.relative_to(WORKSPACE)),
            "size": archive.stat().st_size,
            "sha256": sha,
            "source": source_rel,
        }


@app.post("/pack")
async def pack_endpoint(request: Request):
    body = await request.json()
    interval = int(body.get("interval", 0))
    r = pack(body.get("source", "out"), body.get("archive", "out/artifacts.tar.zst"))
    global _checkpoint_interval
    if interval > 0:
        _checkpoint_interval = interval
        if not getattr(pack_endpoint, "_timer_started", False):
            pack_endpoint._timer_started = True
            t = threading.Thread(target=_checkpoint_loop, daemon=True)
            t.start()
    if interval > 0:
        r["auto_checkpoint_s"] = interval
    return r


def _checkpoint_loop():
    while True:
        time.sleep(_checkpoint_interval or 0)
        try:
            pack("out", "out/artifacts.tar.zst")
        except HTTPException:
            pass
        except Exception as e:  # keep the loop alive regardless
            print("checkpoint error:", e, flush=True)


# ---------------------------------------------------------------------------
# Health / state
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    return {
        "status": "ok",
        "worker": "colab-re-mcp/1.0",
        "uptime_s": round(time.time() - STARTED_AT, 1),
        "cpu_count": os.cpu_count(),
        "workspace": str(WORKSPACE),
        "jobs_running": sum(
            1 for j in runner.jobs.values() if j.state == "running"
        ),
        "token_prefix": TOKEN[:4] + "…",
    }


@app.get("/state")
def state():
    def _du(p: Path) -> int:
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())

    return {
        "health": health(),
        "jobs": [j.info() for j in runner.jobs.values()],
        "transfers_active": len(_transfers),
        "workspace_bytes": _du(WORKSPACE),
        "checkpoints": [
            {
                "path": str(c.relative_to(WORKSPACE)),
                "size": c.stat().st_size,
                "mtime": round(c.stat().st_mtime, 1),
            }
            for c in sorted(OUT_DIR.glob("*.tar.zst")) + sorted(OUT_DIR.glob("*.zip"))
        ],
        "auto_checkpoint_s": _checkpoint_interval,
    }
