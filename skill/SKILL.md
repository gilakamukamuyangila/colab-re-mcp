---
name: colab-re-mcp
description: Remote Google Colab compute bridge for heavy tasks (reverse engineering, long builds, big data). One-time setup registers a local MCP server; per session the agent asks the user to run ONE installer cell in Colab, gets back a temporary URL + token, pairs via pair_session, then runs jobs, transfers files and retrieves artifacts over the tunnel. Links are NOT permanent — re-pair every session.
license: MIT
---

# Skill: colab-re-mcp — Colab remote compute via MCP

## What's in this folder (self-contained)

```
skill/
├── SKILL.md            ← this file (the playbook)
├── SKILL-ID.md         ← quick summary in Indonesian
├── requirements.txt    ← python deps for the MCP server
├── mcp_server/         ← the MCP server you will register (4 files, stdlib + mcp + requests only)
│   ├── server.py       ← entry point: 20 tools (pair_session, start_job, ...)
│   ├── bridge.py       ← HTTP client: bearer auth, retry, chunked transfer
│   ├── pairing.py      ← pairing state (~/.colab_re_mcp/state.json)
│   └── config.py       ← env-var config + output caps
└── colab/
    └── colab_install.py ← the ONE cell the user runs on Google Colab
```

The agent PC needs `python >= 3.10` and this folder. That's all.

## PHASE 0 — one-time install on the agent PC

Whoever sets this skill up (you, or the user) must register the MCP server
with the desktop client ONCE. The server is `mcp_server/server.py`, it
speaks stdio, no arguments needed.

1. Install deps into the python that will run it:

```bash
pip install -r requirements.txt   # mcp, requests
```

2. Register the server with your MCP client. Examples for the common ones
   (adjust the path to where this skill folder lives — here `SKILL_DIR`):

**Claude Desktop / Claude Code** (`claude_desktop_config.json`):
```json
{
  "mcpServers": {
    "colab-re-mcp": {
      "command": "python",
      "args": ["/absolute/path/to/skill/mcp_server/server.py"]
    }
  }
}
```

**Hermes / DeepSeek desktop (or any MCP client with a JSON config):**
same shape — name it `colab-re-mcp`, command `python`, single arg
`/absolute/path/to/skill/mcp_server/server.py`.

**Anything that only takes a command line:**
```bash
python /absolute/path/to/skill/mcp_server/server.py   # stdio MCP on fd 0/1
```

Env vars (all optional): `COLAB_RE_STATE_FILE` (default
`~/.colab_re_mcp/state.json`), `COLAB_RE_DOWNLOAD_DIR` (default
`~/colab_re_downloads`), `COLAB_RE_TIMEOUT` (default 60).

3. Verify the server starts (do this once, not per chat):

```bash
echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}' | python mcp_server/server.py
```
A JSON reply containing `"colab-re-mcp"` means it works. If the tools
appear in your client after restart, Phase 0 is done — never repeat it in
normal chats.

## PHASE 1 — per session: ASK the user (never skip)

The Colab side is the USER's browser tab, not yours. Send this message
(keep the cell verbatim):

> Buka https://colab.research.google.com (runtime CPU biasa), bikin
> notebook baru, paste cell ini dan run:
>
> ```python
> !curl -fsSL "https://raw.githubusercontent.com/gilakamukamuyangila/colab-re-mcp/main/colab/colab_install.py" -o c.py && python c.py
> ```
>
> Tunggu ±1 menit sampai muncul blok `COLAB-RE-MCP SESSION READY`
> berisi `PAIR_URL` dan `PAIR_TOKEN`. Kirim dua baris itu ke aku persis.
> Kalau installer bilang "rerun this cell", run sekali lagi (tunnel
> kadang butuh attempt ke-2).

Options you can offer:
- RE tools: append ` --with-re-tools` to `python c.py` (apt: binutils,
  file, zstd, strace, ltrace).
- Long sessions: the user should keep the Colab tab open, or install the
  Chrome extension from the repo (`extension/`, load unpacked) — it does
  anti-AFK + auto-copies PAIR_URL/PAIR_TOKEN.

## PHASE 2 — pair (every session, after Colab output arrives)

Call the MCP tool with the two values the user just gave you:
```
pair_session(url="https://something-words.trycloudflare.com", token="AbCd...")
```
It health-checks live and replies with the VM's RAM/disk/CPU. If it says
`paired but health check failed` → wrong URL/token or tunnel already died →
ask the user to rerun the cell and try again.

State is persisted (`~/.colab_re_mcp/state.json`), so after a client
restart `health_check()` alone tells you whether the pairing still lives.

## PHASE 3 — work remotely (20 MCP tools)

| Situation | Tool |
| --- | --- |
| Machine alive? RAM/disk/uptime | `health_check()` |
| What survived a restart | `sync_state()` |
| Small command (which, file, ls) | `quick_exec(cmd, timeout=30)` — ≤300s, ≤8KB out |
| Heavy/long task | `start_job(cmd, cwd="workspace", name)` → `job_status` / `tail_log` / `wait_job` |
| Kill a stuck job | `cancel_job(job_id)` |
| **Install RE tools / libs** | `install_packages(apt=["binutils","strace"], pip=["capstone"])` — tracked job: poll/wait/cancel like any job |
| **Find an error across logs** | `search_logs("ERROR", path="logs")` — grep remote workspace, no download |
| Drop script/text onto Colab | `write_file(remote_path, content)` |
| Read small text file | `read_file(remote_path)` |
| Send big binary | `upload_file(local_path, remote_path)` |
| Fetch results | `download_file(remote_path, local_path?)` |
| Look around workspace | `list_dir(path)` |
| File size/integrity | `file_info(remote_path)` |
| Clean up | `delete_path(remote_path)` (refuses non-empty dirs) |
| Snapshot out/ + fetch in one | `pack_artifacts(source="out", archive="out/artifacts.tar.zst", interval=0, download=True)` |

Patterns:
```
install_packages(apt=["radare2"], pip=["capstone"])   # tracked env job
quick_exec("r2 -v")
start_job("python analyze.py samples/target.bin", name="r2")
wait_job(job_id, timeout=300)              # blocks server-side + tail
search_logs("ERROR", path="logs")           # locate failures across job logs
pack_artifacts(interval=600)                # auto-checkpoint every 10 min
pack_artifacts(download=True)               # pack NOW + fetch to this PC
download_file("out/artifacts.tar.zst")
```

## THE LINK IS NOT PERMANENT — failure playbook

`*.trycloudflare.com` URLs die with every Colab restart, idle timeout
(~90 min free tier) or 12h cap. The moment tools return
`unreachable` / `tunnel unreachable after N retries`:

1. Do NOT debug the code — the session is simply dead.
2. Tell the user: "Session Colab-nya mati. Rerun cell installer-nya dan
   kirim aku PAIR_URL + PAIR_TOKEN yang baru."
3. `pair_session(url=..., token=...)` again — no MCP restart needed.
4. Workspace was probably wiped: `sync_state()`, re-upload inputs if gone.

Other errors: `HTTP 401` → stale token, re-pair. `HTTP 400 path escapes
workspace` → remote_path must be relative to `workspace/`. `HTTP 416`
mid-download → normal end-of-stream, the bridge handles it.

## Safety notes

- The token is full remote-code-execution on that Colab VM until the
  session ends — never echo it into shared logs.
- All remote commands run under `bash -lc` jailed to `workspace/`; the
  VM is disposable, the user's PC is not exposed.
- Tool output is capped (8KB soft / 32KB hard) to protect your context;
  full logs are at `workspace/logs/` on Colab — use `tail_log`.
