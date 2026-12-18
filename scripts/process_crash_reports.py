from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from _local_rem_card_bootstrap import bootstrap_local_rem_card  # noqa: E402


bootstrap_local_rem_card()

from rem_card.services.storage_maintenance import StorageMaintenanceService  # noqa: E402


def process_crash_reports(
    data_root: str | os.PathLike[str],
    *,
    now: datetime | None = None,
    retention_days: int | None = None,
) -> dict[str, Any]:
    return StorageMaintenanceService(data_root).run_crashes(now=now, retention_days=retention_days)


def _data_root_from_config(path: Path) -> str:
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw = payload.get("baza_dir") or payload.get("path")
    if not raw:
        raise ValueError(f"В {path} не указан путь к папке данных.")
    return str(raw)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Обработать структурированные crash-отчёты RemCard.")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--data-root", help="Точный путь к выбранной папке данных RemCard.")
    target.add_argument("--config", help="Путь к remcard_data_path.json установленной программы.")
    parser.add_argument("--retention-days", type=int, default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.data_root:
        data_root = args.data_root
    elif args.config:
        data_root = _data_root_from_config(Path(args.config))
    else:
        from rem_card.app.runtime_paths import resolve_baza_dir

        data_root = resolve_baza_dir()
    result = process_crash_reports(data_root, retention_days=args.retention_days)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get("errors") else 0


if __name__ == "__main__":
    raise SystemExit(main())
