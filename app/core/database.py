"""SQLite transacional para o estado persistente do VOXEL Router."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

from app.config.settings import AppPaths

SCHEMA_VERSION = 9

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    must_change_password INTEGER NOT NULL DEFAULT 1 CHECK(must_change_password IN (0,1)),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revoked_at TEXT,
    source_ip TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_active ON sessions(token_hash, expires_at, revoked_at);

CREATE TABLE IF NOT EXISTS auth_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    source_ip TEXT NOT NULL,
    success INTEGER NOT NULL CHECK(success IN (0,1)),
    attempted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_auth_attempts_lookup ON auth_attempts(username, source_ip, attempted_at);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS dicom_nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT,
    ae_title TEXT NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL CHECK(port BETWEEN 1 AND 65535),
    modality TEXT,
    manufacturer TEXT,
    location TEXT,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS destinations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK(kind IN ('DICOM', 'DICOMWEB', 'CLOUD')),
    ae_title TEXT,
    host TEXT,
    port INTEGER CHECK(port IS NULL OR port BETWEEN 1 AND 65535),
    endpoint TEXT,
    tls_enabled INTEGER NOT NULL DEFAULT 0 CHECK(tls_enabled IN (0,1)),
    priority INTEGER NOT NULL DEFAULT 3 CHECK(priority BETWEEN 1 AND 4),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS studies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    study_instance_uid TEXT NOT NULL UNIQUE,
    patient_id TEXT,
    patient_name TEXT,
    accession_number TEXT,
    modalities_in_study TEXT,
    study_description TEXT,
    study_date TEXT,
    study_time TEXT,
    institution_name TEXT,
    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_instance_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ready_at TEXT,
    sent_at TEXT,
    validated_at TEXT,
    status TEXT NOT NULL DEFAULT 'RECEIVED' CHECK(status IN ('RECEIVED','PROCESSING','READY_TO_SEND','QUEUED','SENDING','SENT','VALIDATED','RETRY','PAUSED','CANCELLED','ERROR')),
    instance_count INTEGER NOT NULL DEFAULT 0,
    series_count INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT,
    last_error_message TEXT
);
CREATE INDEX IF NOT EXISTS idx_studies_status ON studies(status, last_instance_at);

CREATE TABLE IF NOT EXISTS series (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    study_id INTEGER NOT NULL REFERENCES studies(id) ON DELETE CASCADE,
    series_instance_uid TEXT NOT NULL UNIQUE,
    modality TEXT,
    instance_count INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_series_study ON series(study_id);

CREATE TABLE IF NOT EXISTS instances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    study_id INTEGER NOT NULL REFERENCES studies(id) ON DELETE CASCADE,
    series_id INTEGER REFERENCES series(id) ON DELETE SET NULL,
    sop_instance_uid TEXT NOT NULL UNIQUE,
    sop_class_uid TEXT,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    orthanc_instance_id TEXT,
    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_instances_study ON instances(study_id);
CREATE INDEX IF NOT EXISTS idx_instances_sha256 ON instances(sha256);

CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    study_id INTEGER NOT NULL REFERENCES studies(id) ON DELETE CASCADE,
    destination_id INTEGER NOT NULL REFERENCES destinations(id) ON DELETE RESTRICT,
    priority INTEGER NOT NULL DEFAULT 3 CHECK(priority BETWEEN 1 AND 4),
    status TEXT NOT NULL DEFAULT 'QUEUED' CHECK(status IN ('QUEUED','SENDING','SENT','RETRY','PAUSED','CANCELLED','ERROR')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    locked_at TEXT,
    completed_at TEXT,
    last_error_code TEXT,
    last_error_message TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(study_id, destination_id)
);
CREATE INDEX IF NOT EXISTS idx_queue_claim ON queue(status, next_attempt_at, priority, id);

CREATE TABLE IF NOT EXISTS queue_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    queue_id INTEGER NOT NULL REFERENCES queue(id) ON DELETE CASCADE,
    attempt_number INTEGER NOT NULL,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    success INTEGER,
    error_code TEXT,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS transfers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    queue_id INTEGER NOT NULL REFERENCES queue(id) ON DELETE CASCADE,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TEXT,
    bytes_sent INTEGER NOT NULL DEFAULT 0,
    instances_sent INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK(status IN ('STARTED','SUCCESS','FAILED')),
    remote_reference TEXT,
    validation_reference TEXT
);

CREATE TABLE IF NOT EXISTS errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    category TEXT NOT NULL,
    message TEXT NOT NULL,
    technical_detail TEXT,
    study_id INTEGER REFERENCES studies(id) ON DELETE SET NULL,
    resolved_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT,
    source_ip TEXT,
    result TEXT NOT NULL CHECK(result IN ('SUCCESS','DENIED','FAILURE')),
    details TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at DESC);

CREATE TABLE IF NOT EXISTS system_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    severity TEXT NOT NULL CHECK(severity IN ('INFO','WARNING','ERROR','CRITICAL')),
    code TEXT,
    message TEXT NOT NULL,
    details TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_system_events_created ON system_events(created_at DESC);

CREATE TABLE IF NOT EXISTS non_dicom_submissions (
    id TEXT PRIMARY KEY,
    source_format TEXT NOT NULL CHECK(source_format IN ('PHILIPS_SUBMISSION','PHILIPS_WTT_ITEM')),
    source_xml_path TEXT NOT NULL,
    xml_sha256 TEXT NOT NULL UNIQUE,
    patient_id TEXT NOT NULL,
    patient_name TEXT,
    accession_number TEXT NOT NULL,
    file_name TEXT NOT NULL,
    file_path TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    modality TEXT,
    document_name TEXT,
    document_type TEXT,
    is_report INTEGER NOT NULL DEFAULT 0 CHECK(is_report IN (0,1)),
    metadata_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('RECEIVED','VALIDATING','PENDING','PROCESSING','COMPLETED','FAILED','RETRYING')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT,
    next_attempt_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_error TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_non_dicom_claim ON non_dicom_submissions(status, next_attempt_at, created_at);
CREATE INDEX IF NOT EXISTS idx_non_dicom_accession ON non_dicom_submissions(accession_number);

CREATE TABLE IF NOT EXISTS non_dicom_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id TEXT REFERENCES non_dicom_submissions(id) ON DELETE CASCADE,
    event TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_non_dicom_events_submission ON non_dicom_events(submission_id, id DESC);

CREATE TABLE IF NOT EXISTS philips_pull_deliveries (
    remote_job_id TEXT PRIMARY KEY,
    lease_token TEXT NOT NULL,
    xml_file_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('PACKAGE_SUBMITTED','RECEIVER_COMPLETED','RECEIVER_FAILED')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_philips_pull_deliveries_status ON philips_pull_deliveries(status, updated_at);

INSERT OR IGNORE INTO schema_migrations(version) VALUES (1);
INSERT OR IGNORE INTO schema_migrations(version) VALUES (2);
-- v4: tentativas de associação desconhecidas, registradas só no modo aprendizado.
CREATE TABLE IF NOT EXISTS dicom_access_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    calling_ae TEXT NOT NULL,
    called_ae TEXT NOT NULL,
    source_ip TEXT NOT NULL,
    reason TEXT NOT NULL CHECK(reason IN ('UNKNOWN_NODE','CALLED_AE','ECHO_ONLY')),
    attempt_count INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(calling_ae, called_ae, source_ip, reason)
);

INSERT OR IGNORE INTO schema_migrations(version) VALUES (3);
INSERT OR IGNORE INTO schema_migrations(version) VALUES (4);

-- v6: pedidos de recuperação de senha por código assinado pela VOXEL (sem segredo no equipamento).
CREATE TABLE IF NOT EXISTS password_recovery_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE,
    request_code TEXT NOT NULL,
    username TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_password_recovery_open ON password_recovery_requests(used_at, expires_at);
INSERT OR IGNORE INTO schema_migrations(version) VALUES (6);

-- v7: confirmações de armazenamento (Storage Commitment) devolvidas às modalidades, para diagnóstico.
CREATE TABLE IF NOT EXISTS storage_commitments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_uid TEXT NOT NULL,
    calling_ae TEXT NOT NULL,
    source_ip TEXT NOT NULL,
    requested_count INTEGER NOT NULL,
    failed_count INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('PENDING','SENT','FAILED')),
    delivery TEXT CHECK(delivery IS NULL OR delivery IN ('SAME','NEW')),
    error TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_storage_commitments_recent ON storage_commitments(created_at);
INSERT OR IGNORE INTO schema_migrations(version) VALUES (7);

-- v9: Worklist (MWL) local. Pedidos vindos do HIS/RIS (HL7 v2 por MLLP), de uma worklist DICOM
-- de origem (C-FIND) ou cadastrados no painel; servidos às modalidades por C-FIND MWL e
-- atualizados por MPPS. Dados de paciente ficam só aqui (ProgramData, ACL do Windows), nunca em log.
CREATE TABLE IF NOT EXISTS worklist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL CHECK(source IN ('MANUAL','HL7','MWL')),
    source_key TEXT NOT NULL,
    accession_number TEXT NOT NULL,
    patient_id TEXT NOT NULL,
    patient_name TEXT NOT NULL,
    patient_birth_date TEXT,
    patient_sex TEXT,
    modality TEXT NOT NULL,
    station_ae_title TEXT,
    station_name TEXT,
    scheduled_date TEXT NOT NULL,
    scheduled_time TEXT,
    procedure_code TEXT,
    procedure_description TEXT,
    requested_procedure_id TEXT,
    step_id TEXT NOT NULL,
    referring_physician TEXT,
    study_instance_uid TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'SCHEDULED' CHECK(status IN ('SCHEDULED','IN_PROGRESS','COMPLETED','DISCONTINUED','CANCELLED')),
    mpps_uid TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source, source_key)
);
CREATE INDEX IF NOT EXISTS idx_worklist_schedule ON worklist_items(status, scheduled_date, modality);
CREATE INDEX IF NOT EXISTS idx_worklist_accession ON worklist_items(accession_number);

-- Mensagens HL7 recebidas: só metadados para diagnóstico (tipo, ID de controle, resultado). Sem conteúdo.
CREATE TABLE IF NOT EXISTS hl7_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_ip TEXT NOT NULL,
    message_type TEXT,
    control_id TEXT,
    ack_code TEXT NOT NULL CHECK(ack_code IN ('AA','AE','AR')),
    detail TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_hl7_messages_recent ON hl7_messages(created_at);
"""

# v5: resultado do último C-ECHO por destino. `echo_target` guarda a identidade testada
# (Calling AE|Called AE|host|porta|TLS); qualquer mudança exige novo C-ECHO antes de habilitar.
DESTINATION_ECHO_COLUMNS = {
    "echo_status": "TEXT CHECK(echo_status IS NULL OR echo_status IN ('SUCCESS', 'FAILED'))",
    "echo_at": "TEXT",
    "echo_error": "TEXT",
    "echo_target": "TEXT",
}


def _migrate_destination_echo(connection: sqlite3.Connection) -> None:
    """Migration idempotente v5 (ALTER TABLE não aceita IF NOT EXISTS no SQLite)."""
    existing = {row[1] for row in connection.execute("PRAGMA table_info(destinations)")}
    missing = [name for name in DESTINATION_ECHO_COLUMNS if name not in existing]
    if not missing:
        return
    connection.execute("BEGIN IMMEDIATE")
    try:
        for name in missing:
            connection.execute(f"ALTER TABLE destinations ADD COLUMN {name} {DESTINATION_ECHO_COLUMNS[name]}")
        # Destinos anteriores nunca passaram por C-ECHO registrado: ficam pausados até o teste.
        connection.execute("UPDATE destinations SET enabled = 0")
        connection.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES (5)")
        connection.commit()
    except Exception:
        connection.rollback()
        raise


# v8: conferência do estudo no destino depois do envio (C-FIND do StudyInstanceUID).
QUEUE_VERIFY_COLUMNS = {
    "verify_status": "TEXT CHECK(verify_status IS NULL OR verify_status IN ('CONFIRMED', 'PARTIAL', 'NOT_FOUND', 'UNSUPPORTED', 'ERROR'))",
    "verify_detail": "TEXT",
    "verified_at": "TEXT",
}


def _migrate_queue_verify(connection: sqlite3.Connection) -> None:
    """Migration idempotente v8."""
    existing = {row[1] for row in connection.execute("PRAGMA table_info(queue)")}
    missing = [name for name in QUEUE_VERIFY_COLUMNS if name not in existing]
    connection.execute("BEGIN IMMEDIATE")
    try:
        for name in missing:
            connection.execute(f"ALTER TABLE queue ADD COLUMN {name} {QUEUE_VERIFY_COLUMNS[name]}")
        connection.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES (8)")
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _migrate_worklist(connection: sqlite3.Connection) -> None:
    """Migration idempotente v9: AE da worklist por modalidade (muitas usam AE próprio para o C-FIND)."""
    existing = {row[1] for row in connection.execute("PRAGMA table_info(dicom_nodes)")}
    connection.execute("BEGIN IMMEDIATE")
    try:
        if "worklist_ae_title" not in existing:
            connection.execute("ALTER TABLE dicom_nodes ADD COLUMN worklist_ae_title TEXT")
        connection.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES (9)")
        connection.commit()
    except Exception:
        connection.rollback()
        raise


class Database:
    def __init__(self, paths: AppPaths | None = None) -> None:
        self.paths = paths or AppPaths.from_environment()
        self.paths.ensure()
        self.path = self.paths.database / "voxel_router.db"

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def initialize(self) -> None:
        with self.connect() as connection:
            connection.executescript(SCHEMA)
            _migrate_destination_echo(connection)
            _migrate_queue_verify(connection)
            _migrate_worklist(connection)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def query_one(self, statement: str, parameters: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self.connect() as connection:
            return connection.execute(statement, parameters).fetchone()

    def query_all(self, statement: str, parameters: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self.connect() as connection:
            return list(connection.execute(statement, parameters).fetchall())
