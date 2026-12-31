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
