"""HTTP client bridge from the local MCP server to the Colab worker.

Implements the mandatory mechanisms:
  * Bearer token auth on every request
  * retry + exponential backoff when the quick tunnel drops
  * chunked upload / download with sha256 verification and resume
  * timeouts tuned for long-lived RE jobs (jobs are async, so calls stay short)
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

from config import Config

USER_AGENT = "colab-re-mcp/1.0"


class BridgeError(Exception):
    """Raised for unrecoverable bridge failures (after retries)."""


class Client:
    def __init__(self, config: Config, get_pairing):
        self.cfg = config
        self._get_pairing = get_pairing  # callable -> PairState

    # -- low level -------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Optional[bytes] = None,
        headers: Optional[dict] = None,
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
    ) -> dict | bytes:
        pair = self._get_pairing()
        if not (pair.url and pair.token):
            raise BridgeError("not paired: call pair_session(url, token) first")

        url = f"{pair.url}{path}"
        hdrs = {
            "Authorization": f"Bearer {pair.token}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        if headers:
            hdrs.update(headers)

        attempts = self.cfg.max_retries if retries is None else retries
        last_err: Exception | None = None
        for attempt in range(attempts + 1):
            req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
            try:
                with urllib.request.urlopen(
                    req, timeout=timeout or self.cfg.request_timeout
                ) as resp:
                    raw = resp.read()
                    ctype = resp.headers.get("content-type", "")
                    if "application/json" in ctype:
                        return json.loads(raw.decode("utf-8", "replace") or "{}")
                    return raw
            except urllib.error.HTTPError as e:
                # 4xx from the worker is an answer, not a network drop -> no retry
                detail = e.read()[:500].decode("utf-8", "replace")
                if 400 <= e.code < 500 and e.code != 429:
                    raise BridgeError(f"HTTP {e.code}: {detail}") from e
                last_err = e
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                last_err = e  # tunnel hiccup -> retry with backoff
            if attempt < attempts:
                delay = self.cfg.backoff_base * (2 ** attempt)
                time.sleep(min(delay, 8.0))
        raise BridgeError(f"tunnel unreachable after {attempts} retries: {last_err}")

    # -- convenience -----------------------------------------------------
    def get_json(self, path: str, **kw) -> dict:
        out = self._request("GET", path, **kw)
        return out if isinstance(out, dict) else {"raw": out.decode("utf-8", "replace")}

    def post_json(self, path: str, payload: dict, **kw) -> dict:
        body = json.dumps(payload).encode("utf-8")
        kw.setdefault("headers", {})["Content-Type"] = "application/json"
        out = self._request("POST", path, body=body, **kw)
        return out if isinstance(out, dict) else {"raw": out.decode("utf-8", "replace")}

    # -- chunked, resumable transfer -------------------------------------
    def _chunk_path(self, local: Path, remote: str, direction: str) -> Path:
        stem = hashlib.sha256(remote.encode()).hexdigest()[:16]
        return self.cfg.download_dir / f".{direction}-{stem}-{local.name}"

    def upload_file(self, local: Path, remote: str) -> dict:
        """Send a local file to Colab in chunks; resumes from last acked chunk.

        A tunnel hiccup mid-transfer surfaces as 409 (offset mismatch) on the
        next chunk PUT -- recover instead of failing the whole upload.
        """
        if not local.is_file():
            raise BridgeError(f"local file not found: {local}")
        total = local.stat().st_size
        sha = hashlib.sha256()
        with open(local, "rb") as f:
            while True:
                block = f.read(1024 * 1024)
                if not block:
                    break
                sha.update(block)

        meta = self.post_json("/upload/init", {
            "path": remote, "size": total, "sha256": sha.hexdigest(),
        })
        upload_id = meta["upload_id"]
        chunk_size = int(meta.get("chunk_size", self.cfg.chunk_size))

        sent = int(meta.get("received", 0))  # server-acked resume offset
        with open(local, "rb") as f:
            f.seek(sent)
            idx = sent // chunk_size
            consecutive_errors = 0
            while f.tell() < total:
                data = f.read(chunk_size)
                try:
                    r = self._request(
                        "PUT",
                        f"/upload/chunk/{upload_id}/{idx}",
                        body=data,
                        headers={"Content-Type": "application/octet-stream"},
                        timeout=max(60.0, self.cfg.request_timeout),
                        retries=0,  # per-chunk; we re-align instead of blind retry
                    )
                except BridgeError as e:
                    msg = str(e)
                    if "409" in msg or "offset mismatch" in msg:
                        # worker's offset differs (tunnel hiccup dup/retry) ->
                        # re-align via the clean status endpoint (409-regex
                        # sniffing only as last resort for old workers)
                        st = self._chunk_ack(upload_id)
                        if st is not None:
                            off = st
                            sent, idx = off, off // chunk_size
                            f.seek(sent)
                            consecutive_errors = 0
                            continue
                    consecutive_errors += 1
                    if consecutive_errors > 5:
                        raise
                    time.sleep(1.0)
                    continue
                consecutive_errors = 0
                if isinstance(r, dict) and "received" in r:
                    sent = int(r["received"])
                    idx = int(r.get("next_index", sent // chunk_size))
                else:
                    sent += len(data)
                    idx += 1
        return self.post_json("/upload/finish", {"upload_id": upload_id})

    def _chunk_ack(self, upload_id: str) -> int | None:
        """Ask the worker for its current received offset.

        Primary: GET /upload/status/<id> (v2.1+). Fallback for older workers:
        PUT an empty chunk at index 0 to elicit a 409 whose body carries the
        worker's real offset (never triggers a write: index 0 with received>0
        mismatches, and received==0 writes zero bytes either way).
        """
        try:
            r = self.get_json(f"/upload/status/{upload_id}")
            if "received" in r:
                return int(r["received"])
        except BridgeError:
            pass
        try:
            self._request(
                "PUT", f"/upload/chunk/{upload_id}/0",
                body=b"", headers={"Content-Type": "application/octet-stream"},
                retries=0,
            )
        except BridgeError as e:
            m = re.search(r"['\"]received['\"]:\s*(\d+)", str(e))
            if m:
                return int(m.group(1))
        return None

    def download_file(self, remote: str, local: Path) -> dict:
        """Fetch a Colab file in chunks; resumes from last written chunk."""
        meta = self.post_json("/download/init", {"path": remote})
        total = int(meta["size"])
        remote_sha = meta.get("sha256", "")
        download_id = meta["download_id"]
        chunk_size = int(meta.get("chunk_size", self.cfg.chunk_size))

        local.parent.mkdir(parents=True, exist_ok=True)
        done = 0
        # resume: keep partial data in .part next to final target
        part = local.with_suffix(local.suffix + ".part")
        if part.exists():
            done = part.stat().st_size
            if done > total:
                done = 0
                part.unlink()
        mode = "ab" if done else "wb"
        idx = done // chunk_size
        with open(part, mode) as f:
            while done < total:
                try:
                    data = self._request(
                        "GET",
                        f"/download/chunk/{download_id}/{idx}",
                        timeout=max(120.0, self.cfg.request_timeout * 2),
                        retries=0,  # loop re-raises non-retryable errors itself
                    )
                except BridgeError as e:
                    # 416 = past EOF: worker v2.0.1 signals end-of-stream;
                    # only OK if we actually have all bytes by now
                    if "416" in str(e):
                        if done >= total:
                            break
                        raise BridgeError(
                            f"unexpected early 416: have {done}/{total} bytes"
                        ) from e
                    raise
                if isinstance(data, dict):
                    raise BridgeError(f"unexpected json chunk: {data}")
                if not data:
                    raise BridgeError("empty chunk from worker")
                f.write(data)
                done += len(data)
                idx += 1

        sha = hashlib.sha256()
        with open(part, "rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                sha.update(block)
        if remote_sha and sha.hexdigest() != remote_sha:
            part.unlink(missing_ok=True)
            raise BridgeError(
                f"sha256 mismatch after download: local={sha.hexdigest()} remote={remote_sha}"
            )
        part.replace(local)
        return {"path": str(local), "size": done, "sha256": sha.hexdigest()}
