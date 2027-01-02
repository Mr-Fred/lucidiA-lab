# Lucidia Lab — Daily 5-Minute Ops Runbook

Close the end-to-end `$0.00` operational loop: Desktop Context A runs automatically overnight, you approve 2–3 French-first (`fr-FR`) briefs in 2 minutes into Google Drive `approved_briefs/`, and the 1-click Colab L4 `studio-batch` notebook renders and mirrors finished MP4s + SRTs + manifests back to Drive unattended.

## 1. Canonical Google Drive Layout (`$LUCIDIA_DRIVE`)

```text
MyDrive/LucidiaLab/
├── inbox/
│   ├── gate1_digest.md                 # Morning reading list pushed by Desktop cron
│   ├── archive/gate1_digest_YYYY-MM-DD.md
│   └── nightly_status.json             # OK / FAILED diagnostics + queue counts
├── backlog_briefs/                     # Evergreen briefs (01_...json, 02_...json)
├── approved_briefs/                    # Hot daily render queue (fr-FR launch)
│   └── completed/                      # Auto-archived once APPROVED in batch_manifest.json
├── batch_checkpoints/                  # Persistent crash-resume manifests & Media RAG
└── outputs/YYYY-MM-DD/                 # Broadcast-ready MP4s, SRTs, manifests & audits
```

> **Hard Safety Rule (SQLite & `flock` Locality):** Never store `data/lucidia.db` (SQLite WAL) or lock files (`/tmp/lucidia_context_a_nightly.lock`, `LUCIDIA_GPU_LOCK_PATH=/tmp/lucidia_gpu_vram.lock`) under `/content/drive` or Desktop Google Drive cloud-sync directories. Always keep DBs and locks on local disk and mirror immutable JSON/MD/MP4 artifacts to Drive.

> **Scheduling Window:** Run Desktop `--archive-completed` between Colab batches (not simultaneously with an active Colab run) so `batch_checkpoints/batch_manifest.json` statuses are archived cleanly before the next Colab batch starts.

## 2. Overnight Desktop Scheduler Templates (Zero Third-Party Daemons)

### Option A — Linux `systemd` User Timer (Recommended for Laptops)

`Persistent=true` ensures that if the laptop was asleep at `02:00`, `systemd` catches up automatically on wake. Set `Environment="PATH=..."` so `agy` is reachable under systemd's minimal environment.

`~/.config/systemd/user/lucidia-nightly.service`:

```ini
[Unit]
Description=Lucidia Lab Context A Nightly Curation & Drive Inbox Sync
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=/path/to/lucidiA-lab
Environment="PATH=/usr/local/bin:/usr/bin:/bin:%h/.local/bin"
ExecStart=/path/to/lucidiA-lab/.venv/bin/python scripts/context_a_nightly.py \
  --db data/lucidia.db \
  --drive-root "/path/to/GoogleDrive/MyDrive/LucidiaLab" \
  --sources "" \
  --llm-backend auto \
  --digest-limit 50 \
  --archive-completed \
  --target-queue-size 2
```

`~/.config/systemd/user/lucidia-nightly.timer`:

```ini
[Unit]
Description=Run Lucidia Lab Context A Nightly at 02:00 Local Time

[Timer]
OnCalendar=*-*-* 02:00:00
Persistent=true
RandomizedDelaySec=120

[Install]
WantedBy=timers.target
```

Enable once:

```bash
systemctl --user daemon-reload
systemctl --user enable --now lucidia-nightly.timer
systemctl --user list-timers lucidia-nightly.timer
```

### Option B — Linux / macOS `crontab`

Run `crontab -e` and add:

```cron
PATH=/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin
0 2 * * * cd /path/to/lucidiA-lab && mkdir -p logs && .venv/bin/python scripts/context_a_nightly.py --db data/lucidia.db --drive-root "/path/to/GoogleDrive/MyDrive/LucidiaLab" --sources "" --llm-backend auto --digest-limit 50 --archive-completed --target-queue-size 2 >> logs/context_a_nightly.log 2>&1
```

### Option C — Windows Task Scheduler (Local-Only Overnight Run, Zero Drive Mount)

Use Windows Task Scheduler when Google Drive for Desktop is **not** mounted locally. `scripts\register_windows_nightly_task.ps1` registers a daily `02:00` task with `-StartWhenAvailable` (the Windows `Persistent=true` catch-up-on-wake equivalent) and `-MultipleInstances IgnoreNew`. It invokes `scripts\run_windows_nightly.ps1`, which prepends `%LOCALAPPDATA%\agy\bin` to `PATH`, runs `scripts\context_a_nightly.py` with `--llm-backend auto --batch-size 2 --digest-limit 50`, and writes `data\digests\gate1_digest.md`, `data\digests\nightly_status.json`, and `logs\context_a_nightly.log` while keeping `data\lucidia.db` and `%TEMP%\lucidia_context_a_nightly.lock` strictly on local disk.

Preview and register the task once in PowerShell:

```powershell
# 1. Dry-run verification of schedule, working directory, and arguments
powershell -ExecutionPolicy Bypass -File scripts\register_windows_nightly_task.ps1 -DryRun

# 2. Register daily 02:00 task (-StartWhenAvailable, -MultipleInstances IgnoreNew)
powershell -ExecutionPolicy Bypass -File scripts\register_windows_nightly_task.ps1 -At 02:00
```

Export approved French-first (`fr-FR`) briefs locally in PowerShell before syncing to Drive:

```powershell
# Hot daily queue -> data\briefs\approved
.\.venv\Scripts\python.exe lucidia_tool.py approve <ITEM_ID> `
  --briefs-dir data\briefs\approved `
  --locales fr-FR `
  --format DUAL_FUNNEL `
  --archetype auto

# Evergreen backlog queue -> data\briefs\backlog
.\.venv\Scripts\python.exe lucidia_tool.py approve <ITEM_ID> `
  --briefs-dir data\briefs\backlog `
  --locales fr-FR `
  --format DUAL_FUNNEL `
  --archetype auto
```

### Option D — Morning Antigravity Automation (`gdrive` Plugin Sync, Persistent Conversation ID)

Pair Option C's local overnight run with a **Morning Antigravity Automation** bound to a persistent conversation ID so Drive sync and Gate 1 approval happen inside one recurring thread with zero Drive desktop mount. Configure the automation with your Drive folder IDs via placeholder bindings only (never commit real personal Drive IDs or email addresses to the repo):

- `<INBOX_FOLDER_ID>` -> `MyDrive/LucidiaLab/inbox/`
- `<ARCHIVE_FOLDER_ID>` -> `MyDrive/LucidiaLab/inbox/archive/`
- `<APPROVED_FOLDER_ID>` -> `MyDrive/LucidiaLab/approved_briefs/`
- `<COMPLETED_FOLDER_ID>` -> `MyDrive/LucidiaLab/approved_briefs/completed/`
- `<BACKLOG_FOLDER_ID>` -> `MyDrive/LucidiaLab/backlog_briefs/`
- `<CHECKPOINTS_FOLDER_ID>` -> `MyDrive/LucidiaLab/batch_checkpoints/`

Each morning, the automation uses the `gdrive` plugin (`readonly download/ls`, `mutate update/upload/mv`) to run four steps:

1. **Check local nightly health:** Read `data\digests\nightly_status.json` and `data\digests\gate1_digest.md`; if missing or stale for today's UTC date, execute `scripts\run_windows_nightly.ps1` locally as fallback.
2. **Housekeep Drive render queues:** Download `batch_checkpoints/batch_manifest.json` from `<CHECKPOINTS_FOLDER_ID>` (only acting when `dry_run=false`), move every brief whose sibling jobs are all `APPROVED` with matching SHA-256 from `<APPROVED_FOLDER_ID>` (`approved_briefs/`) to `<COMPLETED_FOLDER_ID>` (`approved_briefs/completed/`), and drip sorted `backlog_briefs/` entries from `<BACKLOG_FOLDER_ID>` into `<APPROVED_FOLDER_ID>` up to target queue size `2`.
3. **Sync morning digest & status to Drive `inbox/`:** Update/upload `gate1_digest.md` and `nightly_status.json` into `<INBOX_FOLDER_ID>`, and archive a UTC-dated snapshot `gate1_digest_YYYY-MM-DD.md` into `<ARCHIVE_FOLDER_ID>`.
4. **Present the 2-minute French-first (`fr-FR`) reading list:** Post the concise digest summary in the same persistent conversation; replying with selected item IDs runs `lucidia_tool.py approve` (`--locales fr-FR --format DUAL_FUNNEL --archetype auto`) and uploads the exported JSON briefs to Drive `approved_briefs/` (`<APPROVED_FOLDER_ID>`) or `backlog_briefs/` (`<BACKLOG_FOLDER_ID>`).

## 3. Morning 2-Minute French-First (`fr-FR`) Approval Cheat Sheet

Keep `lucidia_tool.py approve` backward-compatible while targeting French-only (`fr-FR`) for initial launch (flip to `--locales fr-FR,en-US` whenever ready for bilingual fan-out):

```bash
export LUCIDIA_DRIVE="/path/to/GoogleDrive/MyDrive/LucidiaLab"

# 1. Read the morning digest (2-minute scan)
#    Open: $LUCIDIA_DRIVE/inbox/gate1_digest.md
#    Check status: $LUCIDIA_DRIVE/inbox/nightly_status.json

# 2. Approve fresh timely picks straight into the hot daily queue (French-only launch)
.venv/bin/python lucidia_tool.py approve <ITEM_ID> \
  --briefs-dir "$LUCIDIA_DRIVE/approved_briefs" \
  --locales fr-FR \
  --format DUAL_FUNNEL \
  --archetype auto

# 3. Seed timeless/evergreen articles into the backlog queue (auto-dripped on quiet days)
.venv/bin/python lucidia_tool.py approve <ITEM_ID> \
  --briefs-dir "$LUCIDIA_DRIVE/backlog_briefs" \
  --locales fr-FR \
  --format DUAL_FUNNEL \
  --archetype auto
```

Prefix evergreen filenames in `backlog_briefs/` (`01_...json`, `02_...json`) for deterministic promotion order.

## 4. 1-Click Colab L4 Batch Render

1. Open `notebooks/colab_studio_batch_runner.ipynb` on Google Colab with an **L4 GPU** runtime.
2. Click **Runtime -> Run all** (zero manual prompts or edits required).
3. Collect broadcast-ready French MP4s, SRTs, `batch_manifest.json`, and `concurrency_audit.json` in `$LUCIDIA_DRIVE/outputs/YYYY-MM-DD/`.
4. The next overnight Desktop run (`--archive-completed`) automatically moves every `APPROVED` brief into `approved_briefs/completed/`.
