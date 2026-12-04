"""Customer account registry (accounts.json). Secrets are referenced by env var name, never stored."""
import json
import sys


def load_accounts(path):
    try:
        with open(path) as f:
            return json.load(f)["accounts"]
    except FileNotFoundError:
        sys.exit(f"{path} not found. Copy accounts.example.json to accounts.json and edit it.")


def find_account(accounts, name):
    for a in accounts:
        if a["name"] == name:
            return a
    sys.exit(f"No account named {name!r}. Known: {', '.join(a['name'] for a in accounts)}")
