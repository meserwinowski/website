import argparse
import sqlite3
from pathlib import Path

from .owner import OwnerError, rotate_key, set_password, shared_password_app
from .registry import RegistryError, load_registry
from .state import StateError, backup_state, initialize_state, revoke_sessions


def main():
    parser = argparse.ArgumentParser(description="Manage access gateway configuration, credentials and local state.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate-registry", help="Validate a JSON registry without applying it").add_argument(
        "path", type=Path
    )
    commands.add_parser("init-state", help="Initialize a SQLite database in an existing private directory").add_argument(
        "path", type=Path
    )
    for command, help_text in (
        ("set-password", "Set an app's shared password"),
        ("rotate-key", "Replace an app's session signing key"),
        ("revoke-sessions", "Immediately revoke an app's issued sessions"),
    ):
        subcommand = commands.add_parser(command, help=help_text)
        subcommand.add_argument("--registry", type=Path, required=True)
        if command == "revoke-sessions":
            subcommand.add_argument("--state", type=Path, required=True)
        else:
            subcommand.add_argument("--secrets-dir", type=Path, required=True)
        if command == "set-password":
            subcommand.add_argument("--password-stdin", action="store_true", help="Read one password line from stdin")
        subcommand.add_argument("app_id", metavar="APP_ID")
    backup = commands.add_parser("backup-state", help="Make an online SQLite backup without overwriting a file")
    backup.add_argument("--state", type=Path, required=True)
    backup.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "validate-registry":
            registry = load_registry(args.path)
            enabled = sum(app.enabled for app in registry.apps.values())
            print(f"Registry valid: {len(registry.apps)} app(s), {enabled} enabled. No routes applied.")
        elif args.command == "init-state":
            initialize_state(args.path)
            print("State database ready.")
        elif args.command == "set-password":
            set_password(args.registry, args.secrets_dir, args.app_id, password_stdin=args.password_stdin)
            print("Password updated. Restart/reload the running gateway to pick up the new password.")
        elif args.command == "rotate-key":
            rotate_key(args.registry, args.secrets_dir, args.app_id)
            print("Signing key rotated. Restart/reload the running gateway to pick up the new key.")
        elif args.command == "revoke-sessions":
            shared_password_app(args.registry, args.app_id)
            version = revoke_sessions(args.state, args.app_id)
            print(f"Session version: {version}. Revocation takes effect immediately; no gateway restart required.")
        elif args.command == "backup-state":
            backup_state(args.state, args.output)
            print("State backup complete.")
    except (RegistryError, StateError, OwnerError) as error:
        parser.exit(1, f"Error: {error}\n")
    except (OSError, sqlite3.Error, UnicodeError):
        parser.exit(1, "Error: cannot safely access gateway files or state.\n")
    except (EOFError, KeyboardInterrupt):
        parser.exit(1, "Error: password input cancelled.\n")


if __name__ == "__main__":
    main()
