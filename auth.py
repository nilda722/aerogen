"""Password for changing settings.

Set or change it on the Pi with:  venv/bin/python auth.py
Only a hash is stored, so a forgotten password is replaced by running this again.
"""
import getpass
import os
import sys

from werkzeug.security import check_password_hash, generate_password_hash

PASSWORD_FILE = os.environ.get(
    "AEROGEN_PASSWORD_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "aerogen_password.hash"),
)
MIN_LENGTH = 8


def stored_hash():
    """Read on every check, so a new password works without a restart."""
    try:
        with open(PASSWORD_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except FileNotFoundError:
        return ""


def set_password(password):
    fd = os.open(PASSWORD_FILE + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(generate_password_hash(password))
    os.replace(PASSWORD_FILE + ".tmp", PASSWORD_FILE)


def check_password(password):
    saved = stored_hash()
    return bool(saved) and check_password_hash(saved, password)


def main():
    password = getpass.getpass("New settings password: ")
    if len(password) < MIN_LENGTH:
        sys.exit(f"Not saved: use at least {MIN_LENGTH} characters.")
    if getpass.getpass("Type it again: ") != password:
        sys.exit("Not saved: the two did not match.")
    set_password(password)
    print("Settings password saved.")


if __name__ == "__main__":
    main()
