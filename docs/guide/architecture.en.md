<p align="center">
  <a href="architecture.ru.md"><kbd>Русский</kbd></a>
  <a href="architecture.en.md"><kbd><strong>English</strong> ✓</kbd></a>
  <a href="architecture.zh-CN.md"><kbd>中文（简体）</kbd></a>
  <a href="architecture.ja.md"><kbd>日本語</kbd></a>
  <a href="architecture.de.md"><kbd>Deutsch</kbd></a>
</p>

<p align="center">
  <a href="../../README.en.md">← README</a> ·
  <a href="features.en.md">Features</a> ·
  <a href="setup.en.md">Setup</a>
</p>

# Architecture and synchronization

## How the shared workflow works

<p align="center">
  <a href="https://donkiton.github.io/rem_card/codemap/codemap.html"><img src="../assets/readme/remcard-workflow.en.svg" width="100%" alt="A doctor, nurse, planned OR and emergency OR share the medical database, settings and backups through one data folder"></a>
</p>

RemCard is a **PySide6** desktop application with a shared data folder. Routine workstation use does not require a separate web server. The application layers are **UI → services → DAO → SQLite**.

### Doctors and nurses in network mode

1. **Saving.** RemCard first records the clinical command in a protected journal on the user’s PC. A background task then applies it to the shared database. The change and a receipt with the command ID are committed together. Only a successful `COMMIT` confirms the save.
2. **Updating another workstation.** Triggers write notifications to `change_log` in the same transaction. `DataUpdateMonitor` detects changes, `SyncCoordinator` invalidates stale data, and the workstation rereads the required snapshot. Cache files are not transferred between computers.
3. **Fast reads.** `ReadCoordinator`, snapshots and local caching speed up display. The initial local replica is created through the SQLite Backup API, then small changes are applied to a separate local candidate. The candidate is checked and atomically replaces the previous copy; exceeding limits or encountering incompatibility triggers a full copy. The replica is read-only. If its version is behind the required version, reads switch to the central database. The central record after `COMMIT` remains the clinical source of truth. After three consecutive replica refresh failures, RemCard logs a warning without displaying it in the patient chart. Routine deferrals while the database is busy do not count.
4. **Responsiveness.** Snapshot loading, network writes, analytics and PDF generation use background tasks. Late results are checked before being applied to the open patient or selected period.
5. **Recovery.** At the next sign-in, RemCard checks unfinished commands against receipts in the shared database. If the reply was lost after a successful save, the receipt prevents a duplicate. See [recovery steps](../exit_recovery.md) (in Russian).

In [ICU emergency mode](../emergency_runbook.md), doctors and nurses work in a separate local database and confirm the transfer of changes. In the [operating room](../operblock-local-first.md), the case is always recorded on the local PC. Releasing the table queues the closed case for background transfer to the shared archive.

### Where the implementation lives

| Directory | Responsibility |
| --- | --- |
| [`ui/`](../../ui/) | Doctor and nurse workspaces, operating rooms, chart sectors, archives, procedures and UI settings. |
| [`services/`](../../services/) | Application operations, calculations, fluid balance, nutrition, read coordination and synchronization. |
| [`services/analytics/`](../../services/analytics/) | Metric registry, selections, cohorts, comparisons, statistics and chart data. |
| [`data/`](../../data/) | DAOs, models, reference catalogs and the separate settings database. |
| [`app/`](../../app/) | Startup and roles, paths, SQLite infrastructure, replicas, backups, emergency modes, logs and updates. |
| [`scripts/`](../../scripts/), [`tests/`](../../tests/) | Build and publication tools, CI, quality checks, automated tests and safety scenarios. |

The detailed [source-of-truth and synchronization contract](../source_of_truth_and_sync_contract.md) defines transaction boundaries, replica freshness and cache rules.

## Interactive architecture map

<p align="center">
  <a href="https://donkiton.github.io/rem_card/codemap/codemap.html"><strong>Open the interactive RemCard map →</strong></a><br>
  <sub>26 main modules · 54 verified connections · 8 end-to-end flows</sub>
</p>

Select a flow to trace an order save, a nurse’s completion record or recovery after a failure. Separate flows show updates on another PC and the transfer of a closed surgical case. The September 23, 2026 baseline includes targeted updates based on version 5.3.2. Click a module to inspect its connections, source files and tests.

The map runs entirely in the browser and sends no data to an external server. Its verifiable source data is in [`codemap.json`](../codemap/codemap.json), with a standalone HTML version in [`codemap.html`](../codemap/codemap.html).
