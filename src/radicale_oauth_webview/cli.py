"""Admin CLI: radicale-apppass {create,list,revoke}."""

import argparse
import sys
from datetime import datetime, timezone
from typing import Optional

from radicale_oauth_webview.store import Store


def _ts(value: Optional[int]) -> str:
    if value is None:
        return "-"
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="radicale-apppass")
    parser.add_argument("--db", help="database path (default: $RADICALE_APPPASS_DB)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("create", help="create an app password")
    p.add_argument("username")
    p.add_argument("label")

    p = sub.add_parser("list", help="list app passwords")
    p.add_argument("username", nargs="?")
    p.add_argument("--all", action="store_true", help="include revoked")

    p = sub.add_parser("revoke", help="revoke an app password by id")
    p.add_argument("id")

    args = parser.parse_args(argv)
    store = Store(args.db)

    if args.cmd == "create":
        try:
            entry, password = store.create(args.username, args.label)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(f"id:       {entry.id}")
        print(f"user:     {entry.username}")
        print(f"label:    {entry.label}")
        print(f"password: {password}")
        print("This password is shown only once.")
    elif args.cmd == "list":
        for e in store.list(args.username, include_revoked=args.all):
            status = "revoked" if e.revoked_at else "active"
            print(f"{e.id}  {e.username:<20} {e.label:<24} created {_ts(e.created_at)}"
                  f"  last used {_ts(e.last_used_at)}  {status}")
    elif args.cmd == "revoke":
        if not store.revoke(args.id):
            print("error: no active app password with that id", file=sys.stderr)
            return 1
        print("revoked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
