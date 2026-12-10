"""Lightweight local probe without loading the monitor's HTTP/TLS stack."""
import argparse
from pathlib import Path
import sqlite3
import time


def health_check(state_dir):
    try:
        db = sqlite3.connect(
            'file:' + str(state_dir / 'state.sqlite3') + '?mode=ro',
            uri=True,
            timeout=2,
        )
        try:
            row = db.execute("SELECT value FROM meta WHERE key='last_success'").fetchone()
            oldest = db.execute(
                'SELECT MIN(created_ms) FROM outbox WHERE sent_ms IS NULL'
            ).fetchone()[0]
        finally:
            db.close()
        now_ms = int(time.time() * 1000)
        return bool(
            row and now_ms - int(row[0]) < 180000
            and (oldest is None or now_ms - oldest < 300000)
        )
    except (OSError, sqlite3.Error, ValueError):
        return False


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument(
        '--state-dir', type=Path, default=Path('/var/lib/car-wrap/whale-watch')
    )
    args = parser.parse_args()
    raise SystemExit(0 if health_check(args.state_dir) else 1)
