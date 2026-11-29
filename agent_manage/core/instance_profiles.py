"""Host-level display metadata, independent of runtime ledgers."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
import stat
from urllib.parse import urlsplit


BATCH_LIMIT = 100
_INSTANCE = re.compile(r"[a-z0-9][a-z0-9-]{1,46}[a-z0-9]")
_LIMITS = {"friendlyName": 128, "iconUrl": 1024, "description": 2048}
_BITS = {"friendlyName": 1, "iconUrl": 2, "description": 4}


class ProfileNotInitializedError(RuntimeError):
    pass


def _validate_id(value):
    if not isinstance(value, str) or _INSTANCE.fullmatch(value) is None:
        raise ValueError("Invalid instance identifier")


def _validate_patch(patch):
    if not isinstance(patch, dict) or not patch or patch.keys() - _LIMITS.keys():
        raise ValueError("Provide at least one supported profile field")
    result = {}
    for field, raw in patch.items():
        if raw is None:
            result[field] = None
            continue
        if not isinstance(raw, str):
            raise ValueError(f"Invalid {field}")
        value = raw.strip()
        if (not value or len(value) > _LIMITS[field]
                or any((ord(c) < 32 or ord(c) == 127) and not
                       (field == "description" and c in "\n\t") for c in value)
                or any(0xD800 <= ord(c) <= 0xDFFF for c in value)):
            raise ValueError(f"Invalid {field}")
        if field == "iconUrl":
            url = urlsplit(value)
            if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                    or any(c.isspace() for c in value) or "\\" in value):
                raise ValueError("Icon must be an absolute HTTP(S) URL without credentials")
            # Accessing port rejects malformed port numbers.
            _ = url.port
        result[field] = value
    return result


class InstanceProfileStore:
    """The caller must resolve IDs from trusted placement, not a tenant's request."""

    def __init__(self, state_directory):
        root = Path(state_directory)
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.path = root / "instance-profiles.sqlite3"
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            os.close(os.open(self.path, flags, 0o600))
        except FileExistsError:
            pass
        metadata = self.path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or (
            os.name == "posix" and (metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077)
        ):
            raise ValueError("Profile database must be a private regular file")
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS instance_profiles (
                    instance_identify TEXT PRIMARY KEY,
                    friendly_name TEXT,
                    icon_url TEXT,
                    description TEXT,
                    updated_at_utc TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1,
                    applied_revision INTEGER NOT NULL DEFAULT 0,
                    fields INTEGER NOT NULL DEFAULT 0,
                    seeded INTEGER NOT NULL DEFAULT 0
                ) WITHOUT ROWID
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(instance_profiles)")}
            if "name" in columns:
                db.execute("ALTER TABLE instance_profiles RENAME COLUMN name TO friendly_name")
                db.execute("ALTER TABLE instance_profiles RENAME COLUMN avatar_url TO icon_url")
                db.execute("ALTER TABLE instance_profiles ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
                db.execute("ALTER TABLE instance_profiles ADD COLUMN applied_revision INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE instance_profiles ADD COLUMN fields INTEGER NOT NULL DEFAULT 0")
                db.execute("""UPDATE instance_profiles SET fields = (friendly_name IS NOT NULL)
                           + 2 * (icon_url IS NOT NULL) + 4 * (description IS NOT NULL)""")
            if "seeded" not in columns:
                db.execute("ALTER TABLE instance_profiles ADD COLUMN seeded INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    @staticmethod
    def _view(row):
        return {
            "friendlyName": row["friendly_name"],
            "iconUrl": row["icon_url"],
            "description": row["description"],
            "updatedAtUtc": row["updated_at_utc"],
            "revision": row["revision"],
        }

    def pending(self, after=""):
        if after:
            _validate_id(after)
        with self._connect() as db:
            return [
                {"instanceIdentify": row["instance_identify"], "profile": self._view(row),
                 "revision": row["revision"], "fields": row["fields"]}
                for row in db.execute("""SELECT * FROM instance_profiles
                    WHERE seeded = 1 AND revision > applied_revision AND instance_identify > ?
                    ORDER BY instance_identify LIMIT 25""", (after,))
            ]

    def seed(self, instance, profile):
        return self.seed_many([instance], {instance: profile})[instance]

    def seed_many(self, instances, profiles):
        ids = self._ids(instances)
        if not isinstance(profiles, dict) or profiles.keys() != ids.keys():
            raise ValueError("Invalid batch initialization")
        now = datetime.now(timezone.utc).isoformat()
        baselines = []
        for instance, profile in profiles.items():
            if not isinstance(profile, dict) or profile.keys() != _LIMITS.keys():
                raise ValueError("Expected a complete baseline profile")
            values = _validate_patch(profile)
            baselines.append((instance, values["friendlyName"], values["iconUrl"], values["description"], now))
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("""INSERT INTO instance_profiles
                (instance_identify, friendly_name, icon_url, description, updated_at_utc,
                 revision, applied_revision, fields, seeded) VALUES (?, ?, ?, ?, ?, 1, 1, 7, 1)
                ON CONFLICT(instance_identify) DO UPDATE SET
                    friendly_name = excluded.friendly_name, icon_url = excluded.icon_url,
                    description = excluded.description, updated_at_utc = excluded.updated_at_utc,
                    applied_revision = revision + 1,
                    revision = revision + 1, fields = 7, seeded = 1
                WHERE seeded = 0""", baselines)
            return self._load(db, ids)

    def acknowledge(self, instance, revision):
        _validate_id(instance)
        if type(revision) is not int or not 1 <= revision <= (1 << 63) - 1:
            raise ValueError("Invalid profile revision")
        with self._connect() as db:
            db.execute("""UPDATE instance_profiles SET applied_revision = ?
                WHERE instance_identify = ? AND applied_revision < ? AND revision >= ?""",
                       (revision, instance, revision, revision))

    def get(self, instance):
        return self.get_many([instance])[instance]

    @staticmethod
    def _ids(instances):
        if not isinstance(instances, (list, tuple)) or not 1 <= len(instances) <= BATCH_LIMIT:
            raise ValueError(f"Expected between 1 and {BATCH_LIMIT} instances")
        for instance in instances:
            _validate_id(instance)
        return dict.fromkeys(instances)

    def _load(self, db, profiles):
        placeholders = ",".join("?" for _ in profiles)
        for row in db.execute(
            f"SELECT * FROM instance_profiles WHERE instance_identify IN ({placeholders})",
            tuple(profiles),
        ):
            profiles[row["instance_identify"]] = self._view(row)
        return profiles

    def get_many(self, instances):
        profiles = self._ids(instances)
        with self._connect() as db:
            return self._load(db, profiles)

    def update(self, instance, patch, *, require_seed=False):
        _validate_id(instance)
        patch = _validate_patch(patch)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM instance_profiles WHERE instance_identify = ?", (instance,)
            ).fetchone()
            if require_seed and (not row or not row["seeded"]):
                raise ProfileNotInitializedError("Waiting for the platform baseline")
            previous = self._view(row) if row else dict.fromkeys(_LIMITS)
            mask = sum(_BITS[field] for field in patch)
            previous_mask = row["fields"] if row else 0
            if row and previous_mask & mask == mask and all(previous[field] == value for field, value in patch.items()):
                return previous
            values = {**previous, **patch, "updatedAtUtc": datetime.now(timezone.utc).isoformat(),
                      "revision": row["revision"] + 1 if row else 1}
            db.execute("""
                INSERT INTO instance_profiles (instance_identify, friendly_name, icon_url, description, updated_at_utc, fields)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(instance_identify) DO UPDATE SET
                    friendly_name = excluded.friendly_name,
                    icon_url = excluded.icon_url,
                    description = excluded.description,
                    updated_at_utc = excluded.updated_at_utc,
                    revision = revision + 1,
                    fields = fields | excluded.fields
            """, (instance, values["friendlyName"], values["iconUrl"], values["description"], values["updatedAtUtc"], mask))
            return values
