"""Shared configuration for the colab-re-mcp MCP server.

Everything is overridable via environment variables so the same code runs
on any desktop machine (DeepSeek / Hermes agents) without edits.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

APP_NAME = "colab-re-mcp"


@dataclass
class Config:
    # Persistent pairing state (survives MCP restarts; never committed).
    state_file: Path = field(
        default_factory=lambda: Path(
            os.environ.get(
                "COLAB_RE_STATE_FILE",
                str(Path.home() / ".colab_re_mcp" / "state.json"),
            )
        )
    )
    # Local directory where downloads land (created on demand).
    download_dir: Path = field(
        default_factory=lambda: Path(
            os.environ.get("COLAB_RE_DOWNLOAD_DIR", str(Path.home() / "colab_re_downloads"))
        )
    )
    # HTTP settings for the tunnel.
    request_timeout: float = float(os.environ.get("COLAB_RE_TIMEOUT", "60"))
    connect_timeout: float = float(os.environ.get("COLAB_RE_CONNECT_TIMEOUT", "15"))
    # Retry with exponential backoff when the quick tunnel hiccups.
    max_retries: int = int(os.environ.get("COLAB_RE_MAX_RETRIES", "5"))
    backoff_base: float = float(os.environ.get("COLAB_RE_BACKOFF_BASE", "0.5"))
    # File transfer chunk size (bytes) for upload/download.
    chunk_size: int = int(os.environ.get("COLAB_RE_CHUNK_SIZE", str(1024 * 1024)))
    # Cap on text returned into the LLM context (bytes) so tool output stays cheap.
    output_cap: int = int(os.environ.get("COLAB_RE_OUTPUT_CAP", str(8 * 1024)))
    output_hard_cap: int = int(os.environ.get("COLAB_RE_OUTPUT_HARD_CAP", str(32 * 1024)))


def load_config() -> Config:
    return Config()


def cap_text(text: str, cap: int, hard: int) -> str:
    """Truncate long text and append an explicit marker so the agent knows."""
    encoded = text.encode("utf-8", "replace")
    limit = max(cap, 0)
    if len(encoded) <= limit:
        return text
    kept = encoded[: min(limit, hard)].decode("utf-8", "ignore")
    return kept + f"\n...[truncated {len(encoded) - min(limit, hard)} bytes; use tail_log or log file]"
