# colab-re-mcp

**Bridge komputasi Reverse Engineering (RE) berat dari Google Colab (CPU) ke PC lokal Anda**, dikonsumsi oleh agent desktop (DeepSeek / Hermes) melalui protokol **MCP** (Model Context Protocol).

Arsitektur:

```
┌──────────────┐   MCP (stdio)   ┌──────────────────┐   HTTPS + Bearer   ┌────────────────────┐
│ Hermes /     │ ──────────────► │ mcp_server        │ ──────────────────► │ colab/worker.py     │
│ DeepSeek     │  tool calls     │ (PC lokal, Python)│  Cloudflare Quick   │ (FastAPI di Colab   │
│ desktop      │ ◄────────────── │ pair/jobs/transfer│  Tunnel (ephemeral) │  CPU, workspace/)   │
└──────────────┘   capped output └──────────────────┘                     └────────────────────┘
                                        ▲                                       │
                                        └── extension/ (MV3 anti-AFK + copy) ────┘
```

## Pohon direktori

```
colab-re-mcp/
├── README.md
├── mcp_server/
│   ├── server.py        # FastMCP server: definisi schema semua tool
│   ├── config.py        # konfigurasi via env var + output capping
│   ├── pairing.py       # pair_session / rotasi URL+token, state JSON lokal (tidak di-commit)
│   └── bridge.py        # HTTP client: Bearer auth, retry+backoff, chunked transfer sha256
├── colab/
│   ├── worker.py        # FastAPI worker: Bearer auth, job runner, chunked transfer, checkpoint
│   └── bootstrap_colab.py # one-command setup di Colab (venv, token, cloudflared quick tunnel)
└── extension/
    ├── manifest.json     # MV3
    ├── background.js     # alarm keepalive + health check tunnel
    ├── content.js        # anti-AFK Colab + auto-detect PAIR_URL/PAIR_TOKEN
    ├── popup.html/js     # tombol copy URL / token / pair_session(...)
    └── icons/            # icon16/48/128.png
```

## Tools MCP

| Tool | Fungsi |
| --- | --- |
| `pair_session(url, token, workspace?)` | Pairing/rotasi ke sesi Colab aktif; langsung divalidasi via health check. Tanpa restart MCP. |
| `health_check()` | Uptime, CPU, job aktif, RTT tunnel. |
| `sync_state()` | Job + checkpoint terakhir + penggunaan disk; untuk pulih setelah disconnect. |
| `start_job(cmd, cwd?, name?)` | Jalankan perintah shell berat secara async; log penuh ke `workspace/logs/job-<id>.log`. |
| `job_status(job_id)` | status/exit code/runtime. |
| `tail_log(job_id, max_lines?)` | ekor log (di-cap agar hemat konteks LLM). |
| `cancel_job(job_id)` | SIGTERM lalu SIGKILL ke process group. |
| `upload_file(local_path, remote_path)` | chunk 1MB, sha256, auto-resume. |
| `download_file(remote_path, local_path?)` | chunk, sha256, resume dari `.part`. |
| `list_dir(remote_path?)` | listing dalam workspace. |
| `pack_artifacts(source?, archive?, interval?)` | zip/tar.zst + auto-checkpoint berkala ke `workspace/out/`. |

Semua akses file di Colab **dikunci ke `workspace/`** (path traversal guard di `safe_path`).

## Setup di PC lokal (sekali)

```bash
git clone https://github.com/<akun-anda>/colab-re-mcp.git
cd colab-re-mcp
python -m venv .venv && . .venv/bin/activate
pip install "mcp>=1.2" httpx
```

Lalu di Hermes / DeepSeek desktop, tambahkan MCP server (stdio):

```json
{
  "mcpServers": {
    "colab-re-mcp": {
      "command": "<path-ke>/colab-re-mcp/.venv/bin/python",
      "args": ["<path-ke>/colab-re-mcp/mcp_server/server.py"],
      "env": { "COLAB_RE_DOWNLOAD_DIR": "<folder-download-anda>" }
    }
  }
}
```

## Menjalankan worker di Colab (CPU runtime)

Buka https://colab.research.google.com, pilih runtime **CPU**, lalu jalankan satu cell:

```python
!curl -fsSL https://raw.githubusercontent.com/<akun-anda>/colab-re-mcp/main/colab/bootstrap_colab.py -o b.py && python b.py
```

Bootstrap (idempotent, cache-first) akan: membuat venv terisolasi, memasang fastapi/uvicorn jika belum ada, **membuat Bearer token acak baru**, menjalankan worker di `127.0.0.1:8765`, menyalakan **Cloudflare Quick Tunnel**, lalu mencetak:

```
PAIR_URL   : https://some-random-words.trycloudflare.com
PAIR_TOKEN: <48-char-token>
```

Opsi: `python b.py --with-re-tools` juga memasang `binutils file zstd strace ltrace` via apt (cache).

## Pairing + rotasi

URL quick tunnel **berubah tiap restart Colab** — jangan pernah commit URL/token ke git. Setiap kali berubah:

1. Copy `PAIR_URL` dan `PAIR_TOKEN` dari output cell (ekstensi browser bisa auto-detect dan one-click copy).
2. Panggil tool MCP: `pair_session(url="https://…trycloudflare.com", token="…")`.

Rotasi token = regenerate di Colab (rerun bootstrap) + `pair_session` lagi. State pairing tersimpan di `~/.colab_re_mcp/state.json` (chmod 600), tidak di repo.

## Contoh urutan tool call Hermes

```
pair_session(url="https://x.trycloudflare.com", token="TOK")
upload_file(local_path="/home/me/samples/firmware.bin", remote_path="samples/firmware.bin")
start_job(cmd="python analyze.py samples/firmware.bin", name="firmware-analyze")
job_status(job_id="<id>")
tail_log(job_id="<id>", max_lines=40)
pack_artifacts(source="out", archive="out/artifacts.tar.zst")
download_file(remote_path="out/artifacts.tar.zst", local_path="")
sync_state()
```

## Ekstensi browser (anti-AFK)

`chrome://extensions` → Developer mode → **Load unpacked** → pilih folder `extension/`. Fitur:

- alarm tiap 1 menit mengirim NUDGE ke tab Colab (event mouse/keyboard sintetis) agar idle-detection Colab tidak memutus runtime;
- auto-detect baris `PAIR_URL`/`PAIR_TOKEN` dari output cell dan menyimpannya lokal;
- popup: tombol **Copy URL / Copy Token / Copy pair_session(...)** + indikator health tunnel;
- asumsi runtime tetap *ephemeral*: kalau tetap terputus, cukup rerun bootstrap dan `pair_session` ulang.

## Checklist keamanan

- [x] **Tidak ada token/PAT yang di-commit.** Token GitHub hanya diinput manual saat clone/push; **revoke setelah selesai**. Token Colab dirandom tiap sesi bootstrap.
- [x] **Bearer auth di setiap endpoint worker** (`hmac.compare_digest`, konstanta waktu), token 256-bit `secrets.token_urlsafe(32)`.
- [x] **Scope minimal**: ekstensi hanya minta `storage/alarms/clipboardWrite/notifications`, host permission hanya `colab.research.google.com` + `*.trycloudflare.com`.
- [x] **Path traversal guard**: semua operasi file di Colab dikunci ke `workspace/`.
- [x] **Output cap**: stdout ke LLM di-cap (`COLAB_RE_OUTPUT_CAP`, default 8KB) agar konteks tidak meledak; log penuh tetap di file.
- [x] **Retry + backoff eksponensial** saat tunnel drop; 4xx (mis. 401) tidak diretry (jawaban nyata, bukan drop).
- [x] **Rotasi tanpa restart**: `pair_session` menimpa URL+token kapan pun.
- [x] **Auto-checkpoint**: `pack_artifacts(..., interval=N)` mem-package hasil ke `out/artifacts.tar.zst` tiap N detik; `sync_state()` melaporkannya.
- [ ] **Anda**: revoke PAT GitHub setelah repo ter-publish, dan jangan share token Colab.

## Batasan

- Quick tunnel `trycloudflare.com` tanpa SLA; jika sering putus, pertimbangkan named tunnel Cloudflare (perlu akun) — worker tidak perlu berubah, hanya cara tunnel dibuat.
- `pack_artifacts` .tar.zst memerlukan binary `zstd` (Colab punya default; bootstrap `--with-re-tools` memastikan).
- Job runner sengaja **tidak** sandbox penuh (agent punya kebutuhan tool beragam); kepercayaan bersandar pada VM Colab yang ephemeral + workspace jail.
