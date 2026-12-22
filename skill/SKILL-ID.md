# colab-re-mcp — Skill for AI agents (Bahasa Indonesia)

Skill ini punya dua file: `SKILL.md` (petunjuk utama, bahasa Inggris agar
kompatibel dengan agent apapun) dan `SKILL-ID.md` (ringkasan Indonesia).
Baca `SKILL.md` untuk aturan lengkapnya; ini versi singkatnya:

## Kapan dipakai
Tugas berat (reverse engineering, build panjang, data gede) yang mesin lokal
gak kuat → gasin di Google Colab gratis (2 vCPU / 12GB RAM / 100GB disk).

## Aturan main (WAJIB)
1. **NANYA DULU** — agent gak pegang browser. Minta user run cell installer
   di Colab-nya sendiri, tunggu output `PAIR_URL` + `PAIR_TOKEN`, baru lanjut.
2. **Link GAK PERMANEN** — `*.trycloudflare.com` mati tiap restart/idle
   (~90 menit idle, ~12 jam max). Kalau semua tool call gagal
   `unreachable`: JANGAN debug kode — minta user rerun cell installer dan
   kirim URL+token baru, lalu `pair_session` lagi.
3. Token = remote-code-execution di VM itu. Jangan di-share/di-log.
4. Workspace Colab itu ephemeral — pack hasil penting ke
   `out/artifacts.tar.zst` (via `pack_artifacts`) sebelum sesi mati.

## Alur
1. Minta user paste cell ini di Colab (CPU runtime):
   ```python
   !curl -fsSL "https://raw.githubusercontent.com/gilakamukamuyangila/colab-re-mcp/main/colab/colab_install.py" -o c.py && python c.py
   ```
   (+ `--with-re-tools` kalau mau tools RE apt; ekstensi `extension/`
   untuk anti-AFK kalau sesi bakal lama).
2. User kirim `PAIR_URL` + `PAIR_TOKEN` → agent panggil
   `pair_session(url=..., token=...)` (auto health-check).
3. Kerja remote pakai 18 tool MCP: `quick_exec`, `start_job`/`wait_job`/
   `tail_log`, `upload_file`/`download_file`, `read_file`/`write_file`,
   `list_dir`, `pack_artifacts`, dst. Lihat tabel lengkap di `SKILL.md`.

## Setup sekali di PC (buat yang pasang skill)
```
git clone https://github.com/gilakamukamuyangila/colab-re-mcp
pip install "mcp[cli]" fastapi uvicorn
```
Daftarkan `mcp_server/server.py` sebagai MCP server (stdio) di client
agent lu. State pairing di `~/.colab_re_mcp/state.json` (auto, gak di-commit).
