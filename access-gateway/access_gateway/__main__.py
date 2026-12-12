import argparse
import sqlite3
from pathlib import Path

from .registry import RegistryError, load_registry
from .state import StateError, initialize_state


def main():
    parser = argparse.ArgumentParser(description="Validate access gateway configuration and initialize local state.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate-registry", help="Validate a JSON registry without applying it").add_argument(
        "path", type=Path
    )
    commands.add_parser("init-state", help="Initialize a SQLite database in an existing private directory").add_argument(
        "path", type=Path
    )
    args = parser.parse_args()
    try:
        if args.command == "validate-registry":
            registry = load_registry(args.path)
            enabled = sum(app.enabled for app in registry.apps.values())
            print(f"Registry valid: {len(registry.apps)} app(s), {enabled} enabled. No routes applied.")
        else:
            initialize_state(args.path)
            print("State database ready.")
    except (RegistryError, StateError) as error:
        parser.exit(1, f"Error: {error}\n")
    except (OSError, sqlite3.Error):
        parser.exit(1, "Error: cannot open or initialize the state database safely.\n")


if __name__ == "__main__":
    main()
