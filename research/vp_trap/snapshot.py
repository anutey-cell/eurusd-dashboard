"""Save a reproducible paper input snapshot using two public read-only sources."""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

ARCHIVE = "user1-2-3-4/oanda-data-collector"
ALERTS = "https://xauusd-anwar.duckdns.org/api/v1/vp-trap/signals?limit=200"


def snapshot(destination, revision, recorded_step):
    if destination.exists():
        raise FileExistsError(f"Choose a new snapshot directory: {destination}")
    if revision is None:
        with urlopen(f"https://api.github.com/repos/{ARCHIVE}/commits/main", timeout=30) as response:
            revision = json.load(response)["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Expected a complete Git commit SHA")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staging = Path(tmp) / "snapshot"
        staging.mkdir()
        counts = {}
        for tf in dict.fromkeys(("M15", "H1", "H4", "D1", recorded_step)):
            suffix = "D" if tf == "D1" else tf
            url = f"https://raw.githubusercontent.com/{ARCHIVE}/{revision}/data/metals/XAUUSD_{suffix}.csv"
            with urlopen(url, timeout=60) as response, (staging / f"{tf}.csv").open("w", newline="") as out:
                rows = csv.DictReader(io.TextIOWrapper(response, encoding="utf-8-sig"))
                writer = csv.DictWriter(out, fieldnames=["datetime", "symbol", "open", "high", "low", "close", "volume"])
                writer.writeheader()
                count = 0
                for row in rows:
                    writer.writerow({**row, "symbol": "OANDA:XAUUSD"})
                    count += 1
                if not count:
                    raise ValueError(f"Empty candle archive for {tf}")
                counts[tf] = count
        with urlopen(ALERTS, timeout=30) as response:
            alerts = json.load(response)
        rows = alerts["data"]["signals"]
        (staging / "alerts.json").write_text(json.dumps(alerts))
        metadata = {"archive_revision": revision, "retrieved_at": datetime.now(timezone.utc).isoformat(),
                    "bar_counts": counts, "logged_alerts": len(rows),
                    "alert_feed_at_200_row_cap": len(rows) == 200}
        (staging / "source.json").write_text(json.dumps(metadata, indent=2))
        staging.rename(destination)
    return metadata


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--revision", help="Immutable archive commit. Defaults to the current archive head.")
    parser.add_argument("--recorded-step", choices=("M1", "M5", "M15"), default="M1")
    args = parser.parse_args()
    print(json.dumps(snapshot(args.destination, args.revision, args.recorded_step)))
