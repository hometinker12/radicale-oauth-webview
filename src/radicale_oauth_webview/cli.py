"""Admin CLI: radicale-apppass {create,list,revoke,revoke-user,delete-user,prune}."""

import argparse
import sys
from datetime import datetime, timezone
from typing import Optional

from radicale_oauth_webview.store import Store, valid_username


def _ts(value: Optional[int]) -> str:
    if value is None:
        return "-"
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M")


def _shown(text: str) -> str:
    """Text from the database, made safe to print: anything not printable (for example
    controls, which a terminal would act on, bidi and other format characters, and
    private-use characters) and the backslash are shown as Python escapes. Labels can
    hold some of these today, such as a zero-width space, and rows written by earlier
    versions can hold controls, bidi controls or a username with a trailing newline."""
    return "".join(ch if ch.isprintable() and ch != "\\"
                   else ch.encode("unicode_escape").decode("ascii") for ch in text)


def _unknown_user(username: str) -> int:
    # Usernames are stored as signed in, lowercased by default.
    print(f"error: {username} has no app passwords and has never signed in"
          " (check the spelling and case)", file=sys.stderr)
    return 1


def main(argv: Optional[list[str]] = None) -> int:
    # A label the output encoding can't represent (an emoji when output is redirected
    # on Windows, where it is cp1252, or with PYTHONIOENCODING=ascii) is printed as a
    # backslash escape instead of raising. Without this, `create` would store the
    # password and then fail before printing it, and it is shown only once.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")

    parser = argparse.ArgumentParser(prog="radicale-apppass")
    parser.add_argument("--db", help="database path (default: $RADICALE_APPPASS_DB)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("create", help="create an app password")
    p.add_argument("username")
    p.add_argument("label")
    p.add_argument("--expires-days", type=int, metavar="N",
                   help="stop accepting it after N days (default: never)")
    p.add_argument("--read-only", action="store_true",
                   help="let it read but not write (needs Radicale 3.9 or later and"
                        " its rights backend; see README.md)")
    p.add_argument("--keep-case", action="store_true",
                   help="allow uppercase letters in the username; only for"
                        " deployments where Radicale doesn't lowercase logins")

    p = sub.add_parser("list", help="list app passwords")
    p.add_argument("username", nargs="?")
    p.add_argument("--all", action="store_true", help="include revoked")

    p = sub.add_parser("revoke", help="revoke an app password by id")
    p.add_argument("id")

    p = sub.add_parser("revoke-user", help="revoke all of a user's app passwords"
                                           " and sign out their web sessions")
    p.add_argument("username")

    p = sub.add_parser("delete-user", help="delete a former user's app password entries,"
                                           " display settings, hidden calendar"
                                           " choices and web session key")
    p.add_argument("username")
    p.add_argument("--yes", action="store_true",
                   help="delete; without it, only show what would be deleted")

    p = sub.add_parser("prune", help="delete app passwords revoked or expired a while ago")
    p.add_argument("--older-than", type=int, required=True, metavar="DAYS",
                   help="delete rows revoked or expired more than DAYS days ago (at least 1)")

    args = parser.parse_args(argv)
    # Command-line bytes that aren't valid in the filesystem encoding reach us as lone
    # surrogates (surrogateescape on POSIX, usually bytes that aren't UTF-8; an
    # unpaired UTF-16 surrogate on Windows). sqlite3 can't bind those, so a label or id
    # would fail with a traceback, and a listed username matches nothing. Refuse them
    # before opening the store. --db is a path and may keep them: it round-trips.
    for name in ("username", "label", "id"):
        value = getattr(args, name, None)
        if value is not None and any("\ud800" <= ch <= "\udfff" for ch in value):
            enc = sys.getfilesystemencoding()
            print(f"error: the {name} is not valid {enc} text (check the encoding"
                  " of your terminal or script)", file=sys.stderr)
            return 2
    store = Store(args.db)

    if args.cmd == "create":
        # With lc_username = True (the reference config) Radicale lowercases the
        # login before the plugin sees it, so a password stored for "Alice" would
        # never match. Refuse rather than hand out a password that cannot work.
        # Validate first: lower() of an invalid name (a Kelvin sign) is not a hint.
        if not valid_username(args.username):
            print("error: invalid username", file=sys.stderr)
            return 2
        if args.username != args.username.lower() and not args.keep_case:
            print(f"error: {_shown(args.username)} has uppercase letters. Radicale"
                  " lowercases logins when lc_username = True (the reference"
                  f" config), so use {_shown(args.username.lower())}. Pass --keep-case"
                  " only if Radicale doesn't lowercase logins in your"
                  " deployment.", file=sys.stderr)
            return 2
        try:
            entry, password = store.create(args.username, args.label, args.expires_days,
                                           read_only=args.read_only)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(f"id:       {entry.id}")
        print(f"user:     {_shown(entry.username)}")
        print(f"label:    {_shown(entry.label)}")
        print("expires:  never" if entry.expires_at is None
              else f"expires:  {_ts(entry.expires_at)} UTC")
        if entry.read_only:
            print("access:   read-only")
        print(f"password: {password}")
        print("This password is shown only once.")
        if entry.read_only:
            print("Radicale refuses it unless it is 3.9 or later, has [rights] type ="
                  " radicale_oauth_webview.rights and leaves [group] type and [sharing]"
                  " type at none.")
    elif args.cmd == "list":
        for row in store.list(args.username, include_revoked=args.all):
            status = "revoked" if row.revoked_at else "expired" if row.expired else "active"
            print(f"{row.id}  {_shown(row.username):<20} {_shown(row.label):<24}"
                  f" created {_ts(row.created_at)}"
                  f"  last used {_ts(row.last_used_at)}"
                  f"  expires {_ts(row.expires_at)}  {status}"
                  f"{'  ro' if row.read_only else ''}")
    elif args.cmd == "revoke":
        if not store.revoke(args.id):
            print("error: no active app password with that id", file=sys.stderr)
            return 1
        print("revoked")
    elif args.cmd == "revoke-user":
        if not valid_username(args.username):
            print("error: invalid username", file=sys.stderr)
            return 2
        known = (store.list(args.username, include_revoked=True)
                 or store.session_key(args.username) is not None)
        if not known:
            return _unknown_user(args.username)
        # Sessions first: a request that adds an app password checks the key
        # again afterwards and revokes its own password if it changed.
        store.end_sessions(args.username)
        count = store.revoke_all(args.username)
        print(f"revoked {count} app password{'' if count == 1 else 's'};"
              " web sessions signed out")
    elif args.cmd == "delete-user":
        if not valid_username(args.username):
            print("error: invalid username", file=sys.stderr)
            return 2
        counts = store.user_rows(args.username)
        if not any(counts.values()):
            return _unknown_user(args.username)
        if args.yes:
            counts = store.delete_user(args.username)
        print(f"{'deleted' if args.yes else 'would delete'} for {args.username}:")
        print(f"  app password entries: {counts['app_passwords']}")
        print(f"  display settings:     {counts['user_settings']}")
        print(f"  hidden calendars:     {counts['hidden_calendars']}")
        print(f"  web session key:      {counts['web_sessions']}")
        print("Calendars and address books are not deleted: they stay in"
              f" data/collections/collection-root/{args.username}/.")
        if not args.yes:
            print("error: nothing was deleted; add --yes to delete", file=sys.stderr)
            return 2
    elif args.cmd == "prune":
        try:
            count = store.prune_revoked(args.older_than)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(f"removed {count} revoked or expired app password{'' if count == 1 else 's'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
