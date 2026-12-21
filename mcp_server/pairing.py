"""Pairing state for the colab-re-mcp MCP server.

The quick tunnel URL changes on every Colab restart, so pairing data lives
in a small JSON file next to the MCP config -- never inside the repo and
never inside git. `pair_session(url, token)` updates it at runtime, no
restart of the MCP server needed.
"""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

_URL_RE = re.compile(
    r"^(https://[A-Za-z0-9.-]+(:\d+)?(/.*)?"  # production: quick tunnel
    r"|http://(127\.0\.0\.1|localhost)(:\d+)?(/.*)?)$"  # local testing only
)
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-\.]{16,128}$")


class PairingError(Exception):
    pass


@dataclass
class PairState:
    url: str = ""
    token: str = ""
    workspace: str = "workspace"
    paired_at: float = 0.0
    history: list = field(default_factory=list)

    def public(self) -> dict:
        """A copy safe to print: token masked."""
        d = asdict(self)
        d["token"] = (self.token[:4] + "…" + self.token[-4:]) if self.token else ""
        d["history"] = [
            {**h, "token": (h.get("token", "")[:4] + "…")}
            for h in self.history[-5:]
        ]
        return d


class PairingStore:
    """Thread-safe, file-backed store. Rotation = just call pair_session again."""

    def __init__(self, state_file: Path):
        self._file = state_file
        self._lock = threading.Lock()
        self._state = PairState()
        self._load()

    # -- persistence -----------------------------------------------------
    def _load(self) -> None:
        try:
            data = json.loads(self._file.read_text("utf-8"))
            self._state = PairState(
                url=data.get("url", ""),
                token=data.get("token", ""),
                workspace=data.get("workspace", "workspace"),
                paired_at=data.get("paired_at", 0.0),
                history=data.get("history", []),
            )
        except (OSError, ValueError):
            pass  # first run / corrupted state -> defaults

    def _flush(self) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(asdict(self._state), indent=2, ensure_ascii=False), "utf-8"
        )
        tmp.replace(self._file)
        try:  # keep it private on unix-ish systems
            self._file.chmod(0o600)
        except OSError:
            pass

    # -- api -------------------------------------------------------------
    def current(self) -> PairState:
        with self._lock:
            return self._state

    def is_paired(self) -> bool:
        s = self.current()
        return bool(s.url and s.token)

    def pair(self, url: str, token: str, workspace: str = "workspace") -> PairState:
        url = (url or "").strip().rstrip("/")
        token = (token or "").strip()
        if not _URL_RE.match(url):
            raise PairingError(f"invalid tunnel url: {url!r}")
        if not _TOKEN_RE.match(token):
            raise PairingError(
                "invalid token: expect 16-128 chars of [A-Za-z0-9_-] (Bearer)"
            )
        with self._lock:
            if self._state.url or self._state.url != url:
                self._state.history.append(
                    {
                        "url": self._state.url,
                        "token": self._state.token,
                        "workspace": self._state.workspace,
                        "paired_at": self._state.paired_at,
                        "rotated_at": time.time(),
                    }
                )
            self._state = PairState(
                url=url, token=token, workspace=workspace or "workspace",
                paired_at=time.time(),
                history=self._state.history,
            )
            self._flush()
            return self._state

    def clear(self) -> None:
        with self._lock:
            self._state = PairState()
            self._flush()
