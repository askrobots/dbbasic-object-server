"""Shell management for DBBASIC identity, in the spirit of Django manage.py.

This CLI operates directly on the runtime data directory, so an operator on
the VM can bootstrap the first admin user and manage accounts, users, and
passwords over SSH without HTTP access or tokens. Passwords are prompted
without echo (or read from stdin for scripting) and are never printed.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

import object_credentials
import object_data_dir_fs
import object_identity

DATA_DIR_ENV = "DBBASIC_DATA_DIR"
ADMIN_ROLE = "admin"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Manage DBBASIC identity accounts, users, and passwords from the shell."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help=f"runtime data directory (default: ${DATA_DIR_ENV} or ./data)",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    create_account = subcommands.add_parser("create-account", help="create an account")
    create_account.add_argument("--account-id", required=True)
    create_account.add_argument("--name", default="")

    disable_account = subcommands.add_parser(
        "disable-account",
        help="disable an account: its users are refused and their sessions end; API keys are kept",
    )
    disable_account.add_argument("--account-id", required=True)

    enable_account = subcommands.add_parser(
        "enable-account", help="re-enable an account: its users sign in again, its API keys work again"
    )
    enable_account.add_argument("--account-id", required=True)

    set_subscriptions = subcommands.add_parser(
        "set-account-subscriptions",
        help="replace an account's subscriptions (billing); applies on its users' next request, nobody is signed out",
    )
    set_subscriptions.add_argument("--account-id", required=True)
    set_subscriptions.add_argument(
        "--subscriptions",
        required=True,
        help='comma-separated names, the whole list ("" removes them all)',
    )

    create_user = subcommands.add_parser("create-user", help="create a user")
    create_user.add_argument("--user-id", required=True)
    create_user.add_argument("--email")
    create_user.add_argument("--display-name")
    create_user.add_argument("--account-id")
    create_user.add_argument("--roles", help="comma-separated roles")
    create_user.add_argument(
        "--identity-source",
        help="link this user to an identity source by name (e.g. http_verify) so that "
        "source's identity for the same user id is accepted as this user",
    )

    set_identity_source = subcommands.add_parser(
        "set-identity-source",
        help="link a user to an identity source (or --unlink); unlinked users refuse "
        "remote identities naming their id",
    )
    set_identity_source.add_argument("--user-id", required=True)
    link = set_identity_source.add_mutually_exclusive_group(required=True)
    link.add_argument("--source", help="identity source name, e.g. http_verify")
    link.add_argument("--unlink", action="store_true")

    create_superuser = subcommands.add_parser(
        "create-superuser",
        help="create an admin-role user and prompt for its password",
    )
    create_superuser.add_argument("--user-id", required=True)
    create_superuser.add_argument("--email")
    create_superuser.add_argument("--display-name")
    create_superuser.add_argument("--account-id")
    create_superuser.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the password from stdin instead of prompting",
    )

    set_password = subcommands.add_parser("set-password", help="set or replace a user password; ends their sessions, keeps API keys")
    set_password.add_argument("--user-id", required=True)
    set_password.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the password from stdin instead of prompting",
    )

    remove_password = subcommands.add_parser("remove-password", help="remove a user password; ends their sessions, keeps API keys")
    remove_password.add_argument("--user-id", required=True)

    clear_leftovers = subcommands.add_parser(
        "clear-leftovers",
        help="for a user id with no user: remove its password, end its sessions, delete its API keys",
    )
    clear_leftovers.add_argument("--user-id", required=True)

    list_accounts = subcommands.add_parser("list-accounts", help="list accounts")
    list_accounts.add_argument("--json", action="store_true")

    list_users = subcommands.add_parser("list-users", help="list users")
    list_users.add_argument("--account-id")
    list_users.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    base_dir = _base_dir(args.data_dir)
    if not args.command.startswith("list-"):
        refused = object_data_dir_fs.cli_guard(base_dir)
        if refused is not None:
            return refused

    try:
        if args.command == "create-account":
            account = object_identity.create_account(
                {"account_id": args.account_id, "name": args.name},
                base_dir=base_dir,
            )
            print(f"Created account {account['account_id']}")
            return 0

        if args.command in {"disable-account", "enable-account"}:
            disable = args.command == "disable-account"
            result = object_identity.set_account_status(
                args.account_id,
                object_identity.DISABLED_STATUS if disable else object_identity.ACTIVE_STATUS,
                base_dir=base_dir,
            )
            account_id = result["account"]["account_id"]
            print(
                f"Disabled account {account_id}; {result['sessions_revoked']} session(s) "
                "signed out (API keys kept, refused while disabled)"
                if disable
                else f"Enabled account {account_id}; its users can sign in and its API keys work again"
            )
            return 0

        if args.command == "set-account-subscriptions":
            result = object_identity.set_account_subscriptions(
                args.account_id,
                _split_roles(args.subscriptions),
                actor=_cli_actor(),
                actor_method="cli",
                base_dir=base_dir,
            )
            before = ",".join(result["before"]) or "(none)"
            after = ",".join(result["after"]) or "(none)"
            print(
                f"Account {result['account']['account_id']} subscriptions: {before} -> {after}"
                if result["changed"]
                else f"Account {result['account']['account_id']} subscriptions unchanged: {after}"
            )
            return 0

        if args.command == "create-user":
            user = object_identity.create_user(
                _user_payload(args, roles=_split_roles(args.roles)),
                base_dir=base_dir,
            )
            print(f"Created user {user['user_id']}")
            return 0

        if args.command == "set-identity-source":
            user = object_identity.set_user_identity_source(
                args.user_id, None if args.unlink else args.source, base_dir=base_dir
            )
            print(
                f"User {user['user_id']} linked to identity source {user['identity_source']}"
                if user["identity_source"]
                else f"User {user['user_id']} is not linked to any identity source"
            )
            return 0

        if args.command == "create-superuser":
            password = _read_password(password_stdin=args.password_stdin)
            user = _create_superuser(_user_payload(args, roles=[ADMIN_ROLE]), password, base_dir)
            print(f"Created superuser {user['user_id']} with role {ADMIN_ROLE} and password set")
            return 0

        if args.command == "set-password":
            object_identity.get_user(args.user_id, base_dir=base_dir)
            password = _read_password(password_stdin=args.password_stdin)
            result = object_credentials.set_password(args.user_id, password, base_dir=base_dir)
            print(
                f"Password {result['operation']} for user {result['user_id']}; "
                f"{result['sessions_revoked']} session(s) signed out (API keys unchanged)"
            )
            return 0

        if args.command == "remove-password":
            try:
                object_identity.get_user(args.user_id, base_dir=base_dir)
            except LookupError:
                # a password left under an id with no user (create-user refuses to hand it on): let it go
                if not object_credentials.has_password(args.user_id, base_dir=base_dir):
                    raise
                object_credentials.remove_password(args.user_id, base_dir=base_dir)
                print(f"Removed the password left under user id {args.user_id}, which has no user")
                return 0
            removed = object_credentials.remove_password(args.user_id, base_dir=base_dir)
            print(
                f"Password removed for user {args.user_id}; their sessions were signed out (API keys unchanged)"
                if removed
                else f"User {args.user_id} had no password"
            )
            return 0

        if args.command == "clear-leftovers":
            # what create-user refuses to hand on to a new user under this id
            removed = object_identity.clear_leftover_credentials(args.user_id, base_dir=base_dir)
            print(
                f"Cleared what was left under user id {args.user_id}, which has no user: password "
                f"{'removed' if removed['password'] else 'none'}, {removed['sessions']} session(s) signed out, "
                f"{removed['api_keys']} API key(s) deleted"
            )
            return 0

        if args.command == "list-accounts":
            accounts = object_identity.list_accounts(base_dir=base_dir)
            if args.json:
                print(json.dumps(accounts, indent=2))
            else:
                for account in accounts:
                    print(f"{account['account_id']}\t{account['status']}\t{account['name']}")
                print(f"{len(accounts)} account(s)")
            return 0

        if args.command == "list-users":
            users = object_identity.list_users(account_id=args.account_id, base_dir=base_dir)
            if args.json:
                print(json.dumps(users, indent=2))
            else:
                for user in users:
                    roles = ",".join(user["roles"])
                    has_password = object_credentials.has_password(
                        user["user_id"], base_dir=base_dir
                    )
                    password_state = "password" if has_password else "no-password"
                    print(
                        f"{user['user_id']}\t{user['status']}\t{user['email'] or '-'}"
                        f"\t{roles or '-'}\t{password_state}"
                    )
                print(f"{len(users)} user(s)")
            return 0
    except (
        ValueError,
        LookupError,
        object_credentials.SessionRevocationError,
        object_identity.AccountSessionsNotEndedError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    parser.error(f"Unknown command: {args.command}")
    return 2


def _create_superuser(payload: dict[str, object], password: str, base_dir: Path) -> dict[str, object]:
    """Create an admin with this password, or nothing.

    The password used to be set after the admin was made, so a failure there
    (a bad password, an unwritable credentials file) left an admin with no
    password. Now, as in first-time setup: refuse an id that is taken, write
    the password (which replaces any left under the id by a removed user, and
    ends sessions left under it), then create the user, and take the password
    back if anything after the write fails."""
    user_id = str(payload["user_id"])
    object_credentials.hash_password(password)   # a password that won't do is refused before anything is written
    try:
        object_identity.get_user(user_id, base_dir=base_dir)
    except LookupError:
        pass
    else:
        raise object_identity.InvalidIdentityPayloadError(f"User already exists: {user_id}")
    try:
        object_credentials.set_password(user_id, password, base_dir=base_dir)
        return object_identity.create_user(
            payload, base_dir=base_dir, leftover_password=object_identity.LEFTOVER_PASSWORD_KEEP)
    except BaseException:
        try:
            object_credentials.remove_password(user_id, base_dir=base_dir)
        except object_credentials.SessionRevocationError:
            pass   # the row is deleted before sessions are ended; no user was made to hold a session
        raise


def _base_dir(data_dir: Path | None) -> Path:
    if data_dir is not None:
        return data_dir
    return Path(os.environ.get(DATA_DIR_ENV, "data"))


def _user_payload(args: argparse.Namespace, *, roles: list[str]) -> dict[str, object]:
    payload: dict[str, object] = {"user_id": args.user_id, "roles": roles}
    if args.email:
        payload["email"] = args.email
    if args.display_name:
        payload["display_name"] = args.display_name
    if args.account_id:
        payload["account_id"] = args.account_id
    if getattr(args, "identity_source", None):
        payload["identity_source"] = args.identity_source
    return payload


def _cli_actor() -> str:
    """Who ran the command, for the ops line: the OS user, or just "cli"."""
    try:
        user = getpass.getuser()
    except (OSError, KeyError, ImportError):
        user = ""
    return f"cli:{user}" if user else "cli"


def _split_roles(value: str | None) -> list[str]:
    if not value:
        return []
    return [role.strip() for role in value.split(",") if role.strip()]


def _read_password(*, password_stdin: bool) -> str:
    if password_stdin:
        password = sys.stdin.readline().rstrip("\n")
        if not password:
            raise ValueError("password on stdin is empty")
        return password

    password = getpass.getpass("Password: ")
    confirmation = getpass.getpass("Password (again): ")
    if password != confirmation:
        raise ValueError("passwords do not match")
    return password


if __name__ == "__main__":
    raise SystemExit(main())
