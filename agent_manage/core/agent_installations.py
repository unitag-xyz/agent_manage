"""Durable Host installation state, separate from the Chat ledgers."""

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import re
import stat

from .instance_profiles import InstanceProfileStore, _validate_id


_KEY = re.compile(r"[A-Za-z0-9_-]{1,120}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_SEGMENT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_RESERVED = {"api", "edgegateway", "healthz"}
INSTALL_INPUTS = (("install.md",), ("install.sh",), ("install.md", "install.sh"))
# A distinct dispatch generation before hook attempt 1; never passed to the hook CLI.
PRE_HOOK_CONTINUATION = -1
_TRANSITIONS = {
    "waitingForRuntime": {"dispatching", "failed"},
    "dispatching": {"running", "needsReconciliation", "failed"},
    "repairPending": {"dispatching", "failed"},
    "running": {"startingService", "verifying", "installed", "needsReconciliation", "failed"},
    "startingService": {"verifying", "installed", "needsReconciliation", "failed"},
    "verifying": {"installed", "failed", "needsReconciliation"},
    "needsReconciliation": {"running", "verifying", "failed"},
}


class InstallationConflict(ValueError):
    pass


def installation_request_ids(instance: str, installation: str) -> tuple[str, str]:
    """Stable request IDs for thread creation and run submission, including after restart."""
    _validate_id(instance)
    if not isinstance(installation, str) or not _KEY.fullmatch(installation):
        raise ValueError("Invalid installation identifier")
    stem = sha256(f"{instance}/{installation}".encode("ascii")).hexdigest()
    return f"install-thread-{stem}", f"install-run-{stem}"


def installation_inputs(extracted_workspace: Path) -> tuple[str, ...]:
    """Inspect the validated, freshly extracted package, never the live workspace."""
    if not stat.S_ISDIR(extracted_workspace.lstat().st_mode):
        raise ValueError("Package workspace must be a directory")
    files = []
    for name in ("install.md", "install.sh"):
        try:
            mode = (extracted_workspace / name).lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise ValueError("Package installation inputs must be regular files")
        files.append(name)
    return tuple(files)


def normalize_public_path(path: str) -> str:
    if not isinstance(path, str) or len(path) > 256 or not path.startswith("/"):
        raise ValueError("Invalid public path")
    segments = path.removesuffix("/")[1:].split("/")
    if any(not _SEGMENT.fullmatch(part) for part in segments) or segments[0] in _RESERVED:
        raise ValueError("Invalid or reserved public path")
    return "/" + "/".join(segments) + "/"


def website_url(instance, path):
    _validate_id(instance)
    return f"https://{instance}.dola.site{normalize_public_path(path)}"


class InstallationStore:
    """Uses the existing Host database. Callers must authenticate the instance binding."""

    def __init__(self, database: InstanceProfileStore):
        self.database = database
        with database._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS agent_installations (
                    instance_id TEXT NOT NULL, installation_id TEXT NOT NULL,
                    agent_binding TEXT NOT NULL, package_sha256 TEXT NOT NULL,
                    public_path TEXT, phase TEXT NOT NULL, thread_id TEXT, run_id TEXT,
                    error_code TEXT, updated_at_utc TEXT NOT NULL,
                    PRIMARY KEY (instance_id, installation_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS agent_installations_one_active
                ON agent_installations(instance_id, agent_binding)
                WHERE phase NOT IN ('installed', 'failed')
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(agent_installations)")}
            if "repair_after" not in columns:
                db.execute("ALTER TABLE agent_installations ADD COLUMN repair_after INTEGER NOT NULL DEFAULT 0")
            if "verify_wait_since" not in columns:
                db.execute("ALTER TABLE agent_installations ADD COLUMN verify_wait_since INTEGER")
                db.execute("ALTER TABLE agent_installations ADD COLUMN verify_wait_gate TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS agent_installation_repairs (
                instance_id TEXT NOT NULL, installation_id TEXT NOT NULL, signature TEXT NOT NULL,
                PRIMARY KEY (instance_id, installation_id, signature)) WITHOUT ROWID""")
            db.execute("""
                CREATE TABLE IF NOT EXISTS instance_websites (
                    instance_id TEXT NOT NULL, public_path TEXT NOT NULL,
                    agent_binding TEXT NOT NULL, installation_id TEXT NOT NULL,
                    verified_at_utc TEXT NOT NULL,
                    PRIMARY KEY (instance_id, public_path)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS agent_installation_dispatch (
                    instance_id TEXT NOT NULL, installation_id TEXT NOT NULL,
                    generation TEXT NOT NULL, native_agent_id TEXT NOT NULL,
                    inputs TEXT NOT NULL, baseline_sha256 TEXT,
                    PRIMARY KEY (instance_id, installation_id)
                ) WITHOUT ROWID
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(agent_installation_dispatch)")}
            for column in ("baseline_sha256",):
                if column not in columns:
                    db.execute(f"ALTER TABLE agent_installation_dispatch ADD COLUMN {column} TEXT")

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    def accept(self, instance, installation, binding, digest, public_path=None, *, dispatch=None, existing_only=False):
        _validate_id(instance)
        if not all(isinstance(key, str) and _KEY.fullmatch(key) for key in (installation, binding)):
            raise ValueError("Invalid installation or Agent binding")
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise ValueError("Invalid package digest")
        path = normalize_public_path(public_path) if public_path is not None else None
        if dispatch is not None:
            generation, native_agent_id, inputs = dispatch
            if (not isinstance(generation, str) or not _DIGEST.fullmatch(generation)
                    or not isinstance(native_agent_id, str) or not _KEY.fullmatch(native_agent_id)
                    or not isinstance(inputs, (tuple, list)) or tuple(inputs) not in INSTALL_INPUTS):
                raise ValueError("Invalid installation dispatch binding")
            dispatch = generation, native_agent_id, ",".join(inputs)
        with self.database._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._read(db, instance, installation)
            if row is not None:
                if (row["agent_binding"], row["package_sha256"], row["public_path"]) != (binding, digest, path):
                    raise InstallationConflict("Installation already exists with different inputs")
                existing_dispatch = db.execute("""
                    SELECT generation, native_agent_id, inputs FROM agent_installation_dispatch
                    WHERE instance_id = ? AND installation_id = ?
                """, (instance, installation)).fetchone()
                if (tuple(existing_dispatch) if existing_dispatch else None) != dispatch:
                    raise InstallationConflict("Installation already exists with a different dispatch binding")
                return dict(row)
            if existing_only:
                raise InstallationConflict("Installation runtime binding is not current")
            if db.execute("""
                SELECT 1 FROM agent_installations WHERE instance_id = ?
                AND agent_binding = ? AND phase NOT IN ('installed', 'failed')
            """, (instance, binding)).fetchone():
                raise InstallationConflict("Agent already has an active installation")
            if path and db.execute("""
                SELECT 1 FROM agent_installations WHERE instance_id = ?
                AND phase NOT IN ('installed', 'failed')
                AND (instr(public_path, ?) = 1 OR instr(?, public_path) = 1)
            """, (instance, path, path)).fetchone():
                raise InstallationConflict("Public path overlaps an active installation")
            if path and db.execute("""
                SELECT 1 FROM instance_websites
                WHERE instance_id = ?
                AND (instr(public_path, ?) = 1 OR instr(?, public_path) = 1)
                AND NOT (public_path = ? AND agent_binding = ?)
            """, (instance, path, path, path, binding)).fetchone():
                raise InstallationConflict("Public path overlaps a registered website")
            db.execute("""
                INSERT INTO agent_installations
                    (instance_id, installation_id, agent_binding, package_sha256, public_path, phase, updated_at_utc)
                VALUES (?, ?, ?, ?, ?, 'waitingForRuntime', ?)
            """, (instance, installation, binding, digest, path, self._now()))
            if dispatch is not None:
                db.execute("""
                    INSERT INTO agent_installation_dispatch
                        (instance_id, installation_id, generation, native_agent_id, inputs)
                    VALUES (?, ?, ?, ?, ?)
                """, (instance, installation, *dispatch))
            return dict(self._read(db, instance, installation))

    def reusable_mount_from(self, instance, installation):
        """Only the currently published website is evidence, not an arbitrary past install."""
        with self.database._connect() as db:
            row = db.execute("""
                SELECT w.installation_id FROM agent_installations i
                JOIN instance_websites w USING(instance_id, public_path, agent_binding)
                JOIN agent_installations old ON old.instance_id=w.instance_id AND old.installation_id=w.installation_id
                JOIN agent_installation_dispatch d ON d.instance_id=i.instance_id AND d.installation_id=i.installation_id
                JOIN agent_installation_dispatch prior ON prior.instance_id=w.instance_id AND prior.installation_id=w.installation_id
                WHERE i.instance_id=? AND i.installation_id=? AND i.installation_id<>old.installation_id
                  AND old.phase='installed' AND old.package_sha256=i.package_sha256
                  AND prior.generation=d.generation AND prior.native_agent_id=d.native_agent_id
            """, (instance, installation)).fetchone()
        return row[0] if row else None

    def record_website_baseline(self, instance, installation, baseline):
        if baseline != "absent" and (not isinstance(baseline, str) or not _DIGEST.fullmatch(baseline)):
            raise ValueError("Invalid website baseline")
        with self.database._connect() as db:
            db.execute("""
                UPDATE agent_installation_dispatch SET baseline_sha256 = ?
                WHERE instance_id = ? AND installation_id = ? AND baseline_sha256 IS NULL
                AND EXISTS (SELECT 1 FROM agent_installations i
                            WHERE i.instance_id = ? AND i.installation_id = ? AND i.phase = 'waitingForRuntime')
            """, (baseline, instance, installation, instance, installation))

    def dispatchable(self, limit=32):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid installation batch size")
        with self.database._connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT i.*, d.generation, d.native_agent_id, d.inputs, d.baseline_sha256
                FROM agent_installations i JOIN agent_installation_dispatch d
                USING (instance_id, installation_id)
                WHERE i.phase IN ('waitingForRuntime', 'dispatching', 'running', 'needsReconciliation', 'repairPending')
                    OR i.phase = 'verifying'
                ORDER BY i.updated_at_utc, i.instance_id, i.installation_id LIMIT ?
            """, (limit,))]

    def defer_dispatch(self, instance, installation, observed_at):
        with self.database._connect() as db:
            db.execute("""
                UPDATE agent_installations SET updated_at_utc = ?
                WHERE instance_id = ? AND installation_id = ? AND updated_at_utc = ?
            """, (self._now(), instance, installation, observed_at))

    def await_verification(self, row, gate, code, seconds):
        """Bound a missing observation across worker restarts. Never resubmit a Chat or a hook."""
        scope = (row["instance_id"], row["installation_id"], row["thread_id"], row["run_id"], row["repair_after"])
        where = "WHERE instance_id=? AND installation_id=? AND thread_id=? AND run_id=? AND repair_after=? AND phase='verifying'"
        with self.database._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE agent_installations SET verify_wait_gate=?, verify_wait_since=strftime('%s','now') "
                       + where + " AND verify_wait_gate IS NOT ?", (gate, *scope, gate))
            db.execute("UPDATE agent_installations SET phase='failed', error_code=?, updated_at_utc=? "
                       + where + " AND verify_wait_gate=? AND verify_wait_since <= CAST(strftime('%s','now') AS INTEGER)-?",
                       (code, self._now(), *scope, gate, seconds))

    def fail_replaced(self, instance, installation, seconds=120):
        """End work bound to a container that another one has replaced for a while.

        The row can never be dispatched again, and would keep its Agent and path reserved."""
        where = "WHERE instance_id=? AND installation_id=? AND phase NOT IN ('installed', 'failed')"
        gate = "runtimeReplaced"
        with self.database._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE agent_installations SET verify_wait_gate=?, verify_wait_since=strftime('%s','now') "
                       + where + " AND verify_wait_gate IS NOT ?", (gate, instance, installation, gate))
            db.execute("UPDATE agent_installations SET phase='failed', error_code='INSTALL_RUNTIME_REPLACED', "
                       "updated_at_utc=? " + where + " AND verify_wait_gate=? "
                       "AND verify_wait_since <= CAST(strftime('%s','now') AS INTEGER)-?",
                       (self._now(), instance, installation, gate, seconds))

    def continue_before_hook(self, instance, installation, thread, run):
        with self.database._connect() as db:
            db.execute("""UPDATE agent_installations SET phase='repairPending', run_id=NULL,
                          repair_after=?, updated_at_utc=? WHERE instance_id=? AND installation_id=?
                          AND phase='running' AND thread_id=? AND run_id=? AND repair_after=0""",
                       (PRE_HOOK_CONTINUATION, self._now(), instance, installation, thread, run))

    def schedule_repair(self, instance, installation, thread, run, attempt, signature, *, expected="verifying"):
        """Only a verified, finished turn can yield its thread to a new diagnostic turn."""
        if (type(attempt) is not int or not 1 <= attempt < 2**31 or not thread or not run
                or not isinstance(signature, str) or not _DIGEST.fullmatch(signature)):
            raise ValueError("Invalid repair receipt")
        with self.database._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._read(db, instance, installation)
            if expected not in ("verifying", "running") or row is None or (row["phase"], row["thread_id"], row["run_id"]) != (expected, thread, run):
                return
            fresh = db.execute("INSERT OR IGNORE INTO agent_installation_repairs VALUES (?, ?, ?)",
                               (instance, installation, signature)).rowcount == 1
            if attempt <= row["repair_after"] or not fresh:
                db.execute("""UPDATE agent_installations SET phase='failed', error_code='INSTALL_REPAIR_NO_PROGRESS',
                              updated_at_utc=? WHERE instance_id=? AND installation_id=?""", (self._now(), instance, installation))
            else:
                db.execute("""UPDATE agent_installations SET phase='repairPending', run_id=NULL,
                              repair_after=?, updated_at_utc=?
                              WHERE instance_id=? AND installation_id=?""", (attempt, self._now(), instance, installation))

    def get_many(self, targets):
        if not isinstance(targets, (list, tuple)) or not 1 <= len(targets) <= 100:
            raise ValueError("Provide 1 to 100 installation targets")
        pairs = []
        for instance, installation in targets:
            _validate_id(instance)
            if not isinstance(installation, str) or not _KEY.fullmatch(installation):
                raise ValueError("Invalid installation identifier")
            pairs.append((instance, installation))
        with self.database._connect() as db:
            db.execute("BEGIN")
            return [dict(row) if (row := self._read(db, *pair)) is not None else None for pair in pairs]

    @staticmethod
    def _read(db, instance, installation):
        return db.execute("""
            SELECT * FROM agent_installations WHERE instance_id = ? AND installation_id = ?
        """, (instance, installation)).fetchone()

    def get(self, instance, installation):
        _validate_id(instance)
        with self.database._connect() as db:
            row = self._read(db, instance, installation)
            return dict(row) if row is not None else None

    def get_dispatch(self, instance, installation):
        _validate_id(instance)
        with self.database._connect() as db:
            row = db.execute("""
                SELECT i.instance_id, i.agent_binding, i.package_sha256, d.generation, d.native_agent_id
                FROM agent_installations i JOIN agent_installation_dispatch d USING(instance_id, installation_id)
                WHERE i.instance_id=? AND i.installation_id=?
            """, (instance, installation)).fetchone()
            return dict(row) if row else None

    def confirm_execution(self, instance, installation, *, generation, binding, thread, run, succeeded):
        """Accept executor evidence only for the exact persisted dispatch, never a browser claim."""
        if type(succeeded) is not bool:
            raise ValueError("Invalid executor outcome")
        with self.database._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT i.*, d.generation FROM agent_installations i
                JOIN agent_installation_dispatch d USING (instance_id, installation_id)
                WHERE instance_id = ? AND installation_id = ?
            """, (instance, installation)).fetchone()
            if row is None or (row["generation"], row["agent_binding"], row["thread_id"], row["run_id"]) != (
                    generation, binding, thread, run) or not thread or not run:
                raise InstallationConflict("Executor evidence does not match the installation")
            target = "verifying" if succeeded and row["public_path"] else "installed" if succeeded else "failed"
            if row["phase"] == target or succeeded and row["phase"] == "installed":
                return dict(self._read(db, instance, installation))
            if row["phase"] != "verifying":
                raise InstallationConflict("Installation run has not completed")
            db.execute("""
                UPDATE agent_installations SET phase = ?, error_code = ?, updated_at_utc = ?
                WHERE instance_id = ? AND installation_id = ?
            """, (target, None if succeeded else "INSTALL_EXECUTOR_FAILED", self._now(), instance, installation))
            return dict(self._read(db, instance, installation))

    def advance(self, instance, installation, expected, phase, *,
                thread_id=None, run_id=None, error_code=None, website_verified=False, expected_repair=None):
        """Compare-and-set an observation. Only a trusted verifier may attest website delivery."""
        _validate_id(instance)
        if phase not in _TRANSITIONS.get(expected, ()):
            raise ValueError("Invalid installation transition")
        with self.database._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._read(db, instance, installation)
            if row is None or row["phase"] != expected or (expected_repair is not None and row["repair_after"] != expected_repair):
                return False
            for column, value in (("thread_id", thread_id), ("run_id", run_id)):
                if value is not None and (not isinstance(value, str) or not _KEY.fullmatch(value)
                                          or row[column] not in (None, value)):
                    raise InstallationConflict("Cannot change the installation thread or run")
            if phase == "dispatching" and not (thread_id or row["thread_id"]):
                raise ValueError("Persist the installation thread before dispatch")
            if phase == "running" and not (run_id or row["run_id"]):
                raise ValueError("Missing accepted run identifier")
            if error_code is not None and (not isinstance(error_code, str) or not _KEY.fullmatch(error_code)):
                raise ValueError("Invalid error code")
            now = self._now()
            if phase == "installed" and row["public_path"]:
                if expected != "verifying" or website_verified is not True:
                    raise ValueError("Website delivery is not verified")
                db.execute("""
                    INSERT INTO instance_websites VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(instance_id, public_path) DO UPDATE SET
                        installation_id = excluded.installation_id,
                        verified_at_utc = excluded.verified_at_utc
                    WHERE instance_websites.agent_binding = excluded.agent_binding
                """, (instance, row["public_path"], row["agent_binding"], installation, now))
                if db.execute("SELECT changes()").fetchone()[0] != 1:
                    raise InstallationConflict("Public path belongs to another Agent")
            db.execute("""
                UPDATE agent_installations SET phase = ?, thread_id = coalesce(?, thread_id),
                    run_id = coalesce(?, run_id), error_code = ?, updated_at_utc = ?, verify_wait_gate=NULL, verify_wait_since=NULL
                WHERE instance_id = ? AND installation_id = ?
            """, (phase, thread_id, run_id, error_code, now, instance, installation))
            return True

    def websites(self, instance):
        _validate_id(instance)
        with self.database._connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM instance_websites WHERE instance_id = ? ORDER BY public_path
            """, (instance,))]

    def reconcile_websites(self, instance, retired, *, overlap=None):
        """Release only the active registration observed before checking its deletion receipt."""
        _validate_id(instance)
        path = normalize_public_path(overlap) if overlap is not None else None
        with self.database._connect() as db:
            candidates = [dict(row) for row in db.execute("""
                SELECT w.*, d.native_agent_id FROM instance_websites w JOIN agent_installation_dispatch d
                USING(instance_id, installation_id) WHERE w.instance_id = ?
                AND (? IS NULL OR instr(w.public_path, ?) = 1 OR instr(?, w.public_path) = 1)
            """, (instance, path, path, path))]
        # Filesystem I/O must not hold a SQLite write lock.
        removals = [(instance, site["public_path"], site["agent_binding"], site["installation_id"])
                    for site in candidates if retired(site)]
        if removals:
            with self.database._connect() as db:
                db.executemany("""DELETE FROM instance_websites WHERE instance_id=? AND public_path=?
                                  AND agent_binding=? AND installation_id=?""", removals)
