"""iotrace-users: manage local dashboard accounts.

    iotrace-users list
    iotrace-users add alice --admin            # asks for the password twice
    iotrace-users add bob --generate           # prints a random password once
    iotrace-users passwd alice
    iotrace-users role bob admin
    iotrace-users del bob

The file comes from --file, else IOTRACE_USERS_FILE / users_file in the config.
Changes apply immediately; deleting a user or changing a password ends their sessions.
"""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
import sys
import time

from .auth import UserStore
from .config import load_settings


def _password(a) -> str:
    if a.generate or a.generate_to:
        pw = secrets.token_urlsafe(15)
        if a.generate_to:
            fd = os.open(a.generate_to, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(pw + "\n")
            print(f"password written to {a.generate_to} (readable only by its owner)")
        else:
            print(f"generated password for {a.name}: {pw}")
            print("It is not stored anywhere in plain text; give it to the user now.")
        return pw
    if a.password_stdin:
        return sys.stdin.readline().rstrip("\n")
    pw = getpass.getpass(f"New password for {a.name}: ")
    if pw != getpass.getpass("Repeat it: "):
        sys.exit("passwords do not match")
    return pw


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="iotrace-users", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file", help="users file (default: from IOTRACE_USERS_FILE / config)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list accounts")
    for name, helptext in (("add", "create an account"), ("passwd", "set a new password")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("name")
        if name == "add":
            p.add_argument("--admin", action="store_true", help="give admin rights")
        g = p.add_mutually_exclusive_group()
        g.add_argument("--generate", action="store_true", help="generate a random password and print it")
        g.add_argument("--generate-to", metavar="FILE", help="generate one and write it to FILE (mode 600)")
        g.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    p = sub.add_parser("role", help="change role")
    p.add_argument("name")
    p.add_argument("role", choices=["admin", "user"])
    p = sub.add_parser("del", help="delete an account")
    p.add_argument("name")
    a = ap.parse_args(argv)

    path = a.file or load_settings().users_file
    users = UserStore(path)
    try:
        if a.cmd == "list":
            rows = users.all()
            if not rows:
                print(f"no accounts in {path}")
            for n, r in sorted(rows.items()):
                created = time.strftime("%Y-%m-%d", time.localtime(r.get("created", 0)))
                print(f"{n:<24} {r.get('role', 'user'):<6} created {created}")
        elif a.cmd == "add":
            if users.get(a.name):
                sys.exit(f"{a.name} already exists (use passwd or role)")
            users.set(a.name, _password(a), "admin" if a.admin else "user")
            print(f"added {a.name} ({'admin' if a.admin else 'user'}) to {path}")
        elif a.cmd == "passwd":
            if not users.get(a.name):
                sys.exit(f"no such user {a.name}")
            users.set(a.name, _password(a))
            print(f"password changed for {a.name}; their existing sessions are signed out")
        elif a.cmd == "role":
            if not users.get(a.name):
                sys.exit(f"no such user {a.name}")
            users.set(a.name, role=a.role)
            print(f"{a.name} is now {a.role}")
        elif a.cmd == "del":
            if not users.delete(a.name):
                sys.exit(f"no such user {a.name}")
            print(f"deleted {a.name}; their sessions are signed out")
    except (ValueError, PermissionError) as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
