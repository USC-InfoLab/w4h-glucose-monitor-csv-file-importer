# AGENTS.md — w4h-glucose-monitor-csv-file-importer

Importer module for **user-supplied glucose-monitor CSV and .txt files** (notebook + CLI + tests). Recognizes Dexcom Clarity and FreeStyle Libre headers, plus a generic glucose table (a time column and a numeric column named for glucose). Searches subfolders (in-app folder drops keep their layout); files with the same column layout load into one table, with the subject from each file's folder or name (never the sensor Serial Number in that case; a single Libre file still uses it). The header is found past wide LibreView/Clarity report lines (e.g. Libre Pro exports put it on line 3). Libre `.txt` uses the same mapping as the CSV; when both are present they share one table (duplicate historic rows are skipped). No bundled Kaggle download. The notebook picks files with a chooser. In-app **Run** / `./run.sh` calls the CLI and loads the synthetic fixtures declared in `contribution.yaml`.

Kaggle references (do not copy those files into git):

- https://www.kaggle.com/datasets/mauddib/dexcom-sensor-data
- https://www.kaggle.com/datasets/reneelinmedical/glucose-readings-from-cgm

- API key via `W4H_API_KEY` in local `.env` only — never in git.
- Do not add direct Postgres / `to_sql` paths; use the W4H API (`POST /datasets/:id/import/csv-batch`).
- The module owns its mapping logic (`profile.py`, `mapping.py`, `reconcile.py`, `catalog.py`, `shapes.py`). Do not call any W4H API route except `csv-batch` and `GET /datasets` (notebook picker).
- Clarity columns with spaces or units are renamed to SQL identifiers. `columns[].source` keeps the original header.
- Clarity import keeps `Event Type == EGV` only. Libre import keeps rows that have a historic or scan glucose cell.
- A Clarity file with no subject column gets `subject_id` from the parent folder (or the file stem). Libre uses `Serial Number`.
- Every `csv-batch` payload sends `table_prefix: "glucose"` (`config.TABLE_PREFIX`) — do not drop it.
- Progress: keep printing `@@PROGRESS@@ {json}` lines (contribution-runner.js parses them).
- Tests: `pytest tests/ -q -m "not integration"`. `contribution.yaml` is the test contract. `-m integration` tests need a running w4h-api.
