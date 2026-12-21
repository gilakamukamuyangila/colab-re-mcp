---
name: colab-re-mcp
description: Remote Google Colab compute bridge for heavy tasks (reverse engineering, long builds, big data). The agent asks the user to run ONE installer cell in Colab, gets back a temporary URL + token, pairs via MCP tools (pair_session), then runs jobs, transfers files, and retrieves artifacts through the tunnel. Links are NOT permanent — re-pair every session.
license: MIT
---

# Skill: colab-re-mcp — Colab remote compute via MCP

## When to use

Use this skill when the user's own machine is too weak for a heavy compute task
(big binary analysis, reverse engineering builds, long compiles, large dataset
processing) and free Google Colab (2 vCPU / ~12GB RAM / ~100GB disk) is enough.

The flow: **the agent asks the user to run one cell in Colab** → the user
returns a `PAIR_URL` + `PAIR_TOKEN` → the agent pairs → the agent runs
everything remotely through the MCP tools below.

## CRITICAL RULES (read first)

1. **ALWAYS ASK FIRST — never run the Colab side yourself.**
   You have no browser here. The user must paste the installer cell into
   THEIR Colab. Ask, wait for their output, then continue.

2. **The URL is NOT permanent.** `*.trycloudflare.com` links change on every
   Colab restart / reconnect / idle timeout (Colab kills sessions after
   ~90 min idle on free tier, ~12h max). If every tool call suddenly fails
   with `unreachable` / `tunnel unreachable after N retries`:
   - Do NOT debug the code — the session simply died.
   - Tell the user: "Session Colab-nya mati. Rerun cell installer-nya dan
     kasih aku PAIR_URL + PAIR_TOKEN yang baru."
   - Then call `pair_session(url, token)` again. Workspace files may have
     been wiped by the restart — re-upload if needed.

3. **Do not paste the token into shared/logged places.** It grants full
   remote-code-execution on that Colab VM until the session ends.

4. **Workspace is ephemeral.** Anything not packed into
   `workspace/out/artifacts.tar.zst` (via `pack_artifacts`) can vanish on
   restart. Pack regularly on long jobs; use `pack_artifacts(..., interval=600)`
   for auto-checkpointing.

## Step 1 — Ask the user to set up Colab (copy this message)

> Buka https://colab.research.google.com (CPU runtime biasa aja), bikin
> notebook baru, dan paste cell ini, terus run:
>
> ```python
> !curl -fsSL "https://raw.githubusercontent.com/gilakamukamuyangila/colab-re-mcp/main/colab/colab_install.py" -o c.py && python c.py
> ```
>
> Tunggu ±1 menit sampai keluar blok `COLAB-RE-MCP SESSION READY` dengan
> `PAIR_URL` dan `PAIR_TOKEN`. Kalau installer bilang `rerun this cell`,
> cukup run cell-nya sekali lagi (quick tunnel kadang butuh 2 attempt).
> Terus kirim ke aku dua baris itu persis.

Optional extras you can offer the user:
- `--with-re-tools`: appends apt RE tools (binutils, file, zstd, strace,
  ltrace) to the same cell: `... && python c.py --with-re-tools`
- The Chrome extension (`extension/` folder, load unpacked) keeps the Colab
  tab alive (anti-AFK) and auto-copies PAIR_URL/PAIR_TOKEN — recommended for
  long sessions, otherwise the tab must stay open.

## Step 2 — Pair

Tool call:
```
pair_session(url="<PAIR_URL>", token="<PAIR_TOKEN>")
```
It health-checks immediately. On success you get RAM/disk/CPU of the VM.

If it errors `paired but health check failed`: wrong URL/token or the
tunnel died between print and pair → ask for a fresh run of the cell.

## Step 3 — Work remotely (18 MCP tools)

| Situation | Tool |
| --- | --- |
| Check machine / session alive | `health_check()` |
| What survived a restart | `sync_state()` |
| Small quick command (which, file, ls, version) | `quick_exec(cmd, timeout=30)` — output capped 8KB |
| Heavy/long task (build, analyze, big script) | `start_job(cmd, cwd, name)` → `job_status` / `tail_log` / `wait_job` |
| Kill a stuck job | `cancel_job(job_id)` |
| Drop a script/text file onto Colab | `write_file(remote_path, content)` |
| Edit/inspect small text files remotely | `read_file(remote_path)` |
| Send a big binary (samples, tarballs) | `upload_file(local_path, remote_path)` |
| Fetch results | `download_file(remote_path, local_path?)` |
| Look around the remote workspace | `list_dir(path)` |
| Check file size/integrity | `file_info(remote_path)` |
| Clean up | `delete_path(remote_path)` (refuses non-empty dirs) |
| Snapshot everything in out/ | `pack_artifacts(source="out", archive="out/artifacts.tar.zst", interval=0)` |

### Patterns that work well

Install tooling once per session (workspace is wiped on restart):
```
quick_exec("apt-get install -y -qq binutils file zstd || pip install --quiet radare2")
```

Long analysis job + poll:
```
start_job("python analyze.py samples/target.bin", name="r2-analyze")
wait_job(job_id, timeout=300)      # blocks server-side, returns tail too
```

Retrieve results:
```
pack_artifacts()                   # -> out/artifacts.tar.zst
download_file("out/artifacts.tar.zst")
```

### Error map

| Symptom | Meaning | Action |
| --- | --- | --- |
| `unreachable` / retries exhausted | session dead / tunnel dropped | ask user to rerun installer cell, re-pair (rule 2) |
| `HTTP 401` | token wrong/rotated | re-pair |
| `HTTP 400 path escapes workspace` | tried to touch files outside `workspace/` | path must stay relative to workspace |
| `HTTP 416` mid-download | end-of-stream signal (normal) | bridge handles it; only an error if bytes are missing |
| `timeout` state from quick_exec | command exceeded its timeout | switch to `start_job` |

## Install on the agent PC (one-time, done by whoever sets this skill up)

```
git clone https://github.com/gilakamukamuyangila/colab-re-mcp
pip install "mcp[cli]" fastapi uvicorn
python colab-re-mcp/mcp_server/server.py
```
Register in the MCP client config (stdio):
`command: python`, `args: ["<path>/colab-re-mcp/mcp_server/server.py"]`.
State (pairing) lands in `~/.colab_re_mcp/state.json`; downloads in
`~/colab_re_downloads/`. No credentials are stored in the repo.

## Notes

- All remote commands run under `bash -lc` inside the Colab VM with cwd
  inside `workspace/` — that VM is disposable by design, nothing else on the
  user's PC is exposed.
- Output fed back to you is capped (8KB soft / 32KB hard) to protect context;
  full logs live at `workspace/logs/` on Colab — use `tail_log` with more
  lines instead of re-running commands.
