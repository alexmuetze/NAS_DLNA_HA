# Simple NAS + MiniDLNA — a Home Assistant Add-on

Fork of [gregorwolf1973/EasyNas-HASSIO-Addon](https://github.com/gregorwolf1973/EasyNas-HASSIO-Addon), extended with an integrated **MiniDLNA (ReadyMedia)** media server and **one-way OneDrive-to-disk backups** (strictly read-only on OneDrive).

Turns your Home Assistant machine into network storage and a DLNA media server: Samba, WebDAV, FTP and MiniDLNA for Windows, macOS, Linux, smart TVs and media players, plus a web interface for drives, users, files and backups — all inside Home Assistant, no second box needed.

## What's new in this fork

- **Integrated MiniDLNA (ReadyMedia) media server**
  - Enable DLNA per share directly in the web UI, with selectable media type (`All`, `Video`, `Audio`, `Pictures`, `Pictures & Video`)
  - Live status card in Settings: indexed counts (Video / Audio / Images), connected clients, active folders, one-click **Rescan media**, **Restart**, and log viewer
  - Auto-detects the LAN interface for reliable SSDP/UPnP discovery in `host_network` mode, keeps a persistent server UUID, and excludes `/data/minidlna` from Home Assistant backups
  - Configurable via add-on options (`dlna_enabled`, `dlna_port`, `dlna_friendly_name`, `dlna_network_interface`, `dlna_root_container`, `dlna_inotify`, `dlna_extra_dirs`)
- **One-way OneDrive backup (Cloud → local disk, read-only on OneDrive)**
  - Dedicated **OneDrive Backup** section in the Backup tab to pull your entire OneDrive (or a subfolder) onto a local drive on a schedule (daily, weekly, every N hours, or manual)
  - Strictly read-only on OneDrive: nothing is ever uploaded, modified, or deleted in OneDrive
  - Two local modes: **Copy only** (keep locally even if deleted in OneDrive) or **Mirror 1:1** (move replaced/deleted local files into `.versions/<timestamp>/` with configurable retention)
  - Automatic OAuth refresh-token persistence, USB mount-point safety check, OneDrive-friendly rate limiting, live progress bar, logs, and HA failure notifications
- **Parallel installation & local build**
  - Uses its own slug (`simple_nas_dlna`) and builds locally on Home Assistant directly from the `Dockerfile`

## What Simple NAS does (from upstream)

- **Samba server** (SMB/CIFS) reachable from Windows, macOS and Linux
- **Web interface** inside Home Assistant via Ingress — no extra port, no
  separate login
- **Drives** — mount and unmount external USB disks; mounts survive a reboot
  because they are pinned to stable `/dev/disk/by-id/` paths (plus UUID fallback)
- **Shares, users and groups** with per-share access rules and per-share service toggles (SMB, WebDAV, FTP, DLNA)
- **File manager** — browse, upload, download, copy, move, rename, delete
- **Web sharing** — share links and accounts on a separate, sandboxed site;
  office files open in the browser via Collabora Online
- **External & local backups** — restic / rclone backups with schedule and browser restore, plus local folder-to-folder backup jobs
- **Network discovery** — the NAS shows up in Windows Explorer (WSDD / LLMNR), in
  Nautilus and Dolphin (Avahi/mDNS) and in the macOS Finder
- **Time Machine** — any share can be a backup target for Macs, found
  automatically via Bonjour, with an optional size limit
- **WebDAV & FTP** — shares over HTTP(S) and FTP with the Samba users
- **Settings survive a reinstall** — automatically backed up to
  `/config/.simplenas/auto` (including OneDrive backup jobs) and restored on reinstall
- German and English interface, dark and light theme

Filesystems: ext4, ext3, NTFS, FAT32, exFAT – whatever the Home Assistant OS
kernel supports. XFS is not part of it.
Architectures: `aarch64` (Raspberry Pi 4/5), `amd64`, `armv7`.

## Installation

[![Add to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Falexmuetze%2FNAS_DLNA_HA)

Click the button → the repository is added to Home Assistant → install
**Simple NAS + MiniDLNA** from the store → disable **Protection mode** → Start.

Or by hand:

1. In Home Assistant: **Settings → Apps** (or **Add-ons**) → **Add-on Store**
2. Top right **⋮ → Repositories**
3. Paste this URL and select **Add**:
   ```
   https://github.com/alexmuetze/NAS_DLNA_HA
   ```
4. **Simple NAS + MiniDLNA** appears in the store → **Install** *(built locally on first install)* → disable **Protection mode** → **Start**

## Documentation

- [simple_nas/README.md](./simple_nas/README.md) — full feature list,
  configuration and quick start
- [simple_nas/DOCS.md](./simple_nas/DOCS.md) — the in-depth documentation (including MiniDLNA and OneDrive Backup)
- [simple_nas/CHANGELOG.md](./simple_nas/CHANGELOG.md) — what changed when

## Add-ons in this repository

| Add-on | What it is |
|---|---|
| [Simple NAS + MiniDLNA](./simple_nas) | Samba/WebDAV/FTP shares, MiniDLNA media server, OneDrive pull backups and web UI for drives, users and files |

## Credits & License

Forked from [gregorwolf1973/EasyNas-HASSIO-Addon](https://github.com/gregorwolf1973/EasyNas-HASSIO-Addon).  
MIT — see [LICENSE](./LICENSE).
