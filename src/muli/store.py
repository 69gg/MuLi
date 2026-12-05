"""Small transactional journal shared by sessions, agents and inbound events."""

from __future__ import annotations

import builtins
import json
import math
import sqlite3
import time
import uuid
from collections.abc import Callable, Generator
from contextlib import closing
from pathlib import Path
from time import monotonic
from typing import Any, Literal

from muli.compatibility import FormatState
from muli.evidence import EvidenceError, MessageEvidenceField, validate_integer
from muli.format_admission import (
    FormatAdmissionError,
    publish_created_format,
    require_current_format,
)
from muli.format_evidence import (
    FormatEvidence,
    FormatEvidenceError,
    FormatReadLimits,
    read_optional_format_evidence,
)
from muli.management_transaction import _object
from muli.proactive import FrozenRouting
from muli.reply_origin import _ROUTE_FIELD_CHARS, ReplyOrigin
from muli.store_initialization import (
    CreatedDatabase,
    StoreConstructionLock,
    StoreInitializationError,
)
from muli.store_schema import (
    CHANNEL_CONTINUITY_INDEX,
    CHANNEL_SCHEMA,
    CORE_SCHEMA,
    NOTIFICATION_DIRECTORY_SCHEMA,
    NOTIFICATION_RECORD_SORT,
    SESSION_DIRECTORY_SCHEMA,
    ExistingStoreError,
    ExistingStoreLimits,
    read_existing_main,
    validate_existing_schema,
)
from muli.store_schema import (
    SESSION_RECORD_CREATED as _SESSION_RECORD_CREATED,
)
from muli.store_schema import (
    SESSION_RECORD_SORT as _SESSION_RECORD_SORT,
)
from muli.store_schema import (
    session_record_time as _session_record_time,
)

LifecycleKind = Literal["session", "run", "approval", "workflow_run"]
_LIFECYCLE_KINDS = ("session", "run", "approval", "workflow_run")
_LIFECYCLE_PAGE_SIZE = 100
_FORMAT_REVALIDATION_READS = 2
_UNFINISHED_LIFECYCLE = (
    "kind IN ('session','run','approval','workflow_run') "
    "AND json_extract(data,'$.status') IN ('pending','queued','running') "
)
SQLITE_MAX_INTEGER = (1 << 63) - 1
_SESSION_RECORD_LIMIT = 101  # A public page of at most 100 plus one lookahead.
_ATTACHMENT_RECORD_LIMIT = 201  # At most 200 scanned rows plus one lookahead.
_CONTINUATION_RECORD_LIMIT = 1001  # max_search_results permits at most 1000 candidates.


_SESSION_RECORD_UPDATED = _session_record_time("updated_at")
_SESSION_RECORD_TITLE = (
    "CASE WHEN json_type(data,'$.title')='text' THEN json_extract(data,'$.title') END"
)


def new_id() -> str:
    return uuid.uuid4().hex


def now() -> float:
    return time.time()


def message_text_size(record: dict[str, Any], *, utf8: bool = False) -> int:
    """Text context accounting excludes inline media, whose bytes have their own limit."""
    data = dict(record)
    if data.get("images"):
        data["images"] = [
            {**image, "data": f"[inline image: {len(image.get('data', ''))} base64 chars]"}
            for image in data["images"]
        ]
    text = json.dumps(data, ensure_ascii=False)
    return len(text.encode("utf-8")) if utf8 else len(text)


_EVIDENCE_METADATA = ("role", "source", "principal", "evidence_revision", "attachment_ids")
# Older SQLite versions narrow substr lengths to 32 bits. The actual BLOB size
# is sufficient for any requested window and keeps large valid budgets portable.
_EVIDENCE_METADATA_COLUMNS = (
    "CASE json_extract(o.data,'$.content_provenance') "
    "WHEN 'accepted' THEN 'accepted' WHEN 'runtime_excerpt' THEN 'runtime_excerpt' "
    "ELSE 'unknown' END AS content_provenance,"
    + ",".join(
        f"json_type(o.data,'$.{field}') AS {field}_type,"
        f"CASE WHEN json_type(o.data,'$.{field}')="
        f"'{('array' if field == 'attachment_ids' else 'text')}' THEN "
        f"coalesce(substr(CAST(json_extract(o.data,'$.{field}') AS BLOB),1,"
        f"min(?,length(CAST(json_extract(o.data,'$.{field}') AS BLOB)))),x'') END AS {field},"
        f"length(CAST(json_extract(o.data,'$.{field}') AS BLOB)) AS {field}_bytes"
        for field in _EVIDENCE_METADATA
    )
)
_MESSAGE_EVIDENCE_PATHS = {"content": "$.content", "tool_calls": "$.tool_calls"}


def _message_evidence_columns(field: MessageEvidenceField) -> str:
    # Only host-owned paths may reach SQL; this is not a general JSON reader.
    if not isinstance(field, str) or field not in _MESSAGE_EVIDENCE_PATHS:
        raise EvidenceError("invalid_arguments", "field 仅支持 content 或 tool_calls")
    path = _MESSAGE_EVIDENCE_PATHS[field]
    return (
        f"o.id,m.seq,json_type(o.data,'{path}') AS content_type,"
        f"length(CAST(json_extract(o.data,'{path}') AS BLOB)) AS content_bytes,"
        f"coalesce(substr(CAST(json_extract(o.data,'{path}') AS BLOB),?,"
        f"min(?,length(CAST(json_extract(o.data,'{path}') AS BLOB)))),x'') AS content,"
        + _EVIDENCE_METADATA_COLUMNS
    )


_EVIDENCE_COLUMNS = _message_evidence_columns("content")
_EVIDENCE_FROM = (
    " FROM message_order m JOIN objects o ON o.kind='message' AND o.id=m.message_id "
    "WHERE m.session_id=? AND json_type(o.data,'$.session_id')='text' "
    "AND json_extract(o.data,'$.session_id')=m.session_id "
)


class Store:
    owner_question_admit_claim: Callable[[sqlite3.Row, dict[str, Any], str], bool] | None = None
    owner_question_claimed: (
        Callable[[sqlite3.Row, dict[str, Any], dict[str, Any], str], None] | None
    ) = None
    owner_question_cancelled: Callable[[sqlite3.Row, dict[str, Any] | None], None] | None = None

    def __init__(self, path: Path, *, durable: bool = False) -> None:
        self._runtime_lock: StoreConstructionLock | None = None
        try:
            with StoreConstructionLock(path) as lock:
                self._open_locked(lock, durable=durable)
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            raise

    @classmethod
    def open_runtime(cls, path: Path, *, default_mode: str, durable: bool = False) -> Store:
        """Hold cooperative Runtime ownership until this Store is closed.

        Initialize/certify only a database exclusively created by this call.
        Existing unmarked data cannot start a Runtime. No empty-file or schema
        heuristic can turn it into a newly created, format-certified database.
        """
        store = cls.__new__(cls)
        store._runtime_lock = None
        try:
            store._runtime_lock = StoreConstructionLock(path).__enter__()
            store._open_locked(store._runtime_lock, durable=durable, runtime_mode=default_mode)
        except BaseException:
            store.close()
            raise
        return store

    def _open_locked(
        self, lock: StoreConstructionLock, *, durable: bool, runtime_mode: str | None = None
    ) -> None:
        self._migration_allowed = True
        self._format_state: FormatState | None = None
        self._format_identity: tuple[str, str] | None = None
        lock.check()
        creation = CreatedDatabase.claim(lock.database)
        try:
            if creation is not None:
                creation.check_pristine()
            self.db = sqlite3.connect(
                lock.database.as_uri() + "?mode=rw&cache=private",
                uri=True,
                check_same_thread=False,
                timeout=0,
                isolation_level="DEFERRED",
            )
            # Only this call's pristine O_EXCL claim can omit classification.
            # Existing files still pass the reader before any ordinary write.
            evidence = read_optional_format_evidence(self.db) if creation is None else None
            if evidence is not None:
                self._admit_format(evidence)
                self._configure_existing(durable=durable)
            else:
                if runtime_mode is not None and creation is None:
                    raise FormatAdmissionError("store_format_upgrade_required")
                if creation is not None:
                    creation.check_pristine()
                lock.database.chmod(0o600)
                self._initialize(durable=durable)
                if creation is not None and runtime_mode is not None:
                    self._finish_runtime_creation(creation, lock, runtime_mode)
            lock.check()
        finally:
            if creation is not None:
                creation.__exit__()

    def _finish_runtime_creation(
        self, creation: CreatedDatabase, lock: StoreConstructionLock, default_mode: str
    ) -> None:
        # Memory is synchronous and owns no external resources. Reuse its actual
        # initializer on this proven-new database, not a second schema mirror.
        from muli.memory import Memory

        creation.check()
        Memory(self)
        creation.check()
        self.prepare_channels()
        self.main_session(default_mode)
        validate_existing_schema(self.db)
        lock.check()
        creation.check()
        publish_created_format(self.db, creation)
        evidence = read_optional_format_evidence(self.db)
        if evidence is None:
            raise FormatAdmissionError("store_format_marker_missing")
        self._admit_format(evidence)

    def _admit_format(self, evidence: FormatEvidence) -> None:
        if self._format_state is not None and evidence.state != self._format_state:
            raise FormatAdmissionError("store_format_changed")
        require_current_format(evidence)
        validate_existing_schema(self.db)
        identity = evidence.store_instance, evidence.main_session
        if self._format_identity is not None and identity != self._format_identity:
            raise FormatAdmissionError("store_format_identity_changed")
        self._format_state, self._format_identity = evidence.state, identity
        self._migration_allowed = False

    def revalidate_format(self) -> None:
        """Recheck admitted data with bounded recovery of cleaned-up read timeouts.

        The outer checkpoint budget includes reads and cleanup, not the separate
        schema admission below. A later read gets only the remaining time; this
        is neither an enlarged single-read limit nor an OS-level hard deadline.
        """
        if self._format_state is None:
            return
        limits = FormatReadLimits()
        attempts = 1 if self.migration_allowed else _FORMAT_REVALIDATION_READS
        deadline = monotonic() + attempts * limits.seconds
        last_timeout: FormatEvidenceError | None = None
        for attempt in range(attempts):
            remaining = deadline - monotonic()
            if remaining <= 0:
                if last_timeout is not None:
                    raise last_timeout
                raise FormatEvidenceError("format_read_timeout")
            try:
                evidence = read_optional_format_evidence(
                    self.db,
                    limits=limits.model_copy(update={"seconds": min(limits.seconds, remaining)}),
                )
            except FormatEvidenceError as error:
                if (
                    error.code != "format_read_timeout"
                    or self.db.in_transaction
                    or attempt + 1 == attempts
                ):
                    raise
                last_timeout = error
            else:
                if monotonic() >= deadline:
                    raise FormatEvidenceError("format_read_timeout")
                if evidence is None:
                    raise FormatAdmissionError("store_format_marker_missing")
                self._admit_format(evidence)
                return

    @property
    def format_state(self) -> FormatState | None:
        """Last admitted contract; callers revalidate before protected effects."""
        return self._format_state

    def prepare_channels(self) -> None:
        """Shared local schema preparation; never create a transport or recover."""
        self.revalidate_format()
        if not self.migration_allowed:
            validate_existing_schema(self.db, "channel")
            return
        self.db.executescript(CHANNEL_SCHEMA)
        with self.db:
            self.db.execute(CHANNEL_CONTINUITY_INDEX)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(channel_inbound)")}
        if "fingerprint" not in columns:
            with self.db:
                self.db.execute("ALTER TABLE channel_inbound ADD COLUMN fingerprint TEXT")

    @classmethod
    def open_existing(
        cls,
        path: Path,
        *,
        durable: bool = False,
        limits: ExistingStoreLimits | None = None,
        runtime_owner: bool = False,
    ) -> Store:
        """Internal no-migration construction; not compatibility authorization.

        The host authenticates paths and exclusively owns the writer lease. This
        method neither creates a missing database nor changes its journal mode.
        A supported Runtime additionally retains the cooperative constructor
        lock; ordinary existing-store readers keep their original behavior.
        """
        store = cls.__new__(cls)
        store._runtime_lock = None
        store._migration_allowed = False
        store._format_state = None
        store._format_identity = None
        if runtime_owner:
            try:
                store._runtime_lock = StoreConstructionLock(path).__enter__()
            except StoreInitializationError as error:
                # No SQLite connection has been attempted. The lock factory
                # closes its descriptor before reporting this fixed failure.
                raise ExistingStoreError(error.code) from None
            # Resolve once with the lock. A changed caller symlink must not
            # redirect this connection to another, unlocked database.
            path = store._runtime_lock.database
        try:
            if store._runtime_lock is not None:
                store._runtime_lock.check()
            store.db = sqlite3.connect(
                path.absolute().as_uri() + "?mode=rw&cache=private",
                uri=True,
                check_same_thread=False,
                timeout=0,
                isolation_level="DEFERRED",
            )
            if store._runtime_lock is not None:
                store._runtime_lock.check()
            format_limits = (
                FormatReadLimits(seconds=limits.seconds, vm_steps=limits.vm_steps)
                if limits is not None
                else None
            )
            evidence = read_optional_format_evidence(store.db, limits=format_limits)
            if evidence is not None:
                store._admit_format(evidence)
            # No SQL, even a connection PRAGMA, precedes bounded validation.
            validate_existing_schema(store.db, limits=limits)
            store._configure_existing(durable=durable)
            if store._runtime_lock is not None:
                store._runtime_lock.check()
            return store
        except (FormatEvidenceError, FormatAdmissionError) as error:
            store.close()
            codes = {
                "format_read_timeout": "existing_store_read_budget",
                "format_query_budget": "existing_store_read_budget",
                "format_cleanup_failed": "existing_store_cleanup_failed",
                "format_read_failed": "existing_store_unavailable",
                "format_isolation_unsupported": "existing_store_isolation_unsupported",
                "format_connection_unsupported": "existing_store_connection_unsupported",
                "format_transaction_active": "existing_store_outer_transaction",
            }
            code = codes.get(error.code, error.code)
            mapped = ExistingStoreError(code)
            if isinstance(error, FormatEvidenceError):
                error.copy_observation_to(mapped)
            raise mapped from None
        except sqlite3.Error:
            store.close()
            raise ExistingStoreError("existing_store_unavailable") from None
        except BaseException:
            store.close()
            raise

    @property
    def migration_allowed(self) -> bool:
        return self._migration_allowed

    def _configure_existing(self, *, durable: bool) -> None:
        self._configure_connection(durable=durable)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=3000")

    def _configure_connection(self, *, durable: bool) -> None:
        self.db.row_factory = sqlite3.Row
        if durable:
            # This is a connection policy, not a persistent journal-mode change.
            self.db.execute("PRAGMA synchronous=FULL")
            if self.db.execute("PRAGMA synchronous").fetchone()[0] != 2:
                raise ValueError("store_durability_unsupported")

    def _initialize(self, *, durable: bool) -> None:
        self._configure_connection(durable=durable)
        self.db.executescript(
            """
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            PRAGMA busy_timeout=3000;
        """
            + CORE_SCHEMA
        )
        # The expression is shared with the page predicate/order. The kind prefix
        # lets SQLite choose this partial index over the older updated index.
        self.db.execute(SESSION_DIRECTORY_SCHEMA)
        # Old archives have no insertion sequence. Preserve their existing order once;
        # all subsequent messages use a database sequence, independent of wall time.
        if (
            self.db.execute(
                "SELECT 1 FROM runtime_state WHERE name='message_sequence_v1'"
            ).fetchone()
            is None
        ):
            self.db.execute(
                "INSERT OR IGNORE INTO message_order(message_id,session_id) "
                "SELECT id,json_extract(data,'$.session_id') FROM objects WHERE kind='message' "
                "ORDER BY updated,rowid"
            )
            self.db.execute(
                "INSERT INTO runtime_state(name,value) VALUES('message_sequence_v1','done')"
            )
        self.db.execute(
            "INSERT OR IGNORE INTO runtime_state(name,value) VALUES('store_instance_v1',?)",
            (new_id(),),
        )
        self.db.commit()

    @property
    def instance_id(self) -> str:
        row = self.db.execute(
            "SELECT value FROM runtime_state WHERE name='store_instance_v1'"
        ).fetchone()
        assert row is not None
        return str(row[0])

    def close(self) -> None:
        # A partly opened factory has no connection yet. Once one exists,
        # closing it must succeed before another Runtime may acquire this lock.
        if hasattr(self, "db"):
            self.db.close()
        if self._runtime_lock is not None:
            self._runtime_lock.__exit__()
            self._runtime_lock = None

    def put(self, kind: str, item: dict[str, Any]) -> dict[str, Any]:
        with self.db:
            self._put(kind, item)
        return item

    def _put(self, kind: str, item: dict[str, Any]) -> None:
        """Write inside the caller's transaction; never commit a nested transaction."""
        if kind == "message":
            previous = self.db.execute(
                "SELECT session_id FROM message_order WHERE message_id=?", (item["id"],)
            ).fetchone()
            if previous is not None and previous["session_id"] != item["session_id"]:
                raise ValueError("同一消息不能迁移到另一个会话")
            self.db.execute(
                "INSERT OR IGNORE INTO message_order(message_id,session_id) VALUES(?,?)",
                (item["id"], item["session_id"]),
            )
            item["seq"] = self.db.execute(
                "SELECT seq FROM message_order WHERE message_id=?", (item["id"],)
            ).fetchone()[0]
            # A caller cannot preserve a cursor across edits by replaying its old token.
            item["evidence_revision"] = new_id()
        self.db.execute(
            "INSERT INTO objects VALUES(?,?,?,?) ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data,updated=excluded.updated",
            (kind, item["id"], json.dumps(item, ensure_ascii=False), now()),
        )

    def put_many(self, items: builtins.list[tuple[str, dict[str, Any]]]) -> None:
        with self.db:
            for kind, item in items:
                self._put(kind, item)

    def get(self, kind: str, identifier: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT data FROM objects WHERE kind=? AND id=?", (kind, identifier)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def bounded_object(
        self, kind: str, identifier: str, *, max_bytes: int, strict_json: bool = False
    ) -> dict[str, Any] | None:
        """Point-read complete JSON only after SQLite has checked its byte budget."""
        if type(max_bytes) is not int or not 1 <= max_bytes <= SQLITE_MAX_INTEGER:
            raise ValueError("对象字节预算必须是正整数")
        row = self.db.execute(
            "SELECT length(CAST(data AS BLOB)) AS size,"
            "CASE WHEN typeof(data)='text' AND length(CAST(data AS BLOB))<=? "
            "THEN CAST(data AS BLOB) END AS data FROM objects WHERE kind=? AND id=?",
            (max_bytes, kind, identifier),
        ).fetchone()
        if row is None:
            return None
        if row["size"] > max_bytes:
            raise EvidenceError("output_budget", "完整持久对象超过核查字节预算")
        try:
            raw = row["data"]
            if raw is None:
                raise ValueError
            item = _object(bytes(raw)) if strict_json else json.loads(raw.decode("utf-8"))
            if not isinstance(item, dict) or item.get("id") != identifier:
                raise ValueError
            # Digests and tool output must also be valid UTF-8, including escaped strings.
            json.dumps(item, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
            raise EvidenceError("content_unavailable", "持久对象无法完整核查") from exc
        return item

    def main_recovery_window(
        self, session_id: str, *, before_id: int | None, limit: int
    ) -> builtins.list[int]:
        """Select raw event keys before inspecting their type or JSON."""
        if type(limit) is not int or not 1 <= limit <= _SESSION_RECORD_LIMIT:
            raise ValueError("主运行恢复目录需要有限候选窗口及一个前瞻")
        bounds: tuple[str | int, ...] = (session_id,)
        predicate = ""
        if before_id is not None:
            if type(before_id) is not int or not 1 <= before_id <= SQLITE_MAX_INTEGER:
                raise ValueError("主运行恢复目录续页位置必须是有效正序号")
            predicate = " AND id<?"
            bounds += (before_id,)
        return [
            int(row[0])
            for row in self.db.execute(
                "SELECT id FROM events WHERE session_id=?"
                + predicate
                + " ORDER BY id DESC LIMIT ?",
                (*bounds, limit),
            )
        ]

    def main_recovery_event(
        self, session_id: str, event_id: int, *, max_bytes: int
    ) -> dict[str, Any] | None:
        """Read one event only when its complete type and data fit together."""
        row = self.db.execute(
            "SELECT id,CASE WHEN typeof(created_at) IN ('integer','real') "
            "THEN created_at END AS created_at,"
            "typeof(type) AS type_type,typeof(data) AS data_type,"
            "length(CAST(type AS BLOB))+length(CAST(data AS BLOB)) AS size,"
            "CASE WHEN typeof(type)='text' AND typeof(data)='text' "
            "AND length(CAST(type AS BLOB))+length(CAST(data AS BLOB))<=:budget "
            "THEN CAST(type AS BLOB) END AS type,"
            "CASE WHEN typeof(type)='text' AND typeof(data)='text' "
            "AND length(CAST(type AS BLOB))+length(CAST(data AS BLOB))<=:budget "
            "THEN CAST(data AS BLOB) END AS data "
            "FROM events WHERE id=:event_id AND session_id=:session_id",
            {"budget": max_bytes, "event_id": event_id, "session_id": session_id},
        ).fetchone()
        return dict(row) if row is not None else None

    def main_recovery_run(self, run_id: str, *, max_bytes: int) -> dict[str, Any] | None:
        """Charge complete JSON before parsing; never load the result into Python."""
        row = self.db.execute(
            "SELECT typeof(data) AS data_type,length(CAST(data AS BLOB)) AS size,"
            "CASE WHEN typeof(data)='text' AND length(CAST(data AS BLOB))<=? "
            "THEN CASE WHEN json_valid(data) THEN CASE WHEN json_type(data)='object' "
            "AND NOT EXISTS(SELECT 1 FROM json_each(data) GROUP BY key HAVING count(*)>1) "
            "THEN CAST(json_object('id',json_extract(data,'$.id'),"
            "'session_id',json_extract(data,'$.session_id'),"
            "'status',json_extract(data,'$.status')) AS BLOB) END END END AS metadata "
            "FROM objects WHERE kind='run' AND id=?",
            (max_bytes, run_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def main_recovery_first_input(self, run_id: str, *, max_bytes: int) -> dict[str, Any] | None:
        """Inspect the first indexed ingress row, without skipping a broken first row."""
        size = "+".join(
            f"length(CAST({name} AS BLOB))"
            for name in ("id", "session_id", "state", "run_id", "payload")
        )
        fields = ",".join(
            f"CASE WHEN ({size})<=:budget AND typeof({name})='text' "
            f"THEN CAST({name} AS BLOB) END AS {name}"
            for name in ("id", "session_id", "state", "run_id", "payload")
        )
        row = self.db.execute(
            "SELECT seq,CASE WHEN typeof(delivered_seq)='integer' "
            "THEN delivered_seq END AS delivered_seq,"
            "CASE WHEN typeof(received) IN ('integer','real') THEN received END AS received,("
            + size
            + ") AS size,"
            + fields
            + " FROM ingress WHERE run_id=:run_id ORDER BY seq LIMIT 1",
            {"run_id": run_id, "budget": max_bytes},
        ).fetchone()
        return dict(row) if row is not None else None

    def ingress_audit_window(
        self, *, before_seq: int | None, limit: int
    ) -> Generator[int, None, None]:
        """Seek a finite ingress key window before inspecting any envelope."""
        if type(limit) is not int or not 1 <= limit <= _SESSION_RECORD_LIMIT:
            raise ValueError("入站核查窗口超过既有候选上限")
        if before_seq is not None and (
            type(before_seq) is not int or not 1 <= before_seq <= SQLITE_MAX_INTEGER
        ):
            raise ValueError("入站核查续页位置无效")
        predicate = " WHERE seq<?" if before_seq is not None else ""
        bounds = (before_seq, limit) if before_seq is not None else (limit,)
        with closing(
            self.db.execute(
                "SELECT seq FROM ingress" + predicate + " ORDER BY seq DESC LIMIT ?", bounds
            )
        ) as rows:
            for row in rows:
                yield int(row[0])

    def ingress_audit_probe(
        self,
        main_id: str,
        *,
        seq: int | None = None,
        input_id: str | None = None,
        cached_parents: tuple[str, ...] = (),
        max_bytes: int,
    ) -> dict[str, Any] | None:
        """Size the entire next unit in SQL, returning identities only if it fits.

        The parent lookup is a primary-key point read, with no JSON extraction.
        Cached parents have already consumed this page's raw budget. Even the
        relational identity strings stay in SQLite when the remaining budget
        cannot contain the complete payload, parent and identity working set.
        """
        if type(max_bytes) is not int or not 1 <= max_bytes <= SQLITE_MAX_INTEGER:
            raise ValueError("入站核查字节预算必须是正整数")
        if (seq is None) == (input_id is None) or len(cached_parents) >= _SESSION_RECORD_LIMIT:
            raise ValueError("入站核查定位或父对象缓存无效")
        if seq is not None and (type(seq) is not int or not 1 <= seq <= SQLITE_MAX_INTEGER):
            raise ValueError("入站核查序号无效")
        if input_id is not None and (not isinstance(input_id, str) or not input_id):
            raise ValueError("入站核查主键无效")
        predicate, identifier = ("seq=?", seq) if seq is not None else ("id=?", input_id)
        cached = (
            " OR session_id IN (" + ",".join("?" for _ in cached_parents) + ")"
            if cached_parents
            else ""
        )
        parent_needed = "NOT (session_id=?" + cached + ")"
        query = (
            "WITH candidate AS (SELECT *,typeof(id) AS id_type,"
            "typeof(session_id) AS session_id_type,typeof(state) AS state_type,"
            "length(CAST(id AS BLOB)) AS id_bytes,"
            "length(CAST(session_id AS BLOB)) AS session_id_bytes,"
            "length(CAST(state AS BLOB)) AS state_bytes,"
            "typeof(payload) AS payload_type,length(CAST(payload AS BLOB)) AS payload_bytes,"
            + parent_needed
            + " AS parent_needed FROM ingress WHERE "
            + predicate
            + "), sized AS (SELECT *,"
            "CASE WHEN parent_needed THEN (SELECT length(CAST(data AS BLOB)) "
            "FROM objects WHERE kind='agent' AND objects.id=candidate.session_id) END AS parent_bytes,"
            "CASE WHEN parent_needed THEN (SELECT typeof(data) FROM objects "
            "WHERE kind='agent' AND objects.id=candidate.session_id) END AS parent_type "
            "FROM candidate), unit AS (SELECT *,"
            "id_bytes+session_id_bytes+state_bytes+payload_bytes+coalesce(parent_bytes,0) "
            "AS required_bytes FROM sized) SELECT seq,id_type,session_id_type,state_type,"
            "id_bytes,session_id_bytes,state_bytes,payload_type,payload_bytes,"
            "parent_needed,parent_bytes,parent_type,required_bytes,"
            "CASE WHEN required_bytes<=? THEN CAST(id AS BLOB) END AS id,"
            "CASE WHEN required_bytes<=? THEN CAST(session_id AS BLOB) END AS session_id,"
            "CASE WHEN required_bytes<=? THEN CAST(state AS BLOB) END AS state,"
            "CASE WHEN typeof(received) IN ('integer','real') THEN received END AS received,"
            "typeof(delivered_seq) AS delivered_type,"
            "CASE WHEN typeof(delivered_seq)='integer' THEN delivered_seq END AS delivered_seq "
            "FROM unit"
        )
        with closing(
            self.db.execute(
                query, (main_id, *cached_parents, identifier, max_bytes, max_bytes, max_bytes)
            )
        ) as rows:
            row = rows.fetchone()
            return dict(row) if row is not None else None

    def ingress_audit_bytes(
        self, seq: int, *, parent: bool = False, max_bytes: int
    ) -> bytes | None:
        """Read complete original bytes after a SQL byte gate; never parse a prefix."""
        if type(seq) is not int or not 1 <= seq <= SQLITE_MAX_INTEGER:
            raise ValueError("入站核查序号无效")
        if type(max_bytes) is not int or not 1 <= max_bytes <= SQLITE_MAX_INTEGER:
            raise ValueError("入站核查字节预算必须是正整数")
        column, source = (
            (
                "data",
                "objects WHERE kind='agent' AND id=(SELECT session_id FROM ingress WHERE seq=?)",
            )
            if parent
            else ("payload", "ingress WHERE seq=?")
        )
        with closing(
            self.db.execute(
                f"SELECT typeof({column}) AS storage_type,length(CAST({column} AS BLOB)) AS size,"
                f"CASE WHEN typeof({column})='text' AND length(CAST({column} AS BLOB))<=? "
                f"THEN CAST({column} AS BLOB) END AS data FROM {source}",
                (max_bytes, seq),
            )
        ) as rows:
            row = rows.fetchone()
        if row is None:
            return None
        if type(row["size"]) is not int:
            raise EvidenceError("content_unavailable", "入站核查对象无法完整读取")
        if row["size"] > max_bytes:
            raise EvidenceError("output_budget", "完整入站核查对象超过字节预算")
        raw = row["data"]
        if row["storage_type"] != "text" or not isinstance(raw, bytes):
            raise EvidenceError("content_unavailable", "入站核查对象无法完整读取")
        return raw

    def commitment_directory_window(
        self, *, before_id: str | None, limit: int, key_bytes: int
    ) -> Generator[dict[str, Any], None, None]:
        """Stream a finite raw-key seek; gate each complete key inside SQLite."""
        if type(limit) is not int or not 1 <= limit <= _CONTINUATION_RECORD_LIMIT:
            raise ValueError("账本目录窗口超过既有候选上限")
        if type(key_bytes) is not int or not 1 <= key_bytes <= SQLITE_MAX_INTEGER:
            raise ValueError("账本目录主键字节预算必须是正整数")
        predicate = ""
        bounds: tuple[str, ...] = ()
        if before_id is not None:
            if not isinstance(before_id, str) or not before_id:
                raise ValueError("账本目录续页位置必须是完整主键")
            predicate = " AND objects.id<?"
            bounds = (before_id,)
        # No JSON projection or status filter precedes the finite key window.
        # Yielding keeps only the current bounded key in Python, even when the
        # configured candidate cap is larger than the public item page.
        rows = self.db.execute(
            "SELECT CASE WHEN typeof(id)='text' AND length(CAST(id AS BLOB)) BETWEEN 1 AND ? "
            "THEN CAST(id AS BLOB) END AS id FROM objects WHERE kind='commitment'"
            + predicate
            + " ORDER BY objects.id DESC LIMIT ?",
            (key_bytes, *bounds, limit),
        )
        try:
            for row in rows:
                yield dict(row)
        finally:
            rows.close()

    def message_evidence_window(
        self,
        session_id: str,
        *,
        limit: int,
        metadata_bytes: int,
        through_seq: int | None = None,
        before_seq: int | None = None,
    ) -> builtins.list[dict[str, Any]]:
        """Seek raw mappings first; optional sequence bounds never filter on JSON."""
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("消息窗口需要明确的非空会话身份")
        return self._message_mapping_window(
            session_id,
            limit=limit,
            metadata_bytes=metadata_bytes,
            through_seq=through_seq,
            before_seq=before_seq,
        )

    def history_evidence_window(
        self,
        *,
        limit: int,
        metadata_bytes: int,
        through_seq: int | None = None,
        before_seq: int | None = None,
    ) -> builtins.list[dict[str, Any]]:
        """Seek one global raw mapping window, before any scope or JSON inspection."""
        return self._message_mapping_window(
            None,
            limit=limit,
            metadata_bytes=metadata_bytes,
            through_seq=through_seq,
            before_seq=before_seq,
        )

    def _message_mapping_window(
        self,
        session_id: str | None,
        *,
        limit: int,
        metadata_bytes: int,
        through_seq: int | None,
        before_seq: int | None,
    ) -> builtins.list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= _SESSION_RECORD_LIMIT:
            raise ValueError("消息窗口需要 1–101 条映射")
        if type(metadata_bytes) is not int or not 1 <= metadata_bytes <= SQLITE_MAX_INTEGER:
            raise ValueError("映射字节预算必须是正整数")
        predicate = " WHERE session_id=?" if session_id is not None else " WHERE 1=1"
        arguments: tuple[str | int, ...] = (session_id,) if session_id is not None else ()
        if through_seq is not None:
            if type(through_seq) is not int or not 0 <= through_seq <= SQLITE_MAX_INTEGER:
                raise ValueError("映射上界必须是有效的非负序号")
            predicate += " AND seq<=?"
            arguments += (through_seq,)
        if before_seq is not None:
            if type(before_seq) is not int or not 1 <= before_seq <= SQLITE_MAX_INTEGER:
                raise ValueError("映射续页位置必须是有效的正序号")
            predicate += " AND seq<?"
            arguments += (before_seq,)
        session_column = (
            "CASE WHEN typeof(session_id)='text' "
            "AND length(CAST(session_id AS BLOB)) BETWEEN 1 AND ? "
            "THEN CAST(session_id AS BLOB) END AS session_id,"
            if session_id is None
            else ""
        )
        metadata_arguments = (metadata_bytes,) * (2 if session_id is None else 1)
        rows = self.db.execute(
            "SELECT seq," + session_column + "CASE WHEN typeof(message_id)='text' "
            "AND length(CAST(message_id AS BLOB)) BETWEEN 1 AND ? "
            "THEN CAST(message_id AS BLOB) END "
            "AS message_id FROM message_order" + predicate + " ORDER BY seq DESC LIMIT ?",
            (*metadata_arguments, *arguments, limit),
        )
        mappings: builtins.list[dict[str, Any]] = []
        for row in rows:
            mapping = dict(row)
            for name in ("session_id", "message_id") if session_id is None else ("message_id",):
                raw = mapping[name]
                try:
                    mapping[name] = raw.decode("utf-8") if raw is not None else None
                except UnicodeError:
                    mapping[name] = None
            mappings.append(mapping)
        return mappings

    def list(self, kind: str, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT data FROM objects WHERE kind=? ORDER BY updated DESC, rowid DESC LIMIT ?",
            (kind, limit),
        ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def next_idle_session(self, *, inactive_before: float, after_id: str) -> tuple[str, str] | None:
        row = self.db.execute(
            "SELECT id,json_extract(data,'$.role') AS role FROM objects "
            "WHERE kind='session' AND id>? AND json_extract(data,'$.status') IN ('idle','paused') "
            f"AND coalesce(({_SESSION_RECORD_UPDATED}),({_SESSION_RECORD_CREATED}))<=? "
            "AND NOT EXISTS (SELECT 1 FROM ingress WHERE session_id=objects.id AND state='pending') "
            "AND (SELECT o.updated FROM message_order m JOIN objects o "
            "ON o.kind='message' AND o.id=m.message_id WHERE m.session_id=objects.id "
            "ORDER BY m.seq DESC LIMIT 1)<=? ORDER BY id LIMIT 1",
            (after_id, inactive_before, inactive_before),
        ).fetchone()
        return (row["id"], row["role"] or "main") if row is not None else None

    def session_record_rows(
        self,
        *,
        query: str,
        after: tuple[int | float, str] | None,
        limit: int,
        metadata_bytes: int,
    ) -> Generator[dict[str, Any], None, None]:
        """Yield creation-ordered metadata without loading whole session JSON in Python."""
        if type(limit) is not int or not 1 <= limit <= _SESSION_RECORD_LIMIT:
            raise ValueError("记录目录查询需要 1–101 条的有界窗口")
        if type(metadata_bytes) is not int or metadata_bytes < 1:
            raise ValueError("记录目录元数据字节预算必须是正整数")
        metadata_bytes = min(metadata_bytes, SQLITE_MAX_INTEGER)
        predicate = ""
        bounds: tuple[int | float | str, ...] = ()
        if after is not None:
            # The scalar bound lets SQLite seek the expression index; the tuple
            # keeps ties strict without depending on the anchor row still existing.
            predicate = (
                f"AND ({_SESSION_RECORD_SORT})<=? AND (({_SESSION_RECORD_SORT}),objects.id)<(?,?) "
            )
            bounds = (after[0], *after)
        columns = [
            "substr(CAST(id AS BLOB),1,min(?,length(CAST(id AS BLOB)))) AS id",
            "length(CAST(id AS BLOB)) AS id_bytes",
            f"({_SESSION_RECORD_CREATED}) AS created_at",
            f"({_SESSION_RECORD_UPDATED}) AS updated_at",
            f"({_SESSION_RECORD_SORT}) AS sort_created_at",
        ]
        for field in ("title", "status"):
            value = f"json_extract(data,'$.{field}')"
            columns.extend(
                (
                    f"json_type(data,'$.{field}') AS {field}_type",
                    f"CASE WHEN json_type(data,'$.{field}')='text' THEN "
                    f"coalesce(substr(CAST({value} AS BLOB),1,"
                    f"min(?,length(CAST({value} AS BLOB)))),x'') "
                    f"END AS {field}",
                    f"length(CAST({value} AS BLOB)) AS {field}_bytes",
                )
            )
        cursor = self.db.execute(
            "SELECT "
            + ",".join(columns)
            + " FROM objects WHERE kind='session' "
            + f"AND (?='' OR instr(lower({_SESSION_RECORD_TITLE}),lower(?))>0) "
            + predicate
            + f"ORDER BY ({_SESSION_RECORD_SORT}) DESC,objects.id DESC LIMIT ?",
            (metadata_bytes, metadata_bytes, metadata_bytes, query, query, *bounds, limit),
        )
        try:
            for row in cursor:
                yield dict(row)
        finally:
            cursor.close()

    def notification_history_index(self) -> bool:
        """Check the optional derived DDL; reads never create or repair it."""
        maximum = len(NOTIFICATION_DIRECTORY_SCHEMA.encode("utf-8"))
        with closing(self.db.cursor()) as cursor:
            row = cursor.execute(
                "SELECT type,CASE WHEN length(CAST(sql AS BLOB))<=? "
                "THEN CAST(sql AS BLOB) END AS sql FROM main.sqlite_schema "
                "WHERE name='notifications_created_directory' LIMIT 1",
                (maximum,),
            ).fetchone()
        return (
            row is not None
            and row["type"] == "index"
            and row["sql"] == NOTIFICATION_DIRECTORY_SCHEMA.replace(" IF NOT EXISTS", "").encode()
        )

    def prepare_notification_history(self, *, limits: ExistingStoreLimits | None = None) -> None:
        """Explicit owned activation only: prepare an optional index with bounded SQL work.

        Failure must leave the ordinary objects4 contract and connection usable;
        the directory then reports unavailable while exact-ID reads still work.
        """
        limits = limits or ExistingStoreLimits()
        if self._runtime_lock is None or self.format_state is None or self.db.in_transaction:
            raise EvidenceError(
                "notification_directory_unavailable", "通知目录索引准备需要已准入的独占写入者"
            )
        self._runtime_lock.check()
        self.revalidate_format()
        deadline = monotonic() + limits.seconds
        interval = min(100, limits.vm_steps)
        steps = 0
        begun = installed = False
        timeout = int(self.db.execute("PRAGMA busy_timeout").fetchone()[0])

        def progress() -> int:
            nonlocal steps
            steps += interval
            return int(steps >= limits.vm_steps or monotonic() >= deadline)

        try:
            self.db.set_progress_handler(progress, interval)
            installed = True
            self.db.execute(f"PRAGMA busy_timeout={min(timeout, int(limits.seconds * 1000))}")
            if self.notification_history_index():
                return
            if self.db.execute(
                "SELECT 1 FROM main.sqlite_schema WHERE name='notifications_created_directory' LIMIT 1"
            ).fetchone():
                raise EvidenceError(
                    "notification_directory_unavailable", "同名通知目录索引不符合声明，未自动修复"
                )
            self.db.execute("BEGIN")
            begun = True
            self.db.execute(NOTIFICATION_DIRECTORY_SCHEMA)
            if monotonic() >= deadline or not self.notification_history_index():
                raise EvidenceError(
                    "notification_directory_unavailable", "通知目录索引未在预算内完整准备"
                )
            self.db.commit()
        except sqlite3.Error as exc:
            raise EvidenceError(
                "notification_directory_unavailable", "通知目录索引准备超过预算或本地不可用"
            ) from exc
        finally:
            if installed:
                self.db.set_progress_handler(None, 0)
            if begun and self.db.in_transaction:
                self.db.rollback()
            self.db.execute(f"PRAGMA busy_timeout={timeout}")

    def notification_directory_rows(
        self,
        *,
        after: tuple[int | float, str] | None,
        limit: int,
        key_bytes: int,
    ) -> Generator[dict[str, Any], None, None]:
        """Seek a fixed raw candidate window before JSON inspection or unread filtering."""
        if type(limit) is not int or not 1 <= limit <= _SESSION_RECORD_LIMIT:
            raise ValueError("通知目录需要至多 100 个候选和一个前瞻")
        if type(key_bytes) is not int or not 1 <= key_bytes <= SQLITE_MAX_INTEGER:
            raise ValueError("通知目录 ID 字节预算必须是正整数")
        chronological = f"({NOTIFICATION_RECORD_SORT}) DESC,objects.id DESC"
        windows: builtins.list[tuple[str, tuple[int | float | str, ...], str]] = [
            ("", (), chronological)
        ]
        if after is not None:
            # Seek both indexed columns in the equal-time group first. A tuple
            # inequality alone can leave SQLite scanning all earlier IDs in a
            # large tie (including every unknown timestamp) on every next page.
            # In that equality window, order only the actual ID index column:
            # repeating the constant complex expression can force a temp sort.
            windows = [
                (
                    f"AND ({NOTIFICATION_RECORD_SORT})=? AND objects.id<? ",
                    after,
                    "objects.id DESC",
                ),
                (f"AND ({NOTIFICATION_RECORD_SORT})<? ", (after[0],), chronological),
            ]
        remaining = limit
        for predicate, bounds, ordering in windows:
            cursor = self.db.execute(
                "SELECT CASE WHEN length(CAST(objects.id AS BLOB))<=? "
                "THEN CAST(objects.id AS BLOB) END AS id,"
                f"({NOTIFICATION_RECORD_SORT}) AS sort_created_at "
                "FROM objects INDEXED BY notifications_created_directory "
                "WHERE kind='notification' " + predicate + f"ORDER BY {ordering} LIMIT ?",
                (key_bytes, *bounds, remaining),
            )
            try:
                for row in cursor:
                    remaining -= 1
                    yield dict(row)
            finally:
                cursor.close()
            if not remaining:
                return

    def notification_record_bytes(
        self, identifier: str, *, max_bytes: int
    ) -> dict[str, Any] | None:
        """Read an exact-ID raw JSON only when SQLite proves its complete byte bound."""
        if type(max_bytes) is not int or not 1 <= max_bytes <= SQLITE_MAX_INTEGER:
            raise ValueError("通知原文核查字节预算必须是正整数")
        row = self.db.execute(
            "SELECT typeof(data) AS storage_type,length(CAST(data AS BLOB)) AS size,"
            "CASE WHEN typeof(data)='text' AND length(CAST(data AS BLOB))<=? "
            "THEN CAST(data AS BLOB) END AS raw FROM objects WHERE kind='notification' AND id=?",
            (max_bytes, identifier),
        ).fetchone()
        return dict(row) if row is not None else None

    def continuation_rows(
        self,
        main_id: str,
        *,
        after_rowid: int,
        limit: int,
        metadata_bytes: int,
    ) -> Generator[dict[str, Any], None, None]:
        """Limit the indexed parent window before projecting agent/run metadata."""
        if type(after_rowid) is not int or not 0 <= after_rowid <= SQLITE_MAX_INTEGER:
            raise ValueError("延续目录行游标必须是有效非负整数")
        if type(limit) is not int or not 1 <= limit <= _CONTINUATION_RECORD_LIMIT:
            raise ValueError("延续目录需要有限候选窗口及一个前瞻")
        if type(metadata_bytes) is not int or not 1 <= metadata_bytes <= SQLITE_MAX_INTEGER:
            raise ValueError("延续目录元数据字节预算必须是正整数")
        columns = [
            "a.rowid AS rowid",
            "typeof(a.id) AS agent_key_type",
            "length(CAST(a.id AS BLOB)) AS agent_key_bytes",
            "CASE WHEN typeof(a.id)='text' AND length(CAST(a.id AS BLOB))<=:budget "
            "THEN CAST(a.id AS BLOB) END AS agent_key",
            "CASE WHEN json_type(a.data,'$.status')='text' "
            "AND json_extract(a.data,'$.status') IN "
            "('queued','running','paused','interrupted','cancelled','failed') "
            "THEN CAST(json_extract(a.data,'$.status') AS BLOB) END AS status",
        ]
        for field, name in (
            ("id", "agent_id"),
            ("session_id", "session_id"),
            ("run_id", "run_id"),
            ("commitment_id", "commitment_id"),
        ):
            field_type = f"json_type(a.data,'$.{field}')"
            value = f"json_extract(a.data,'$.{field}')"
            columns.extend(
                (
                    f"({field_type}) AS {name}_type",
                    f"length(CAST(({value}) AS BLOB)) AS {name}_bytes",
                    f"CASE WHEN ({field_type})='text' "
                    f"AND length(CAST(({value}) AS BLOB))<=:budget "
                    f"THEN CAST(({value}) AS BLOB) END AS {name}",
                )
            )
        for field in ("generation", "completion_revision"):
            value = f"json_extract(a.data,'$.{field}')"
            columns.append(
                f"CASE WHEN json_type(a.data,'$.{field}')='integer' "
                f"AND typeof({value})='integer' AND {value}>=0 AND {value}<:max_integer "
                f"THEN {value} END AS {field}"
            )
        cursor = self.db.execute(
            "WITH candidates AS (SELECT "
            + ",".join(columns)
            + " FROM objects a WHERE kind='agent' "
            "AND json_extract(data,'$.parent_id')=:main_id "
            "AND rowid>:after_rowid ORDER BY rowid LIMIT :limit) "
            "SELECT a.*,CASE WHEN json_valid(r.data) THEN CASE "
            "WHEN json_type(r.data,'$.id')='text' "
            "AND json_extract(r.data,'$.id')=r.id "
            "AND json_type(r.data,'$.session_id')='text' "
            "AND CAST(json_extract(r.data,'$.session_id') AS BLOB)=a.session_id "
            "THEN 1 ELSE 0 END ELSE 0 END AS run_associated"
            + " FROM candidates a LEFT JOIN objects r ON r.kind='run' "
            "AND r.id=CAST(a.run_id AS TEXT) ORDER BY a.rowid",
            {
                "main_id": main_id,
                "after_rowid": after_rowid,
                "limit": limit,
                "budget": metadata_bytes,
                "max_integer": SQLITE_MAX_INTEGER,
            },
        )
        try:
            for row in cursor:
                yield dict(row)
        finally:
            cursor.close()

    def attachment_record_rows(
        self, *, before_id: str | None, limit: int, metadata_bytes: int
    ) -> Generator[dict[str, Any], None, None]:
        """Seek the attachment primary key before reading a bounded metadata window."""
        if type(limit) is not int or not 1 <= limit <= _ATTACHMENT_RECORD_LIMIT:
            raise ValueError("附件目录查询需要 1–201 条的有界窗口")
        if type(metadata_bytes) is not int or metadata_bytes < 1:
            raise ValueError("附件目录元数据字节预算必须是正整数")
        predicate = "AND id<? " if before_id is not None else ""
        bounds = (before_id,) if before_id is not None else ()
        # Do not filter JSON before LIMIT: a rare match would scan the whole
        # directory. Nor parse unbounded JSON inside SQLite to project fields.
        cursor = self.db.execute(
            "SELECT substr(CAST(id AS BLOB),1,33) AS id,"
            "length(CAST(id AS BLOB)) AS id_bytes,"
            "substr(CAST(data AS BLOB),1,min(?,length(CAST(data AS BLOB)))) AS metadata,"
            "length(CAST(data AS BLOB)) AS metadata_bytes "
            "FROM objects WHERE kind='attachment' " + predicate + "ORDER BY id DESC LIMIT ?",
            (min(metadata_bytes, SQLITE_MAX_INTEGER), *bounds, limit),
        )
        try:
            for row in cursor:
                yield dict(row)
        finally:
            cursor.close()

    @staticmethod
    def _lifecycle_page(after_id: str, limit: int) -> None:
        if (
            not isinstance(after_id, str)
            or type(limit) is not int
            or not 1 <= limit <= _LIFECYCLE_PAGE_SIZE
        ):
            raise ValueError(f"生命周期查询需要字符串游标和 1–{_LIFECYCLE_PAGE_SIZE} 的分页数量")

    def unfinished_object_ids(
        self,
        kind: LifecycleKind,
        *,
        after_id: str = "",
        limit: int = _LIFECYCLE_PAGE_SIZE,
        workflow_id: str | None = None,
    ) -> builtins.list[str]:
        """Select the unfinished scope before paging, without materializing its bodies."""
        self._lifecycle_page(after_id, limit)
        if kind not in _LIFECYCLE_KINDS or (workflow_id is not None and kind != "workflow_run"):
            raise ValueError("生命周期类型或工作流筛选无效")
        scope = "AND json_extract(data,'$.workflow_id')=? " if workflow_id is not None else ""
        values: tuple[Any, ...] = (kind, after_id)
        if workflow_id is not None:
            values += (workflow_id,)
        rows = self.db.execute(
            "SELECT id FROM objects WHERE "
            + _UNFINISHED_LIFECYCLE
            + "AND kind=? AND id>? "
            + scope
            + "ORDER BY id LIMIT ?",
            (*values, limit),
        ).fetchall()
        return [str(row["id"]) for row in rows]

    def workflow_child_ids(
        self, parent_run_id: str, *, after_id: str = "", limit: int = _LIFECYCLE_PAGE_SIZE
    ) -> builtins.list[str]:
        """Page every child of one exact execution, including completed children."""
        self._lifecycle_page(after_id, limit)
        rows = self.db.execute(
            "SELECT id FROM objects WHERE kind='workflow_run' "
            "AND json_extract(data,'$.parent_run_id')=? AND id>? ORDER BY id LIMIT ?",
            (parent_run_id, after_id, limit),
        ).fetchall()
        return [str(row["id"]) for row in rows]

    def has_unfinished_workflow(self, workflow_id: str) -> bool:
        return bool(self.unfinished_object_ids("workflow_run", workflow_id=workflow_id, limit=1))

    def workflow_run_summary(self, identifier: str) -> dict[str, Any] | None:
        """Read management metadata without loading node prompts, results or tool data."""
        row = self.db.execute(
            "SELECT id,json_extract(data,'$.workflow_id') AS workflow_id,"
            "json_extract(data,'$.name') AS name,json_extract(data,'$.status') AS status,"
            "json_extract(data,'$.created_at') AS created_at,"
            "json_extract(data,'$.updated_at') AS updated_at "
            "FROM objects WHERE kind='workflow_run' AND id=?",
            (identifier,),
        ).fetchone()
        return dict(row) if row is not None else None

    def delete(self, kind: str, identifier: str) -> bool:
        with self.db:
            return bool(
                self.db.execute(
                    "DELETE FROM objects WHERE kind=? AND id=?", (kind, identifier)
                ).rowcount
            )

    def event(
        self,
        event_type: str,
        data: dict[str, Any],
        session_id: str | None = None,
        *,
        objects: builtins.list[tuple[str, dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        with self.db:
            return self._event(event_type, data, session_id, objects=objects)

    def _event(
        self,
        event_type: str,
        data: dict[str, Any],
        session_id: str | None = None,
        *,
        objects: builtins.list[tuple[str, dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Append inside the caller's transaction without an intermediate commit."""
        created = now()
        for kind, item in objects or []:
            self._put(kind, item)
        cursor = self.db.execute(
            "INSERT INTO events(type,session_id,data,created_at) VALUES(?,?,?,?)",
            (event_type, session_id, json.dumps(data, ensure_ascii=False), created),
        )
        return {
            "id": cursor.lastrowid,
            "type": event_type,
            "session_id": session_id,
            "data": data,
            "created_at": created,
        }

    def event_position(self) -> int:
        """Read the latest durable event ID without loading any event payload."""
        return int(self.db.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0])

    def events(
        self, after: int = 0, session_id: str | None = None, limit: int = 500
    ) -> builtins.list[dict[str, Any]]:
        if session_id:
            rows = self.db.execute(
                "SELECT * FROM events WHERE id>? AND session_id=? ORDER BY id LIMIT ?",
                (after, session_id, limit),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (after, limit)
            ).fetchall()
        return [{**dict(row), "data": json.loads(row["data"])} for row in rows]

    def team_completions(
        self, session_id: str, after: int, *, limit: int = 1
    ) -> builtins.list[dict[str, Any]]:
        """Read a bounded revision prefix using the partial completion index."""
        rows = self.db.execute(
            "SELECT * FROM events WHERE type='team.finished' AND session_id=? "
            "AND json_extract(data,'$.completion_revision')>? "
            "ORDER BY json_extract(data,'$.completion_revision') LIMIT ?",
            (session_id, after, max(0, limit)),
        ).fetchall()
        return [{**dict(row), "data": json.loads(row["data"])} for row in rows]

    def recent_events(self, session_id: str, limit: int = 3000) -> builtins.list[dict[str, Any]]:
        """Return the newest session events in chronological order for initial display."""
        rows = self.db.execute(
            "SELECT * FROM events WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (session_id, max(0, limit)),
        ).fetchall()
        return [{**dict(row), "data": json.loads(row["data"])} for row in reversed(rows)]

    def add_message(self, session_id: str, role: str, content: str, **extra: Any) -> dict[str, Any]:
        message = self._message(session_id, role, content, **extra)
        self.put("message", message)
        return message

    def complete_message(self, session_id: str, content: str, **extra: Any) -> dict[str, Any]:
        """Commit a model response and the consumer wakeup evidence as one fact."""
        message = self._message(session_id, "assistant", content, **extra)
        self.event(
            "message.completed", {"message": message}, session_id, objects=[("message", message)]
        )
        return message

    @staticmethod
    def _message(session_id: str, role: str, content: str, **extra: Any) -> dict[str, Any]:
        message = {
            "id": new_id(),
            "session_id": session_id,
            "role": role,
            "content": content,
            "created_at": now(),
            **extra,
        }
        return message

    def messages(
        self, session_id: str, *, after: int = 0, limit: int = 1000
    ) -> builtins.list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT o.data,m.seq FROM message_order m JOIN objects o "
            "ON o.kind='message' AND o.id=m.message_id "
            "WHERE m.session_id=? AND m.seq>? ORDER BY m.seq DESC LIMIT ?",
            (session_id, after, max(0, limit)),
        ).fetchall()
        return [{**json.loads(row["data"]), "seq": row["seq"]} for row in reversed(rows)]

    def message_previews(
        self, session_id: str, *, limit: int = 5, max_chars: int = 1000
    ) -> builtins.list[dict[str, Any]]:
        """Project small display records in SQL, without loading native blocks or images."""
        max_chars = max(0, max_chars)
        rows = self.db.execute(
            "SELECT o.id,m.seq,json_extract(o.data,'$.role') AS role,"
            "json_extract(o.data,'$.created_at') AS created_at,"
            "substr(CAST(json_extract(o.data,'$.content') AS BLOB),1,?) AS preview,"
            "length(CAST(json_extract(o.data,'$.content') AS BLOB)) AS content_bytes "
            "FROM message_order m JOIN objects o ON o.kind='message' AND o.id=m.message_id "
            "WHERE m.session_id=? ORDER BY m.seq DESC LIMIT ?",
            (max_chars * 4 + 1, session_id, max(0, limit)),
        ).fetchall()
        result: builtins.list[dict[str, Any]] = []
        for row in reversed(rows):
            # UTF-8 needs at most four bytes per code point. Ignore only an
            # incomplete final code point; BLOB slicing also preserves embedded NUL.
            raw = bytes(row["preview"] or b"")
            text = raw.decode("utf-8", errors="ignore")
            result.append(
                {
                    **{key: row[key] for key in ("id", "seq", "role", "created_at")},
                    "content": text[:max_chars],
                    "truncated": row["content_bytes"] > len(raw) or len(text) > max_chars,
                }
            )
        return result

    def message_prefix(
        self,
        session_id: str,
        *,
        after: int = 0,
        through: int | None = None,
        limit: int = 1000,
        max_chars: int | None = None,
    ) -> builtins.list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT o.data,m.seq FROM message_order m JOIN objects o "
            "ON o.kind='message' AND o.id=m.message_id WHERE m.session_id=? "
            "AND m.seq>? AND (? IS NULL OR m.seq<=?) ORDER BY m.seq LIMIT ?",
            (session_id, after, through, through, limit),
        )
        result: builtins.list[dict[str, Any]] = []
        total = 0
        for row in rows:
            record = {**json.loads(row["data"]), "seq": row["seq"]}
            size = message_text_size(record)
            if max_chars is not None and result and total + size > max_chars:
                break
            total += size
            result.append(record)
        return result

    def message_evidence_directory(
        self,
        session_id: str,
        *,
        after: int,
        limit: int,
        preview_bytes: int,
        metadata_bytes: int,
    ) -> Generator[dict[str, Any], None, None]:
        """Yield bounded SQL projections, without decoding native blocks or media in Python."""
        cursor = self.db.execute(
            "SELECT " + _EVIDENCE_COLUMNS + _EVIDENCE_FROM + "AND m.seq>? ORDER BY m.seq LIMIT ?",
            (
                1,
                preview_bytes,
                *([metadata_bytes] * len(_EVIDENCE_METADATA)),
                session_id,
                after,
                limit,
            ),
        )
        try:
            for row in cursor:
                yield dict(row)
        finally:
            cursor.close()

    def channel_history_rows(
        self,
        session_id: str,
        *,
        name: str,
        account_id: str,
        owner_id: str,
        before_seq: int | None,
        limit: int,
        metadata_bytes: int,
    ) -> Generator[dict[str, Any], None, None]:
        """Take one indexed input window, then prove its exact private-chat scope."""
        if type(limit) is not int or not 1 <= limit <= _SESSION_RECORD_LIMIT:
            raise ValueError("渠道历史需要 1–101 条的有限候选窗口")
        if type(metadata_bytes) is not int or not 1 <= metadata_bytes <= SQLITE_MAX_INTEGER:
            raise ValueError("渠道历史元数据字节预算必须是正整数")
        if before_seq is not None and (
            type(before_seq) is not int or not 1 <= before_seq <= SQLITE_MAX_INTEGER
        ):
            raise ValueError("渠道历史序列游标无效")

        def private_route(data: str, path: str) -> str:
            return " AND ".join(
                f"json_type({data},'$.{path}.{field}')='text' "
                f"AND json_extract({data},'$.{path}.{field}')={value}"
                for field, value in (
                    ("name", ":name"),
                    ("account_id", ":account_id"),
                    ("sender_id", ":owner_id"),
                    ("target", ":owner_id"),
                    ("kind", "'private'"),
                )
            )

        def owner_input(data: str, key: str) -> str:
            return (
                f"json_type({data},'$.id')='text' AND json_extract({data},'$.id')={key} "
                f"AND json_type({data},'$.session_id')='text' "
                f"AND (json_extract({data},'$.session_id')=:session_id OR ("
                f"json_extract({data},'$.channel_ownership.main_id')=:session_id "
                f"AND json_extract({data},'$.channel_ownership.agent_id')=json_extract({data},'$.session_id') "
                f"AND EXISTS(SELECT 1 FROM objects child WHERE child.kind='agent' "
                f"AND child.id=json_extract({data},'$.session_id') "
                f"AND json_extract(child.data,'$.parent_id')=:session_id))) "
                f"AND json_extract({data},'$.role')='user' "
                f"AND json_extract({data},'$.source')=:source "
                f"AND json_extract({data},'$.principal')='owner' "
                f"AND ({private_route(data, 'route')}) "
                f"AND (json_type({data},'$.route.reply_to') IS NULL "
                f"OR (json_type({data},'$.route.reply_to')='text' "
                f"AND length(json_extract({data},'$.route.reply_to'))>0))"
            )

        incoming = owner_input("o.data", "o.message_key")
        # Reuse the evidence projection with a zero-byte content window. The CTE
        # supplies an already byte-gated ID and valid JSON, including broken rows.
        evidence_columns = (
            _EVIDENCE_COLUMNS.replace("m.seq", "o.seq")
            .replace("?", "1", 1)
            .replace("?", "0", 1)
            .replace("?", ":budget")
        )
        columns = (
            evidence_columns
            + ",o.id_type,o.id_bytes,"
            + "json_extract(o.data,'$.session_id') AS actual_session_id,"
            + f"CASE WHEN ({incoming}) THEN 'user' END AS channel_role,"
            "CASE WHEN json_type(o.data,'$.created_at') IN ('integer','real') "
            "THEN json_extract(o.data,'$.created_at') END AS created_at,"
            "json_type(o.data,'$.route.reply_to') AS platform_message_id_type,"
            "length(CAST(json_extract(o.data,'$.route.reply_to') AS BLOB)) "
            "AS platform_message_id_bytes,"
            "CASE WHEN json_type(o.data,'$.route.reply_to')='text' "
            "THEN substr(CAST(json_extract(o.data,'$.route.reply_to') AS BLOB),1,"
            "min(:budget,length(CAST(json_extract(o.data,'$.route.reply_to') AS BLOB)))) "
            "END AS platform_message_id"
        )
        delegated = (
            self.db.execute(
                "SELECT 1 FROM objects WHERE kind='channel_ownership' "
                "AND json_extract(data,'$.main_id')=? LIMIT 1",
                (session_id,),
            ).fetchone()
            is not None
        )
        # Once delegation has existed, a bounded global sequence window also
        # includes its original child sessions. Nonmatching records consume the
        # page; neither history bodies nor a second conversation are copied.
        candidate_scope = "" if delegated else "session_id=:session_id AND "
        cursor = self.db.execute(
            "WITH candidates AS (SELECT seq,message_id FROM message_order "
            "WHERE "
            + candidate_scope
            + ("seq<:before_seq " if before_seq is not None else "1=1 ")
            + "ORDER BY seq DESC LIMIT :limit),records AS ("
            "SELECT m.seq,m.message_id AS message_key,typeof(m.message_id) AS id_type,"
            "length(CAST(m.message_id AS BLOB)) AS id_bytes,"
            "CASE WHEN typeof(m.message_id)='text' "
            "AND length(CAST(m.message_id AS BLOB))<=:budget "
            "THEN CAST(m.message_id AS BLOB) END AS id,"
            "CASE WHEN json_valid(v.data) THEN v.data ELSE '{}' END AS data "
            "FROM candidates m LEFT JOIN objects v ON v.kind='message' "
            "AND v.id=m.message_id) SELECT " + columns + " FROM records o ORDER BY o.seq DESC",
            {
                "session_id": session_id,
                "name": name,
                "account_id": account_id,
                "owner_id": owner_id,
                "source": f"channel:{name}:{account_id}",
                "before_seq": before_seq,
                "limit": limit,
                "budget": metadata_bytes,
            },
        )
        try:
            for row in cursor:
                yield dict(row)
        finally:
            cursor.close()

    def channel_delivery_rows(
        self,
        *,
        name: str,
        account_id: str,
        owner_id: str,
        before_rowid: int | None,
        limit: int,
        metadata_bytes: int,
    ) -> Generator[dict[str, Any], None, None]:
        """Classify a finite outbox rowid window without exporting payloads or routes."""
        if type(limit) is not int or not 1 <= limit <= _SESSION_RECORD_LIMIT:
            raise ValueError("渠道投递历史需要 1–101 条的有限候选窗口")
        if type(metadata_bytes) is not int or not 1 <= metadata_bytes <= SQLITE_MAX_INTEGER:
            raise ValueError("渠道投递元数据字节预算必须是正整数")
        if before_rowid is not None and (
            type(before_rowid) is not int or not 1 <= before_rowid <= SQLITE_MAX_INTEGER
        ):
            raise ValueError("渠道投递序列游标无效")
        route_match = " AND ".join(
            f"json_type(o.route_data,'$.{field}')='text' "
            f"AND json_extract(o.route_data,'$.{field}')={value}"
            for field, value in (
                ("name", ":name"),
                ("account_id", ":account_id"),
                ("sender_id", ":owner_id"),
                ("target", ":owner_id"),
                ("kind", "'private'"),
            )
        )
        predicate = "WHERE rowid<:before_rowid " if before_rowid is not None else ""
        # JSON stays in SQLite. Both text and attachment references may have many
        # parts; only the complete byte-gated reference list crosses into Python.
        part_data = "CASE WHEN p.type='object' THEN p.value ELSE '{}' END"
        valid_part = (
            f"p.type='object' AND ((json_type({part_data},'$.text')='text' "
            f"AND json_type({part_data},'$.attachment_id') IS NULL) OR "
            f"(json_type({part_data},'$.text') IS NULL "
            f"AND json_type({part_data},'$.attachment_id')='text'))"
        )
        cursor = self.db.execute(
            "WITH candidates AS (SELECT rowid AS seq,id,name,route,payload,state,"
            "next_part,created_at FROM channel_outbox "
            + predicate
            + "ORDER BY rowid DESC LIMIT :limit),records AS ("
            "SELECT c.*,CASE WHEN json_valid(c.route) THEN c.route ELSE '{}' END AS route_data,"
            "CASE WHEN json_valid(c.payload) THEN c.payload ELSE '{}' END AS data "
            "FROM candidates c),scoped AS (SELECT o.seq,o.id,o.state,o.next_part,o.created_at,"
            f"CASE WHEN o.name=:name AND ({route_match}) "
            "THEN o.data ELSE '{}' END AS data,"
            f"CASE WHEN o.name=:name AND ({route_match}) THEN 1 ELSE 0 END AS channel_match "
            "FROM records o),projected AS (SELECT o.*,"
            "json_type(o.data,'$.parts') AS parts_type,"
            "json_array_length(o.data,'$.parts') AS total_parts,"
            f"(SELECT count(*) FROM json_each(o.data,'$.parts') p "
            f"WHERE CASE WHEN ({valid_part}) THEN 0 ELSE 1 END=1) "
            "AS invalid_parts,"
            f"(SELECT json_group_array(json_extract({part_data},'$.attachment_id')) "
            "FROM json_each(o.data,'$.parts') p "
            f"WHERE json_type({part_data},'$.attachment_id') IS NOT NULL) AS attachment_data "
            "FROM scoped o) SELECT seq,channel_match,typeof(id) AS id_type,"
            "length(CAST(id AS BLOB)) AS id_bytes,"
            "CASE WHEN typeof(id)='text' THEN substr(CAST(id AS BLOB),1,"
            "min(:budget,length(CAST(id AS BLOB)))) END AS id,"
            "typeof(state) AS state_type,length(CAST(state AS BLOB)) AS state_bytes,"
            "CASE WHEN typeof(state)='text' THEN substr(CAST(state AS BLOB),1,"
            "min(:budget,length(CAST(state AS BLOB)))) END AS state,"
            "CASE WHEN typeof(next_part)='integer' THEN next_part END AS confirmed_parts,"
            "CASE WHEN typeof(created_at) IN ('integer','real') THEN created_at END AS created_at,"
            "parts_type,total_parts,invalid_parts,'array' AS attachment_ids_type,"
            "length(CAST(attachment_data AS BLOB)) AS attachment_ids_bytes,"
            "substr(CAST(attachment_data AS BLOB),1,"
            "min(:budget,length(CAST(attachment_data AS BLOB)))) AS attachment_ids "
            "FROM projected ORDER BY seq DESC",
            {
                "name": name,
                "account_id": account_id,
                "owner_id": owner_id,
                "before_rowid": before_rowid,
                "limit": limit,
                "budget": metadata_bytes,
            },
        )
        try:
            for row in cursor:
                yield dict(row)
        finally:
            cursor.close()

    def channel_delivery_slices(
        self,
        *,
        name: str,
        account_id: str,
        owner_id: str,
        delivery_id: str,
        part: int,
        chunk_bytes: int,
        source_bytes: int,
        metadata_bytes: int,
    ) -> Generator[dict[str, Any], None, None]:
        """Read one proven part in bounded windows within one SQLite read snapshot."""
        for value in (chunk_bytes, source_bytes, metadata_bytes):
            if type(value) is not int or not 1 <= value <= SQLITE_MAX_INTEGER:
                raise ValueError("投递正文窗口与字节上限必须是正整数")
        if chunk_bytes > 64 * 1024:
            raise ValueError("投递正文单窗口不能超过 64KiB")
        if type(part) is not int or not 0 <= part < SQLITE_MAX_INTEGER:
            raise ValueError("投递分段序号无效")
        route_match = " AND ".join(
            f"json_type(o.route_data,'$.{field}')='text' "
            f"AND json_extract(o.route_data,'$.{field}')={value}"
            for field, value in (
                ("name", ":name"),
                ("account_id", ":account_id"),
                ("sender_id", ":owner_id"),
                ("target", ":owner_id"),
                ("kind", "'private'"),
            )
        )
        cursor = self.db.execute(
            "WITH RECURSIVE record AS (SELECT rowid AS seq,name,state,next_part,created_at,"
            "CASE WHEN json_valid(route) THEN route ELSE '{}' END AS route_data,"
            "CASE WHEN json_valid(payload) THEN payload ELSE '{}' END AS data "
            "FROM channel_outbox WHERE id=:delivery_id),selected AS ("
            "SELECT o.seq,o.state,o.next_part,o.created_at,"
            "json_type(o.data,'$.parts') AS parts_type,"
            "json_array_length(o.data,'$.parts') AS total_parts,"
            "json_type(o.data,:part_path) AS part_type,"
            "CASE WHEN json_type(o.data,:part_path)='object' "
            "THEN json_extract(o.data,:part_path) ELSE '{}' END AS part_data "
            f"FROM record o WHERE o.name=:name AND ({route_match})),evidence AS ("
            "SELECT s.*,json_type(part_data,'$.text') AS text_type,"
            "json_type(part_data,'$.attachment_id') AS attachment_id_type,"
            "length(CAST(json_extract(part_data,'$.attachment_id') AS BLOB)) AS attachment_id_bytes,"
            "CASE WHEN json_type(part_data,'$.attachment_id')='text' THEN "
            "substr(CAST(json_extract(part_data,'$.attachment_id') AS BLOB),1,"
            "min(:budget,length(CAST(json_extract(part_data,'$.attachment_id') AS BLOB)))) "
            "END AS attachment_id,"
            "CASE WHEN json_type(part_data,'$.text')='text' "
            "THEN length(CAST(json_extract(part_data,'$.text') AS BLOB)) ELSE 0 END AS total_bytes "
            "FROM selected s),windows(start) AS (SELECT 0 UNION ALL "
            "SELECT start+:chunk FROM windows WHERE start+:chunk < "
            "(SELECT CASE WHEN total_bytes<=:source_bytes THEN total_bytes ELSE 0 END FROM evidence)) "
            "SELECT e.seq,typeof(e.state) AS state_type,"
            "length(CAST(e.state AS BLOB)) AS state_bytes,"
            "CASE WHEN typeof(e.state)='text' THEN substr(CAST(e.state AS BLOB),1,"
            "min(:budget,length(CAST(e.state AS BLOB)))) END AS state,"
            "CASE WHEN typeof(e.next_part)='integer' THEN e.next_part END AS confirmed_parts,"
            "CASE WHEN typeof(e.created_at) IN ('integer','real') THEN e.created_at END AS created_at,"
            "e.parts_type,e.total_parts,e.part_type,e.text_type,e.attachment_id_type,"
            "e.attachment_id_bytes,e.attachment_id,e.total_bytes,w.start AS offset_bytes,"
            "CASE WHEN e.text_type='text' AND e.total_bytes<=:source_bytes THEN "
            "substr(CAST(json_extract(e.part_data,'$.text') AS BLOB),w.start+1,"
            "min(:chunk,e.total_bytes-w.start)) ELSE x'' END AS content "
            "FROM evidence e CROSS JOIN windows w ORDER BY w.start",
            {
                "name": name,
                "account_id": account_id,
                "owner_id": owner_id,
                "delivery_id": delivery_id,
                "part_path": f"$.parts[{part}]",
                "chunk": chunk_bytes,
                "source_bytes": source_bytes,
                "budget": metadata_bytes,
            },
        )
        try:
            for row in cursor:
                yield dict(row)
        finally:
            cursor.close()

    _channel_reference_read_active: bool = False

    def channel_reference_delivery(
        self,
        *,
        name: str,
        account_id: str,
        owner_id: str,
        platform_message_id: str,
        metadata_bytes: int,
        source_bytes: int,
    ) -> dict[str, Any] | None:
        """Prove a unique receipt inside the caller's progress-guarded snapshot.

        Scan the complete scope, not a newest-N window. A malformed route cannot
        exclude that scope, and malformed receipts cannot exclude a second hit.
        Only a bounded ID and integer part metadata ever leave SQLite.
        """
        if not self._channel_reference_read_active or not self.db.in_transaction:
            raise EvidenceError("channel_reference_unavailable", "引用定位需要独占的只读核验范围")
        if any(
            type(value) is not int or not 1 <= value <= SQLITE_MAX_INTEGER
            for value in (metadata_bytes, source_bytes)
        ):
            raise ValueError("引用定位需要有限的完整字节预算")
        bounds = {
            "name": name,
            "account_id": account_id,
            "owner_id": owner_id,
            "message_id": platform_message_id,
            "budget": metadata_bytes,
            "source_bytes": source_bytes,
            "route_field_chars": _ROUTE_FIELD_CHARS,
        }
        route_fields = ("name", "account_id", "sender_id", "target", "kind")
        route_valid = (
            "CASE WHEN typeof(route)='text' AND length(CAST(route AS BLOB))<=:budget "
            "THEN CASE WHEN json_valid(route) THEN CASE WHEN json_type(route)='object' AND "
            + " AND ".join(
                f"json_type(route,'$.{field}')='text' "
                f"AND length(json_extract(route,'$.{field}'))>0 "
                f"AND instr(json_extract(route,'$.{field}'),char(0))=0"
                for field in route_fields
            )
            + " AND json_extract(route,'$.name')=channel_outbox.name "
            "AND json_extract(route,'$.kind') IN ('private','group') "
            "AND length(json_extract(route,'$.sender_id'))<=:route_field_chars "
            "AND length(json_extract(route,'$.target'))<=:route_field_chars "
            "AND (json_extract(route,'$.kind')!='private' "
            "OR json_extract(route,'$.sender_id')=json_extract(route,'$.target')) "
            "AND (SELECT count(*)=count(DISTINCT key) FROM json_each(route)) "
            "THEN 1 ELSE 0 END ELSE 0 END ELSE 0 END"
        )
        with closing(
            self.db.execute(
                "SELECT 1 FROM channel_outbox WHERE name=:name AND (" + route_valid + ")=0 LIMIT 1",
                bounds,
            )
        ) as rows:
            if rows.fetchone() is not None:
                raise EvidenceError(
                    "channel_reference_search_incomplete",
                    "渠道存在无法完整核验的路由，不能证明引用唯一",
                )
        # The preceding pass validated every route for this channel in the same
        # snapshot. Keep other channels out of JSON functions even if SQLite
        # reorders predicates and they contain malformed legacy data.
        route_data = "CASE WHEN name=:name THEN route ELSE '{}' END"
        scope = "name=:name AND " + " AND ".join(
            f"json_extract({route_data},'$.{field}')={value}"
            for field, value in (
                ("name", ":name"),
                ("account_id", ":account_id"),
                ("sender_id", ":owner_id"),
                ("target", ":owner_id"),
                ("kind", "'private'"),
            )
        )
        receipt_gate = (
            "typeof(receipts)='text' AND length(CAST(receipts AS BLOB))"
            "+length(CAST(route AS BLOB))+length(CAST(channel_outbox.id AS BLOB))<=:budget"
        )
        receipt_valid = (
            "CASE WHEN " + receipt_gate + " THEN CASE WHEN json_valid(receipts) THEN "
            "CASE WHEN json_type(receipts)='array' AND typeof(next_part)='integer' "
            "AND next_part>=0 AND json_array_length(receipts)=next_part AND NOT EXISTS("
            "SELECT 1 FROM json_each(receipts) r WHERE r.type!='text' OR "
            "length(r.value)=0 OR instr(r.value,char(0))>0 "
            "OR substr(r.value,1,1) NOT BETWEEN '1' AND '9' "
            "OR r.value GLOB '*[^0-9]*') THEN 1 ELSE 0 END ELSE 0 END ELSE 0 END"
        )
        with closing(
            self.db.execute(
                "SELECT 1 FROM channel_outbox WHERE "
                + scope
                + " AND ("
                + receipt_valid
                + ")=0 LIMIT 1",
                bounds,
            )
        ) as rows:
            if rows.fetchone() is not None:
                raise EvidenceError(
                    "channel_reference_search_incomplete",
                    "私聊存在损坏或超预算的发送回执，不能证明引用唯一",
                )
        receipt_data = (
            "CASE WHEN "
            + scope
            + " THEN CASE WHEN "
            + receipt_gate
            + " THEN receipts ELSE '[]' END ELSE '[]' END"
        )
        with closing(
            self.db.execute(
                "SELECT CASE WHEN typeof(channel_outbox.id)='text' AND length(CAST(channel_outbox.id AS BLOB)) "
                "BETWEEN 1 AND :budget THEN CAST(channel_outbox.id AS BLOB) END AS id,"
                "r.key AS part,next_part FROM channel_outbox JOIN json_each("
                + receipt_data
                + ") r "
                "WHERE r.type='text' AND r.value=:message_id LIMIT 2",
                bounds,
            )
        ) as rows:
            matches = rows.fetchall()
        if len(matches) > 1:
            raise EvidenceError(
                "channel_reference_ambiguous", "同一私聊的多个已确认分段使用该平台消息 ID"
            )
        if not matches:
            return None
        match = matches[0]
        if not isinstance(match["id"], bytes):
            raise EvidenceError(
                "channel_reference_search_incomplete", "引用投递的完整主键超过核验预算"
            )
        try:
            delivery_id = match["id"].decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise EvidenceError(
                "channel_reference_search_incomplete", "引用投递主键不是有效 UTF-8"
            ) from exc
        if "\x00" in delivery_id:
            raise EvidenceError("channel_reference_search_incomplete", "引用投递主键无效")
        # Size the entire matching payload before any JSON extraction. Long
        # saved text stays in SQLite; the existing delivery reader pages it.
        data = (
            "CASE WHEN typeof(payload)='text' AND length(CAST(payload AS BLOB))<=:source_bytes "
            "THEN CASE WHEN json_valid(payload) THEN payload ELSE '{}' END ELSE '{}' END"
        )
        part_path = f"$.parts[{match['part']}]"
        with closing(
            self.db.execute(
                "WITH record AS (SELECT " + data + " AS data FROM channel_outbox WHERE id=:id) "
                "SELECT json_type(data)='object' AND "
                "(SELECT count(*)=count(DISTINCT key) FROM json_each(data)) AS valid_object,"
                "json_type(data,'$.parts') AS parts_type,json_array_length(data,'$.parts') AS total_parts,"
                "CASE WHEN json_type(data,:path)='object' THEN "
                "json_type(json_extract(data,:path),'$.text')='text' AND "
                "(SELECT count(*)=1 FROM json_each(json_extract(data,:path))) ELSE 0 END AS text_part "
                "FROM record",
                {**bounds, "id": delivery_id, "path": part_path},
            )
        ) as rows:
            record = rows.fetchone()
        if (
            record is None
            or record["valid_object"] != 1
            or record["parts_type"] != "array"
            or type(record["total_parts"]) is not int
            or not 0 <= match["part"] < match["next_part"] <= record["total_parts"]
        ):
            raise EvidenceError(
                "channel_reference_search_incomplete", "引用分段与完整已确认发送元数据不一致"
            )
        if record["text_part"] != 1:
            raise EvidenceError("channel_reference_not_text", "引用只支持已确认的单个纯文字分段")
        return {
            "delivery_id": delivery_id,
            "part": match["part"],
            "confirmed_parts": match["next_part"],
            "total_parts": record["total_parts"],
        }

    def message_evidence_max_seq(self, session_id: str) -> int:
        """Return the latest valid mapping without materializing message JSON in Python."""
        row = self.db.execute(
            "SELECT m.seq" + _EVIDENCE_FROM + "ORDER BY m.seq DESC LIMIT 1", (session_id,)
        ).fetchone()
        return int(row["seq"]) if row is not None else 0

    def message_evidence_archive(
        self,
        session_id: str,
        *,
        before_seq: int | None,
        through_seq: int,
        limit: int,
        preview_bytes: int,
        metadata_bytes: int,
    ) -> Generator[dict[str, Any], None, None]:
        """Yield a bounded descending window using the existing session/sequence index."""
        predicate = "AND m.seq<=? "
        bounds: tuple[int, ...] = (through_seq,)
        if before_seq is not None:
            predicate += "AND m.seq<? "
            bounds += (before_seq,)
        cursor = self.db.execute(
            "SELECT "
            + _EVIDENCE_COLUMNS
            + _EVIDENCE_FROM
            + predicate
            + "ORDER BY m.seq DESC LIMIT ?",
            (
                1,
                preview_bytes,
                *([metadata_bytes] * len(_EVIDENCE_METADATA)),
                session_id,
                *bounds,
                limit,
            ),
        )
        try:
            for row in cursor:
                yield dict(row)
        finally:
            cursor.close()

    def message_evidence_slice(
        self,
        session_id: str,
        *,
        message_id: str | None,
        seq: int | None,
        offset_bytes: int,
        length_bytes: int,
        metadata_bytes: int,
        field: MessageEvidenceField = "content",
        deadline: float | None = None,
    ) -> dict[str, Any] | None:
        """Read metadata and one whitelisted field window, never the full message."""
        if (message_id is None) == (seq is None):
            raise ValueError("message_id 和 seq 必须且只能提供一个")
        predicate = "AND m.message_id=?" if message_id is not None else "AND m.seq=?"
        sql = "SELECT " + _message_evidence_columns(field) + _EVIDENCE_FROM + predicate
        if field == "tool_calls":
            validate_integer(offset_bytes, "offset_bytes")
            for name, value in (("length_bytes", length_bytes), ("metadata_bytes", metadata_bytes)):
                if type(value) is not int or value != SQLITE_MAX_INTEGER:
                    validate_integer(value, name, minimum=1)
        bounds = (
            offset_bytes + 1,
            length_bytes,
            *([metadata_bytes] * len(_EVIDENCE_METADATA)),
            session_id,
            message_id if message_id is not None else seq,
        )
        if field == "tool_calls":
            return self._tool_call_evidence_slice(sql, bounds, deadline=deadline)
        row = self.db.execute(sql, bounds).fetchone()
        return dict(row) if row is not None else None

    def _tool_call_evidence_slice(
        self, sql: str, bounds: tuple[Any, ...], *, deadline: float | None
    ) -> dict[str, Any] | None:
        """Own a short read-only connection instead of replacing a shared handler."""
        if (
            type(self.db) is not sqlite3.Connection
            or self.db.text_factory is not str
            or self.db.row_factory is not sqlite3.Row
        ):
            raise EvidenceError("content_unavailable", "工具调用档案需要资料库自有的标准连接")
        if self.db.in_transaction or self._channel_reference_read_active:
            raise EvidenceError(
                "evidence_transaction_active", "工具调用读取不能接管已有事务或读取范围"
            )
        limits = ExistingStoreLimits()
        if deadline is not None:
            try:
                valid_deadline = type(deadline) in {int, float} and math.isfinite(deadline)
            except OverflowError:
                valid_deadline = False
            if not valid_deadline:
                raise EvidenceError("invalid_arguments", "工具调用读取需要有限的宿主绝对期限")
        local_deadline = monotonic() + limits.seconds
        read_deadline = min(deadline, local_deadline) if deadline is not None else local_deadline
        steps = 0
        interval = min(100, limits.vm_steps)
        interrupted = False

        def progress() -> int:
            nonlocal steps, interrupted
            steps += interval
            interrupted = steps >= limits.vm_steps or monotonic() >= read_deadline
            return int(interrupted)

        def check() -> None:
            if interrupted or monotonic() >= read_deadline:
                raise EvidenceError(
                    "evidence_read_budget", "工具调用读取达到 SQLite 工作量或时间预算"
                )

        try:
            check()
            with closing(self.db.execute("PRAGMA database_list")) as rows:
                database = next((row["file"] for row in rows if row["name"] == "main"), None)
            if not isinstance(database, str) or not database:
                raise EvidenceError("content_unavailable", "工具调用档案不支持无独立文件的资料库")
            instance = self.instance_id
            check()
            # Same URI convention as Store construction. mode=ro cannot create,
            # migrate or write the file, and timeout=0 never waits on a writer.
            with closing(
                sqlite3.connect(
                    Path(database).as_uri() + "?mode=ro&cache=private",
                    uri=True,
                    timeout=0,
                    isolation_level="DEFERRED",
                )
            ) as reader:
                reader.row_factory = sqlite3.Row
                reader.set_progress_handler(progress, interval)
                reader.execute("BEGIN")
                same_instance = reader.execute(
                    "SELECT 1 FROM runtime_state WHERE name='store_instance_v1' AND value=?",
                    (instance,),
                ).fetchone()
                if same_instance is None:
                    raise EvidenceError("content_unavailable", "工具调用档案的资料库身份已变化")
                row = reader.execute(sql, bounds).fetchone()
                check()
                return dict(row) if row is not None else None
        except sqlite3.Error as exc:
            if (
                interrupted
                or monotonic() >= read_deadline
                or getattr(exc, "sqlite_errorcode", None)
                in {
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                    sqlite3.SQLITE_TOOBIG,
                    sqlite3.SQLITE_NOMEM,
                }
            ):
                raise EvidenceError(
                    "evidence_read_budget", "工具调用档案未能在 SQLite 读取预算内完成"
                ) from exc
            raise EvidenceError("content_unavailable", "工具调用档案的本地只读核验失败") from exc

    def replay_messages(
        self, session_id: str, *, after: int = 0, limit: int = 1000
    ) -> builtins.list[dict[str, Any]]:
        """A bounded tail starting at a full user turn, never an orphan tool result.

        If the current turn alone exceeds the row budget, fail explicitly instead
        of dropping the user's request and silently replaying an unrelated suffix.
        The archive and its pagination API retain every original message.
        """
        if type(limit) is not int or limit < 1:
            raise ValueError("回放消息条数预算必须是正整数")
        records = self.messages(session_id, after=after, limit=limit)
        earliest = self.message_prefix(session_id, after=after, limit=1)
        if not records or not earliest or records[0]["seq"] == earliest[0]["seq"]:
            return records
        for index, record in enumerate(records):
            if record["role"] == "user":
                return records[index:]
        raise ValueError("当前完整用户轮次超过回放消息条数预算；原始会话仍保留，未发送残缺上下文")

    def existing_main_session_id(self) -> str | None:
        """Read the identity marker without constructing or loading a session."""
        row = self.db.execute(
            "SELECT CASE WHEN typeof(value)='text' "
            "AND length(CAST(value AS BLOB)) BETWEEN 1 AND 96 THEN value END "
            "FROM runtime_state WHERE name='main_session'"
        ).fetchone()
        return str(row[0]) if row is not None and row[0] is not None else None

    def main_session(self, mode: str = "auto") -> dict[str, Any]:
        """One durable local identity; old conversation sessions remain accessible."""
        if not self.migration_allowed:
            return read_existing_main(self.db, self.existing_main_session_id())
        with self.db:
            row = self.db.execute(
                "SELECT value FROM runtime_state WHERE name='main_session'"
            ).fetchone()
            if row:
                session = self.get("session", row[0])
                if session is None:
                    raise ValueError("主会话记录缺失；请恢复数据，不会静默创建另一个身份")
                return session
            session = {
                "id": new_id(),
                "title": "沐璃",
                "kind": "main",
                "principal": "owner",
                "mode": mode,
                "status": "idle",
                "created_at": now(),
                "updated_at": now(),
            }
            self._put("session", session)
            self.db.execute(
                "INSERT INTO runtime_state(name,value) VALUES('main_session',?)", (session["id"],)
            )
        return session

    def enqueue_input(
        self,
        payload: dict[str, Any],
        *,
        max_pending: int,
        quarantine: bool = False,
        objects: builtins.list[tuple[str, dict[str, Any]]] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        with self.db:
            return self._enqueue_input(
                payload, max_pending=max_pending, quarantine=quarantine, objects=objects
            )

    def _enqueue_input(
        self,
        payload: dict[str, Any],
        *,
        max_pending: int,
        quarantine: bool = False,
        objects: builtins.list[tuple[str, dict[str, Any]]] | None = None,
        apply_objects_on_duplicate: bool = True,
    ) -> tuple[dict[str, Any], bool]:
        """Insert inside a caller-owned transaction; control retries must be read-only."""
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
        previous = self.db.execute("SELECT * FROM ingress WHERE id=?", (payload["id"],)).fetchone()
        if previous:
            if previous["payload"] != serialized:
                raise ValueError("相同输入 ID 的内容或来源不一致")
            if apply_objects_on_duplicate:
                for kind, item in objects or []:
                    self._put(kind, item)
            return {
                **payload,
                "state": previous["state"],
                "seq": previous["seq"],
                "run_id": previous["run_id"],
            }, False
        state = "quarantined" if quarantine else "pending"
        count = self.db.execute(
            "SELECT count(*) FROM ingress WHERE session_id=? AND state=?",
            (payload["session_id"], state),
        ).fetchone()[0]
        if count >= max_pending:
            raise ValueError("待处理输入已达到配置上限，请稍后再试")
        cursor = self.db.execute(
            "INSERT INTO ingress(id,session_id,state,payload,received) VALUES(?,?,?,?,?)",
            (payload["id"], payload["session_id"], state, serialized, now()),
        )
        sequence = cursor.lastrowid
        for kind, item in objects or []:
            self._put(kind, item)
        return {**payload, "state": state, "seq": sequence}, True

    def pending_inputs(self, session_id: str) -> int:
        return int(
            self.db.execute(
                "SELECT count(*) FROM ingress WHERE session_id=? AND state='pending'", (session_id,)
            ).fetchone()[0]
        )

    def claim_inputs(
        self, session_id: str, run_id: str, *, limit: int
    ) -> builtins.list[dict[str, Any]]:
        """At a replay-safe boundary, atomically append inputs and advance delivery state."""
        result: builtins.list[dict[str, Any]] = []
        destination: tuple[str, ...] | None = None
        with self.db:
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            rows = self.db.execute(
                "SELECT * FROM ingress WHERE session_id=? AND state='pending' ORDER BY seq LIMIT ?",
                (session_id, limit),
            ).fetchall()
            for row in rows:
                payload = json.loads(row["payload"])
                question_answer = "owner_question_answer" in payload
                if question_answer:
                    if (
                        self.owner_question_admit_claim is None
                        or self.owner_question_claimed is None
                        or self.owner_question_cancelled is None
                    ):
                        raise EvidenceError(
                            "owner_question_unavailable", "问题答案领取缺少宿主核验，未交付输入"
                        )
                    if not self.owner_question_admit_claim(row, payload, run_id):
                        self.db.execute(
                            "UPDATE ingress SET state='cancelled' WHERE seq=? AND state='pending'",
                            (row["seq"],),
                        )
                        self.owner_question_cancelled(row, payload)
                        continue
                origin = ReplyOrigin.from_input(payload)
                routing = FrozenRouting.load(payload.get("attention_routing"))
                key = (
                    *origin.destination_key,
                    json.dumps(
                        [payload.get("attention_routing"), payload.get("reply_origin")],
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    if "attention_project" in payload
                    else routing.batch_key
                    if "attention_routing" in payload
                    else "",
                    json.dumps(
                        payload.get("channel_ownership"), sort_keys=True, separators=(",", ":")
                    ),
                    str(payload.get("channel_ownership_control", False)),
                    # A finite host proof freezes one independently revocable
                    # source. Equal routes must not merge different failures.
                    json.dumps(
                        payload["attention_memory_failure"],
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    if payload.get("principal") == "system:attention"
                    and "attention_memory_failure" in payload
                    else "",
                    json.dumps(
                        payload["attention_memory_watch"],
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    if payload.get("principal") == "system:attention"
                    and "attention_memory_watch" in payload
                    else "",
                    json.dumps(payload["attention_project"], sort_keys=True, separators=(",", ":"))
                    if "attention_project" in payload
                    else "",
                    json.dumps(
                        payload["owner_question_answer"], sort_keys=True, separators=(",", ":")
                    )
                    if question_answer
                    else "",
                )
                if destination is not None and key != destination:
                    break  # Another recipient waits for the next replay-safe boundary.
                destination = key
                message = self._archive_input(
                    payload, received=row["received"], run_id=run_id, input_seq=row["seq"]
                )
                self.db.execute(
                    "UPDATE ingress SET state='delivered',delivered_seq=?,run_id=? WHERE seq=?",
                    (message["seq"], run_id, row["seq"]),
                )
                if question_answer:
                    assert self.owner_question_claimed is not None
                    self.owner_question_claimed(row, payload, message, run_id)
                result.append(message)
        return result

    @staticmethod
    def input_archive(
        payload: dict[str, Any],
        *,
        received: float,
        run_id: str | None,
        input_seq: int | None = None,
    ) -> dict[str, Any]:
        """Project the original archive fields, shared by writes and evidence checks."""
        message = {
            "id": payload["id"],
            "session_id": payload["session_id"],
            "role": "user",
            "content": payload["content"],
            "created_at": received,
            "source": payload["source"],
            "principal": payload["principal"],
            "route": payload.get("route"),
            "attachment_ids": payload.get("attachment_ids", []),
            "delivery_status": "delivered",
            "run_id": run_id,
            "reply_origin": ReplyOrigin.from_input(payload).dump(),
        }
        if input_seq is not None:
            message["input_seq"] = input_seq
        if "task_control" in payload:
            message["task_control"] = payload["task_control"]
        if "attention_routing" in payload:
            message["attention_routing"] = FrozenRouting.load(payload["attention_routing"]).dump()
        if "attention_project" in payload:
            # Conversation already normalized trusted markers. Preserve even a
            # malformed stored marker and its original routing evidence so
            # Runtime rejects corruption rather than normalizing it to Web.
            message["attention_project"] = payload["attention_project"]
            message["reply_origin"] = payload.get("reply_origin")
            if "attention_routing" in payload:
                message["attention_routing"] = payload["attention_routing"]
        if "channel_ownership" in payload:
            message["channel_ownership"] = payload["channel_ownership"]
        if "channel_ownership_control" in payload:
            message["channel_ownership_control"] = payload["channel_ownership_control"]
        if "channel_reference" in payload:
            message["channel_reference"] = payload["channel_reference"]
        if "owner_question_answer" in payload:
            message["owner_question_answer"] = payload["owner_question_answer"]
        if "attention_chiliarch" in payload:
            message["attention_chiliarch"] = payload["attention_chiliarch"]
        if "silent" in payload:
            message["silent"] = bool(payload["silent"])
        return message

    def _archive_input(
        self,
        payload: dict[str, Any],
        *,
        received: float,
        run_id: str | None,
        input_seq: int | None = None,
    ) -> dict[str, Any]:
        """Archive an input in the caller's transaction, preserving trusted provenance."""
        message = self.input_archive(payload, received=received, run_id=run_id, input_seq=input_seq)
        if self.get("message", payload["id"]) is not None:
            raise ValueError("输入消息 ID 已经存档，不能覆盖历史")
        self._put("message", message)
        return message

    def cancel_inputs(self, session_id: str) -> None:
        with self.db:
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            rows = self.db.execute(
                "SELECT seq,id,session_id,state FROM ingress "
                "WHERE session_id=? AND state='pending' AND CASE "
                "WHEN json_valid(payload) THEN json_type(payload,'$.owner_question_answer') "
                "IS NOT NULL ELSE 0 END ORDER BY seq",
                (session_id,),
            ).fetchall()
            self.db.execute(
                "UPDATE ingress SET state='cancelled' WHERE session_id=? AND state='pending'",
                (session_id,),
            )
            for row in rows:
                if self.owner_question_cancelled is None:
                    raise EvidenceError(
                        "owner_question_unavailable", "问题答案取消缺少宿主核验，未更改输入"
                    )
                self.owner_question_cancelled(row, None)

    def ingest(
        self,
        envelope: dict[str, Any],
        *,
        apply: Callable[[sqlite3.Connection], None] | None = None,
        namespace: str = "",
        notification: dict[str, Any] | None = None,
        notify_user: bool = True,
        internal_event: tuple[str, dict[str, Any]] | None = None,
    ) -> bool:
        """Persist envelope, optional notice and its event atomically before upstream ACK.

        ``notification`` and ``internal_event`` are host-produced metadata, never
        remote envelope fields. The caller only wakes the bus after this
        transaction; duplicates do not append another event.
        """
        serialized = json.dumps(
            envelope,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        identifier = f"{namespace}:{envelope['id']}" if namespace else envelope["id"]
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO inbox VALUES(?,?,?)",
                (identifier, serialized, now()),
            )
            if not cursor.rowcount:
                existing = self.db.execute(
                    "SELECT envelope FROM inbox WHERE id=?", (identifier,)
                ).fetchone()
                if existing is None or json.loads(existing[0]) != envelope:
                    raise ValueError("相同 chiliarch 消息 ID 的内容不一致")
                return False
            if apply is not None:
                apply(self.db)
            if notify_user:
                notice = (
                    notification
                    if notification is not None
                    else {
                        "id": identifier,
                        "title": str(envelope.get("type", "chiliarch")),
                        "content": json.dumps(envelope.get("payload", {}), ensure_ascii=False),
                        "source": "chiliarch",
                        "read": False,
                        "created_at": now(),
                    }
                )
                self.db.execute(
                    "INSERT INTO objects VALUES('notification',?,?,?)",
                    (notice["id"], json.dumps(notice, ensure_ascii=False), now()),
                )
                self._event(
                    "notification.created",
                    {
                        "id": notice["id"],
                        "source": notice["source"],
                        "type": envelope["type"],
                        **{
                            field: notice[field]
                            for field in ("created_at", "producer", "attention")
                            if field in notice
                        },
                    },
                )
            if internal_event is not None:
                self._event(internal_event[0], internal_event[1])
        return True
