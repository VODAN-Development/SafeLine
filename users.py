"""
Personal user accounts (replaces the shared reporter/reviewer passwords).

Accounts are stored in users.json (SAFELINE_USERS_FILE), with hashed passwords
(werkzeug, which comes with Flask). users.json is in .gitignore and must never
be committed.
"""

import json
import os
import re
import tempfile
from datetime import datetime, timezone

from werkzeug.security import check_password_hash, generate_password_hash

from roles import check_role_combination


def users_path(settings):
    """Location of users.json: SAFELINE_USERS_FILE, or users.json in the project folder."""
    from hds_mapping import ROOT
    configured = (settings.get("SAFELINE_USERS_FILE") or "").strip()
    return configured or str(ROOT / "users.json")

MIN_PASSWORD_LENGTH = 12
USERNAME_PATTERN = re.compile(r"^[a-z0-9._-]{3,40}$")


class UserError(Exception):
    pass


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class UserStore:
    def __init__(self, path):
        self.path = path

    # ---- file handling -------------------------------------------------
    def _load(self):
        if not os.path.exists(self.path):
            return {}
        with open(self.path, encoding="utf-8") as f:
            text = f.read()
        # An empty file (e.g. created by an editor) means no accounts yet
        return json.loads(text) if text.strip() else {}

    def _save(self, users):
        # Write to a temporary file first so a crash never leaves half a file
        folder = os.path.dirname(os.path.abspath(self.path))
        fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(users, f, indent=2)
        os.replace(tmp, self.path)

    # ---- reading -------------------------------------------------------
    def get(self, username):
        user = self._load().get(username)
        if user is None:
            return None
        return dict(user, username=username)

    def all(self):
        return [dict(u, username=name) for name, u in sorted(self._load().items())]

    def is_empty(self):
        return not self._load()

    def authenticate(self, username, password):
        """Return the user when the password is right and the account is active."""
        user = self.get((username or "").strip().lower())
        if not user or not user.get("active"):
            # Still compute a hash so a wrong username takes as long as a wrong password
            check_password_hash(generate_password_hash("x"), password or "")
            return None
        if not check_password_hash(user["password_hash"], password or ""):
            return None
        return user

    # ---- changes -------------------------------------------------------
    def add(self, username, password, roles, org_id="", full_name=""):
        username = (username or "").strip().lower()
        if not USERNAME_PATTERN.match(username):
            raise UserError("Username must be 3-40 characters: lowercase letters, digits, '.', '_' or '-'.")
        users = self._load()
        if username in users:
            raise UserError(f"User '{username}' already exists.")
        self._check_password(password)
        error = check_role_combination(roles)
        if error:
            raise UserError(error)
        users[username] = {
            "full_name": full_name.strip(),
            "org_id": org_id.strip(),
            "roles": sorted(set(roles)),
            "active": True,
            "password_hash": generate_password_hash(password),
            "created_at": _now(),
        }
        self._save(users)
        return self.get(username)

    def set_roles(self, username, roles):
        error = check_role_combination(roles)
        if error:
            raise UserError(error)
        self._update(username, roles=sorted(set(roles)))

    def set_active(self, username, active):
        self._update(username, active=bool(active))

    def set_password(self, username, password):
        self._check_password(password)
        self._update(username, password_hash=generate_password_hash(password))

    def _update(self, username, **changes):
        users = self._load()
        if username not in users:
            raise UserError(f"User '{username}' does not exist.")
        users[username].update(changes)
        self._save(users)

    @staticmethod
    def _check_password(password):
        if not password or len(password) < MIN_PASSWORD_LENGTH:
            raise UserError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
