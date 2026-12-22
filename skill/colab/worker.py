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
import gzip
import hmac
import os
import secrets
import shutil
import signal
import subprocess
import tarfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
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

app = FastAPI(title="colab-re-mcp worker", version="2.0")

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
        if self.state != "running":
            return
        self.state = "killed"  # set first: races with run() finishing
        self.finished = self.finished or time.time()
        if not self.proc:
            return  # handle lost (already reaped) -> state stays 'killed'
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            for _ in range(10):
                if self.proc.poll() is not None:
                    break
                time.sleep(0.5)
            if self.proc.poll() is None:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass  # already dead; state stays 'killed'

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


# v2: quick synchronous exec for small commands (guards against blocking
# the tunnel: hard timeout, capped output, full log still on disk)
@app.post("/exec")
async def exec_sync(request: Request):
    body = await request.json()
    cmd = (body.get("cmd") or "").strip() if isinstance(body.get("cmd"), str) else ""
    if not cmd:
        raise HTTPException(400, "empty cmd")
    try:
        timeout = min(float(body.get("timeout", 30)), 300)
    except (TypeError, ValueError):
        raise HTTPException(400, "timeout must be a number")
    cwd_rel = body.get("cwd", "workspace") or "workspace"
    cwd = WORKSPACE if cwd_rel in ("", ".", "workspace") else safe_path(cwd_rel)
    if not cwd.is_dir():
        raise HTTPException(400, f"cwd not a dir: {cwd_rel!r}")
    log_path = LOGS_DIR / f"exec-{uuid.uuid4().hex[:8]}.log"
    with open(log_path, "wb") as log:
        log.write(f"$ {cmd}\n".encode())
    try:
        proc = subprocess.run(
            ["bash", "-lc", cmd], cwd=str(cwd), timeout=timeout,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        out, rc = proc.stdout, proc.returncode
        state = "done" if rc == 0 else "failed"
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"") + b"\n[TIMEOUT]"
        rc, state = 124, "timeout"
    with open(log_path, "ab") as log:
        log.write(out if isinstance(out, bytes) else str(out).encode())
    text = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out)
    return {
        "state": state, "exit_code": rc, "timeout_s": timeout,
        "stdout": text[:TEXT_CAP],
        "stdout_bytes": len(text),
        "truncated": len(text) > TEXT_CAP,
        "log": str(log_path.relative_to(WORKSPACE)),
    }


# v2: job listing + wait
@app.get("/jobs")
def jobs_list(limit: int = 20):
    with runner.lock:
        jobs = sorted(runner.jobs.values(), key=lambda j: j.started, reverse=True)
    return {"count": min(len(jobs), limit), "jobs": [j.info() for j in jobs[:limit]]}


@app.get("/job/wait/{job_id}")
def job_wait(job_id: str, timeout: int = 60):
    job = runner.get(job_id)
    deadline = time.time() + min(timeout, 300)
    while job.state == "running" and time.time() < deadline:
        time.sleep(0.5)
    info = job.info()
    info["waited_s"] = round(time.time() - (job.started or time.time()), 1)
    tail = runner.tail(job_id, 20)
    return {**info, "tail": tail[:TEXT_CAP]}


# ---------------------------------------------------------------------------
# v2: remote file conveniences for agents
# ---------------------------------------------------------------------------

@app.get("/file")
def file_read(path: str, max_bytes: int = 16384):
    p = safe_path(path)
    if not p.is_file():
        raise HTTPException(404, f"no file: {path!r}")
    size = p.stat().st_size
    limit = min(max(int(max_bytes), 1), 131072)
    with open(p, "rb") as f:
        data = f.read(limit)
    text = data.decode("utf-8", "replace")
    return {
        "path": path, "size": size, "returned_bytes": len(data),
        "truncated": size > limit,
        "content": text if size else "",
    }


# v2.2: package install as a tracked job (agent can poll/cancel it like any other)
@app.post("/env")
async def env_install(request: Request):
    body = await request.json()
    apt = body.get("apt", [])
    pip = body.get("pip", [])
    if isinstance(apt, str):
        apt = [apt]
    if isinstance(pip, str):
        pip = [pip]
    if not apt and not pip:
        raise HTTPException(400, "nothing to install: pass 'apt' and/or 'pip' lists")
    import shlex

    parts = []
    if apt:
        parts.append("apt-get install -y " + " ".join(shlex.quote(p) for p in apt))
    if pip:
        # PEP 668: system pip on newer Debian/Colab images refuses installs
        # unless allowed; the flag is harmless where not needed (warning only
        # on very old pip, and Colab's pip accepts it silently).
        parts.append(
            "pip install --break-system-packages "
            + " ".join(shlex.quote(p) for p in pip)
        )
    cmd = " && ".join(parts)
    return runner.start(cmd, "workspace", name="env-install")


# v2.2: grep the workspace (logs, reports, code) without pulling files
@app.get("/grep")
def grep(pattern: str, path: str = "logs", max_hits: int = 20, max_line: int = 200):
    import shlex

    if not pattern or not pattern.strip():
        raise HTTPException(400, "empty pattern")
    p = safe_path(path if path else "logs")
    if not p.exists():
        raise HTTPException(404, f"no such path: {path!r}")
    max_hits = max(1, min(int(max_hits), 100))
    # grep -R works on files AND dirs; -l style not needed, we cap output
    cmd = (
        f"grep -rn --binary-files=without-match -m {max_hits} "
        f"{shlex.quote(pattern)} {shlex.quote(str(p))} 2>/dev/null | head -{max_hits}"
    )
    out = subprocess.run(["bash", "-lc", cmd], stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         timeout=30)
    text = out.stdout.decode("utf-8", "replace")[:TEXT_CAP]
    # strip the workspace prefix so paths read like the rest of the API
    rel = []
    for line in text.splitlines():
        abs_p = str(WORKSPACE) + "/"
        if line.startswith(abs_p):
            line = line[len(abs_p):]
        rel.append(line)
    return {
        "pattern": pattern, "path": path, "hits": len(rel),
        "truncated": out.returncode not in (0, 1),
        "text": "\n".join(rel)[:TEXT_CAP],
    }


@app.post("/file")
async def file_write(request: Request):
    body = await request.json()
    path = (body.get("path") or "").strip() if isinstance(body.get("path"), str) else ""
    content = body.get("content", "")
    if not path:
        raise HTTPException(400, "empty path")
    if not isinstance(content, str):
        raise HTTPException(400, "content must be a string (use upload for binaries)")
    if not path:
        raise HTTPException(400, "empty path")
    if len(content.encode("utf-8")) > 4 * 1024 * 1024:
        raise HTTPException(400, "content too large (max 4MB); upload_file instead")
    p = safe_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    binary = content.encode("utf-8")
    p.write_bytes(binary)
    return {
        "path": path, "size": len(binary),
        "sha256": hashlib.sha256(binary).hexdigest(),
    }


@app.delete("/file")
def file_delete(path: str):
    p = safe_path(path)
    if not p.exists():
        raise HTTPException(404, f"no such path: {path!r}")
    if p.is_dir():
        if any(p.iterdir()):
            raise HTTPException(400, f"dir not empty (recursive delete refused): {path!r}")
        p.rmdir()
    else:
        p.unlink()
    return {"deleted": path}


@app.get("/file/info")
def file_info(path: str):
    p = safe_path(path)
    if not p.exists():
        raise HTTPException(404, f"no such path: {path!r}")
    st = p.stat()
    return {
        "path": path, "is_dir": p.is_dir(),
        "size": st.st_size if not p.is_dir() else None,
        "mtime": round(st.st_mtime, 1),
        "sha256": None if p.is_dir() else _sha256_file(p),
    }

# ---------------------------------------------------------------------------
# Chunked, resumable transfers
# ---------------------------------------------------------------------------

_transfers: dict[str, dict] = {}
_TRANSFERS_TTL = 6 * 3600  # drop idle transfer metadata after 6h (memory guard)

_transfers_sweeper = None


def _sweep_transfers() -> None:
    """Remove finished/abandoned transfer records so long sessions don't leak."""
    cutoff = time.time() - _TRANSFERS_TTL
    for k in [k for k, v in _transfers.items() if v.get("created", 0) < cutoff]:
        _transfers.pop(k, None)


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


@app.post("/upload/init")
async def upload_init(req: Request):
    body = await req.json()
    target = safe_path(body.get("path", ""))
    sha = body.get("sha256", "")
    size = body.get("size")
    if not sha or not isinstance(size, int) or size < 0:
        raise HTTPException(400, "fields 'path', 'size' (int) and 'sha256' are required")
    _sweep_transfers()
    target.parent.mkdir(parents=True, exist_ok=True)
    upload_id = uuid.uuid4().hex[:12]
    part = TMP_DIR / f"up-{upload_id}.part"
    part.unlink(missing_ok=True)  # fresh id each time; no stale leftovers
    _transfers[upload_id] = {
        "target": str(target), "size": size, "sha256": sha,
        "part": str(part), "received": 0, "chunks": {}, "created": time.time(),
    }
    return {"upload_id": upload_id, "chunk_size": CHUNK_SIZE, "received": 0}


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


@app.get("/upload/status/{upload_id}")
def upload_status(upload_id: str):
    """Clean resync point for clients after a 409: their offset vs ours."""
    t = _transfers.get(upload_id)
    if not t:
        raise HTTPException(404, "unknown upload")
    return {"received": t["received"], "next_index": t["received"] // CHUNK_SIZE}


@app.post("/upload/finish")
async def upload_finish(request: Request):
    body = await request.json()
    uid = body.get("upload_id", "")
    t = _transfers.get(uid)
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
        _transfers.pop(uid, None)
        raise HTTPException(400, f"sha256 mismatch: {sha} != {t['sha256']}")
    target = Path(t["target"])
    target.parent.mkdir(parents=True, exist_ok=True)
    part.replace(target)
    _transfers.pop(uid, None)
    return {"path": str(target.relative_to(WORKSPACE)), "size": t["size"], "sha256": sha}


@app.post("/download/init")
async def download_init(request: Request):
    body = await request.json()
    src = safe_path(body.get("path", ""))
    if not src.is_file():
        raise HTTPException(404, f"no file: {body.get('path')!r}")
    _sweep_transfers()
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
    size = src.stat().st_size
    if offset >= size:  # past EOF: 416 so clients can detect end-of-stream
        raise HTTPException(416, f"offset {offset} beyond file size {size}")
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


def _staged_pack_name(archive: Path) -> Path:
    """artifacts.tar.zst -> artifacts.tar.gz (full-suffix swap; with_suffix()
    would only replace the last suffix and produce artifacts.tar.tar.gz)."""
    name = archive.name
    for suf in (".tar.zst", ".tar.gz", ".zip"):
        if name.endswith(suf):
            return archive.with_name(name[: -len(suf)] + ".tar.gz")
    return archive  # unreachable: extension validated by the caller


def _install(staged: Path, target: Path) -> None:
    """Move staged file onto target atomically; cross-device safe (EXDEV)."""
    try:
        os.replace(staged, target)
    except OSError:  # different filesystem: copy beside target, then replace
        beside = target.with_name(target.name + ".installing")
        shutil.copyfile(staged, beside)
        os.replace(beside, target)
        staged.unlink(missing_ok=True)


def _zstd_compress(plain: Path, out: Path) -> bool:
    """Compress via the zstd binary; False if missing, failed or 0-byte
    (exit code alone is not proof: some builds write nothing to pipes)."""
    if not shutil.which("zstd"):
        return False
    import subprocess as sp

    r = sp.run(["zstd", "-q", "-f", "-T2", str(plain), "-o", str(out)],
               capture_output=True)
    return r.returncode == 0 and out.exists() and out.stat().st_size > 0


def pack(source_rel: str, archive_rel: str) -> dict:
    with _checkpoint_lock:
        src = safe_path(source_rel)
        if not src.is_dir():
            raise HTTPException(400, f"not a directory: {source_rel!r}")
        archive = safe_path(archive_rel)
        if not archive_rel.endswith((".tar.zst", ".zip", ".tar.gz")):
            raise HTTPException(400, "archive must end with .tar.zst, .tar.gz or .zip")
        archive.parent.mkdir(parents=True, exist_ok=True)

        # Stage OUTSIDE the source tree (TMP_DIR sits beside workspace/, not
        # inside it) so temp files can never be self-included by rglob; the
        # final move is an atomic replace onto the target.
        # Skip ANY prior archive of ours in the source dir: the requested
        # target AND every extension we may have produced in earlier rounds
        # (.tar.gz fallback changes the name between rounds).
        skip_names = {archive.name}
        stem = archive.name
        for suf in (".tar.zst", ".tar.gz", ".zip"):
            if stem.endswith(suf):
                stem = stem[: -len(suf)]
                break
        skip_names |= {stem + s for s in (".tar.zst", ".tar.gz", ".zip")}
        stage = TMP_DIR / f"pack-{uuid.uuid4().hex[:8]}"
        stage.mkdir(parents=True, exist_ok=True)
        try:
            if archive_rel.endswith(".zip"):
                import zipfile

                staged = stage / "archive.zip"
                with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED) as z:
                    for child in sorted(src.rglob("*")):
                        if child.is_file() and child.name not in skip_names:
                            z.write(child, str(child.relative_to(src)))
                target = archive
            else:  # tar family
                plain = stage / "archive.tar"
                with tarfile.open(plain, "w") as tar:  # uncompressed tar first
                    for child in sorted(src.rglob("*")):
                        if child.name in skip_names:
                            continue  # never pack a previous round into itself
                        # recursive=False: rglob already yielded every child
                        tar.add(child, arcname=str(child.relative_to(src)),
                                recursive=False)
                target = archive
                if archive_rel.endswith(".tar.gz"):
                    staged = stage / "archive.tar.gz"
                    with open(plain, "rb") as fin, gzip.open(staged, "wb") as fout:
                        shutil.copyfileobj(fin, fout)
                else:  # .tar.zst requested
                    staged = stage / "archive.tar.zst"
                    if not _zstd_compress(plain, staged):
                        # no usable zstd -> deliver real gzip under a .tar.gz
                        # name (never a mislabeled or double-extension file)
                        staged = stage / "archive.tar.gz"
                        with open(plain, "rb") as fin, gzip.open(staged, "wb") as fout:
                            shutil.copyfileobj(fin, fout)
                        target = _staged_pack_name(archive)
            _install(staged, target)
            size = target.stat().st_size
            if size <= 0:  # silent-data-loss guard: never report a 0-byte win
                raise HTTPException(500, "pack produced a 0-byte archive")
            sha = _sha256_file(target)
            return {
                "archive": str(target.relative_to(WORKSPACE)),
                "size": size,
                "sha256": sha,
                "source": source_rel,
            }
        finally:
            shutil.rmtree(stage, ignore_errors=True)  # no .tmp/.tmp2 leftovers


@app.post("/pack")
async def pack_endpoint(request: Request):
    body = await request.json()
    try:
        interval = int(body.get("interval", 0))
    except (TypeError, ValueError):
        raise HTTPException(400, "interval must be an integer")
    if interval < 0:
        raise HTTPException(400, "interval must be >= 0")
    r = pack(body.get("source", "out"), body.get("archive", "out/artifacts.tar.zst"))
    global _checkpoint_interval
    if interval == 0 and "interval" in body:
        _checkpoint_interval = 0  # explicit disable: stop future rounds
    elif interval > 0:
        _checkpoint_interval = interval
        if not getattr(pack_endpoint, "_timer_started", False):
            pack_endpoint._timer_started = True
            t = threading.Thread(target=_checkpoint_loop, daemon=True)
            t.start()
    if "interval" in body:
        r["auto_checkpoint_s"] = _checkpoint_interval
    return r


def _checkpoint_loop():
    while True:
        interval = _checkpoint_interval or 0
        time.sleep(interval if interval > 0 else 60)  # sleep(None) would raise
        if not _checkpoint_interval or _checkpoint_interval <= 0:
            continue  # disabled between rounds; re-check next wake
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
    mem = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k] = int(v.strip().split()[0])  # kB
    except OSError:
        pass
    total_gb = round(mem.get("MemTotal", 0) / 1048576, 1)
    avail_gb = round(mem.get("MemAvailable", 0) / 1048576, 1)
    disk_free_gb = round(shutil.disk_usage(str(BASE_DIR)).free / 1073741824, 1)
    return {
        "status": "ok",
        "worker": "colab-re-mcp/2.0",
        "uptime_s": round(time.time() - STARTED_AT, 1),
        "cpu_count": os.cpu_count(),
        "ram_total_gb": total_gb,
        "ram_available_gb": avail_gb,
        "disk_free_gb": disk_free_gb,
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
            for c in sorted(
                OUT_DIR.glob("*.tar.zst")) + sorted(OUT_DIR.glob("*.tar.gz"))
            + sorted(OUT_DIR.glob("*.zip"))
        ],
        "auto_checkpoint_s": _checkpoint_interval,
    }


if __name__ == "__main__":
    # run as `python worker.py` (the way bootstrap/installer launches it)
    import uvicorn

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(os.environ.get("COLAB_RE_PORT", "8765")),
        log_level="warning",
    )
