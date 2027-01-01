# SPDX-License-Identifier: AGPL-3.0-or-later
"""Convert the append-only operational tables to monthly range partitions.

Provisioning-time operation: stop workers + dashboard first (the name swap
takes brief exclusive locks). Idempotent — already-partitioned tables skip.

    uv run python pro/scripts/partition_large_tables.py [--dsn DSN] [--keep-backup]
"""

import argparse
from dataclasses import replace

from docgraph_pro import db, lifecycle
from docgraph_pro.config import Settings


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dsn", default=None, help="Postgres DSN (default: DOCGRAPH_PRO_DSN)")
    ap.add_argument("--keep-backup", action="store_true",
                    help="Keep the original tables as <name>_old instead of dropping")
    args = ap.parse_args()
    settings = Settings.from_env()
    if args.dsn:
        settings = replace(settings, dsn=args.dsn)
    with db.connection(settings) as conn:
        for table, (_ts, indexes) in lifecycle.PARTITIONED.items():
            result = lifecycle.partition_table(
                conn, table, indexes=indexes, keep_backup=args.keep_backup
            )
            print(result)


if __name__ == "__main__":
    main()
