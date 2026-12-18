# Disaster recovery — rebuilding Oliver on a new Mac

The goal: from a dead machine to a running Oliver in ~30 minutes. Everything below assumes the
worst case — the old Mac is gone and all you have is GitHub, the AWS backup and your password manager.

## What survives a dead Mac

| Thing | Where it lives |
|---|---|
| All code, site templates, docs | GitHub `jthingelstad/rwbookclub.com` (`main`) |
| **The club record + Oliver's memory** (`oliver.db`) | Otto's nightly critical-state backup in S3 (projects-sysadmin `config/critical-state.toml`, label `oliver-operational`; restore per projects-sysadmin `docs/RESTORE.md`). The weekly iCloud copy is off since 2026-12-18. |
| Secrets (`.env` values) | Your password manager (names listed in `.env.example`) |
| The public site | Already live on GitHub Pages (`gh-pages`) — it keeps serving while you rebuild |
| Corpus, covers, author images | Regenerated from the DB (`corpus_gen`, `enrich`) — nothing to restore |

## Steps

1. **Clone + Python env**
   ```bash
   git clone https://github.com/jthingelstad/rwbookclub.com.git ~/Projects/rwbookclub.com
   cd ~/Projects/rwbookclub.com
   uv sync --locked
   npm ci
   ```
2. **Secrets** — copy `.env.example` to `.env`, fill values from the password manager
   (Discord tokens/IDs, `ANTHROPIC_API_KEY`, `FASTMAIL_JMAP_TOKEN`, `WEBAPP_SECRET`).
3. **Restore the database** from the newest critical-state bundle in S3 (projects-sysadmin
   `docs/RESTORE.md`, "Catastrophic host loss"): put its `oliver-operational` database at
   `agent/oliver.db`, then check it:
   ```bash
   uv run --locked python -c "import sqlite3; print(sqlite3.connect('agent/oliver.db').execute('PRAGMA integrity_check').fetchone())"
   ```
4. **Regenerate derived state** — corpus + covers/portraits:
   ```bash
   uv run --locked python -m agent.corpus_gen
   uv run --locked python -m agent.enrich --books --authors   # refetches missing images (network)
   ```
5. **launchd** — the plist is in the repo:
   ```bash
   cp agent/ops/com.rwbookclub.oliver.plist ~/Library/LaunchAgents/
   # Edit paths inside if the username/checkout path differs, then:
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.rwbookclub.oliver.plist
   ```

6. **AGENT-TEAM objective owners** — after Codex and `gh` are authenticated on the restored Mac:

   ```bash
   AGENT-TEAM/scripts/setup-labels.sh
   AGENT-TEAM/scripts/queue-audit.sh
   ```

   `AGENT-TEAM/automations.toml` records the three objective definitions and their paused state.
   Do not reactivate them merely because a machine was restored, and do not reinstall the retired
   dispatcher. Restore an objective activity only after Jamie intentionally enables it.
   Verify: `tail -f agent/logs/oliver.log` → "Oliver connected as RWBC - Oliver".
7. **Tailscale Funnel** (member web app) — install Tailscale, sign in, then the one-time bits:
   the tailnet ACL must grant the `funnel` nodeAttr, and HTTPS certs must be enabled
   (Tailscale admin console). Then `tailscale funnel <WEBAPP_PORT>` per the value in `.env`.
   The webapp works on localhost without this; only remote member access needs Funnel.
8. **GitHub auth for publish + releases** — `gh auth login`; confirm `git push` works
   (Oliver deploys the site by pushing `gh-pages` and cuts releases via `gh`).
9. **Smoke** — in Discord: `/oliver ping`, `/oliver admin status` (expect the current release
   name), and ask Oliver something in #ask-oliver. The next Otto Ops morning digest
   (06:30) should show an Oliver section with no problems.

## What you lose in the worst case

Recovery reaches the last successful nightly backup. With backups running normally, up to
a day of club-record changes and Oliver's conversational state can be lost; a failed or
missed backup can extend that window.

## Ongoing safety (already automated)

- **Nightly**: Otto's critical-state backup (projects-sysadmin, 04:30) copies `oliver.db` to S3. The weekly gzipped snapshot to iCloud (`agent/backup.py`) is off by default since 2026-12-18; `OLIVER_OFFSITE_BACKUP_ENABLED=1` turns it back on.
- **Daily**: the Otto Ops morning digest reads `python -m agent.health --json` and flags a stale backup, warnings, stuck outbox deliveries and overdue or failing scheduler jobs; `check-services-running` catches a stopped Oliver within 30 minutes.
- **On failure**: backup/enrichment problems post warnings to #oliver-log.
