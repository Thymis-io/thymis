"""Out-of-process database maintenance for the Thymis controller.

`VACUUM` rewrites the entire database file and holds the SQLite write lock for
the whole time. On a multi-GB database that is minutes, and every other user of
the connection pool (API requests, the log ingest) queues behind it — so it must
never run inside the controller process, neither at startup nor from the
periodic cleanup loop.

Run it while the controller is stopped, or on a quiet instance:

    systemctl stop thymis-controller
    python -m thymis_controller.maintenance vacuum
    systemctl start thymis-controller
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy.orm import Session
from thymis_controller.database.connection import (
    compact_database,
    create_sqlalchemy_engine,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="thymis_controller.maintenance")
    parser.add_argument(
        "command",
        choices=["vacuum"],
        help="vacuum: VACUUM the database and truncate the WAL",
    )
    args = parser.parse_args(argv)

    if args.command == "vacuum":
        with Session(create_sqlalchemy_engine()) as session:
            compact_database(session)

    return 0


if __name__ == "__main__":
    sys.exit(main())
