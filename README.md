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

## Tools MCP (v2.2 — 20 tools)

| Tool | Fungsi |
| --- | --- |
| `pair_session(url, token, workspace?)` | Pairing/rotasi ke sesi Colab aktif; langsung divalidasi via health check. Tanpa restart MCP. |
| `health_check()` | Uptime, CPU, RAM total/available, disk free, job aktif, RTT tunnel. |
| `sync_state()` | Job + checkpoint terakhir + penggunaan disk; untuk pulih setelah disconnect. |
| `start_job(cmd, cwd?, name?)` | Jalankan perintah shell berat secara async; log penuh ke `workspace/logs/job-<id>.log`. |
| `job_status(job_id)` | status/exit code/runtime. |
| `jobs_list(limit?)` | daftar job terbaru (newest first) — re-discover job_id setelah context terpotong. |
| `wait_job(job_id, timeout?)` | blok server-side sampai job selesai (tunnel friendly); balik status + 20 baris log terakhir dalam 1 call. |
| `tail_log(job_id, max_lines?)` | ekor log (di-cap agar hemat konteks LLM). |
| `cancel_job(job_id)` | SIGTERM lalu SIGKILL ke process group. |
| `quick_exec(cmd, timeout?)` | **v2:** perintah kecil sinkron (≤300s, output ≤8KB) — `which`, `file`, cek versi, dsb. |
| `install_packages(apt?, pip?)` | **v2.2:** apt/pip install sebagai job terlacak (poll/wait/cancel, PEP 668-safe). |
| `search_logs(pattern, path?, max_hits?)` | **v2.2:** grep remote di logs/reports/workspace tanpa download. |
| `upload_file(local_path, remote_path)` | chunk 1MB, sha256, auto-resume. |
| `download_file(remote_path, local_path?)` | chunk, sha256, resume dari `.part`. |
| `list_dir(remote_path?)` | listing dalam workspace. |
| `read_file(remote_path, max_bytes?)` | **v2:** baca file teks kecil di Colab langsung ke chat (≤128KB). |
| `write_file(remote_path, content)` | **v2:** tulis file teks di Colab dari chat (≤4MB) — drop script tanpa upload. |
| `delete_path(remote_path)` | **v2:** hapus file / dir kosong (menolak dir berisi — anti rm -rf). |
| `file_info(remote_path)` | **v2:** stat + sha256 file/direktori di Colab. |
| `pack_artifacts(source?, archive?, interval?, download?)` | pack tar.zst/tar.gz/zip + auto-checkpoint berkala; `download=True` juga menarik hasilnya ke PC lokal (sha256-verified). |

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

Alur klasik (binary masuk → analisis → hasil pulang):

```
pair_session(url="https://x.trycloudflare.com", token="TOK")
upload_file(local_path="/home/me/samples/firmware.bin", remote_path="samples/firmware.bin")
write_file(remote_path="analyze.py", content="<script analisis lengkap>")
start_job(cmd="python analyze.py samples/firmware.bin", name="firmware-analyze")
wait_job(job_id="<id>", timeout=120)          # tunggu sekali call, dapat status+tail
pack_artifacts(source="out", archive="out/artifacts.tar.zst")
download_file(remote_path="out/artifacts.tar.zst")
sync_state()
```

Alur cepat (v2) untuk eksplorasi tanpa banyak gerakan:

```
pair_session(url=..., token=...)
quick_exec(cmd="file samples/firmware.bin; sha256sum samples/firmware.bin")   # identifikasi instan
read_file(remote_path="out/report.txt")        # baca hasil kecil langsung ke chat
jobs_list()                                    # lupa job_id? list lagi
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

## Smoke/stress test di Colab

Setelah bootstrap jalan dan Anda sudah `pair_session` dari agent, minta agent menjalankan rangkaian ini untuk memverifikasi link end-to-end:

```
health_check()                                   # RAM/disk/uptime
quick_exec(cmd="nproc; free -m | head -2; df -h /content | tail -1")
quick_exec(cmd="seq 1 200000 > workspace/out/seq.txt; wc -l workspace/out/seq.txt")
write_file(remote_path="stresstest.py", content="import hashlib,os\nprint('hash', hashlib.sha256(os.urandom(8*1024*1024)).hexdigest())\n")
quick_exec(cmd="python stresstest.py")
start_job(cmd="sleep 45; echo background-done", name="bg-wait")
quick_exec(cmd="ls")                             # tunjukkan tunnel tetap hidup saat job jalan
wait_job(job_id="<id>", timeout=60)
pack_artifacts(source="out", archive="out/stress.tar.zst")
download_file(remote_path="out/stress.tar.zst")
sync_state()
```

Point yang dicek: tunnel tidak mati saat job panjang jalan (async), transfer chunk+sha256 hidup dua arah, checkpoint muncul di `sync_state()`, dan semua guard tetap menolak path di luar `workspace/` (coba `quick_exec(cmd="ls /etc > workspace/out/x.txt")` — diperbolehkan karena output-nya yang dikunci, tapi `read_file("../../etc/passwd")` akan ditolak).
