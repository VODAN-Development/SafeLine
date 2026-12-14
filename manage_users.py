"""
Command-line account management. Use it to create the first administrator;
after that, administrators can manage accounts in the app (/admin/users).

Examples (run in the project folder):
    python manage_users.py add admin --roles admin
    python manage_users.py add amina --roles collector --org ORG-01 --name "Amina A."
    python manage_users.py list
    python manage_users.py set-roles amina collector
    python manage_users.py deactivate amina
    python manage_users.py password amina

Passwords are asked for interactively, so they don't end up in your shell history.
"""

import argparse
import getpass
import sys

from hds_mapping import project_settings
from roles import ROLES
from users import UserError, UserStore, users_path


def store():
    return UserStore(users_path(project_settings()))


def ask_password():
    first = getpass.getpass("Password (min. 12 characters): ")
    second = getpass.getpass("Repeat password: ")
    if first != second:
        raise UserError("Passwords do not match.")
    return first


def main(argv=None):
    parser = argparse.ArgumentParser(description="Manage SafeLine user accounts.")
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="Create a user")
    add.add_argument("username")
    add.add_argument("--roles", required=True, help=f"Comma-separated: {', '.join(ROLES)}")
    add.add_argument("--org", default="", help="Organisation ID")
    add.add_argument("--name", default="", help="Full name (optional)")

    sub.add_parser("list", help="List users")

    sr = sub.add_parser("set-roles", help="Replace a user's roles")
    sr.add_argument("username")
    sr.add_argument("roles", help="Comma-separated roles")

    for name in ("activate", "deactivate", "password"):
        p = sub.add_parser(name)
        p.add_argument("username")

    args = parser.parse_args(argv)
    users = store()

    try:
        if args.command == "add":
            roles = [r.strip() for r in args.roles.split(",") if r.strip()]
            users.add(args.username, ask_password(), roles, org_id=args.org, full_name=args.name)
            print(f"Created '{args.username.lower()}' with roles: {', '.join(roles)}")
        elif args.command == "list":
            for u in users.all():
                status = "active" if u["active"] else "inactive"
                print(f"{u['username']:<20} {','.join(u['roles']):<25} {u.get('org_id', ''):<12} {status}")
        elif args.command == "set-roles":
            users.set_roles(args.username, [r.strip() for r in args.roles.split(",") if r.strip()])
            print("Roles updated.")
        elif args.command == "activate":
            users.set_active(args.username, True)
            print("Activated.")
        elif args.command == "deactivate":
            users.set_active(args.username, False)
            print("Deactivated.")
        elif args.command == "password":
            users.set_password(args.username, ask_password())
            print("Password changed.")
    except UserError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
