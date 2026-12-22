"""Worklist local (MWL): pedidos de exame que as modalidades consultam por C-FIND.

Origens: MANUAL (painel), HL7 (ORM/OMI do HIS/RIS por MLLP) e MWL (worklist DICOM de origem
sincronizada por C-FIND). Datas no formato DICOM (DA AAAAMMDD, TM HHMMSS). Nunca registrar em
log nome de paciente, ID de paciente ou UIDs: só ID interno, origem e status.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from pydicom.uid import generate_uid

from app.core.database import Database

SOURCES = ("MANUAL", "HL7", "MWL")
STATUSES = ("SCHEDULED", "IN_PROGRESS", "COMPLETED", "DISCONTINUED", "CANCELLED")
# Status que um pedido do HIS/RIS não pode desfazer: o exame já começou ou terminou na modalidade.
PERFORMED = ("IN_PROGRESS", "COMPLETED", "DISCONTINUED")
FIELDS = (
    "accession_number", "patient_id", "patient_name", "patient_birth_date", "patient_sex", "modality",
    "station_ae_title", "station_name", "scheduled_date", "scheduled_time", "procedure_code",
    "procedure_description", "requested_procedure_id", "step_id", "referring_physician", "study_instance_uid",
)
LIMITS = {
    "accession_number": 16, "patient_id": 64, "patient_name": 64, "modality": 16, "station_ae_title": 16,
    "station_name": 16, "procedure_code": 16, "procedure_description": 64, "requested_procedure_id": 16,
    "step_id": 16, "referring_physician": 64, "study_instance_uid": 64,
}
_DA = re.compile(r"^\d{8}$")
_TM = re.compile(r"^\d{2}(\d{2}(\d{2})?)?$")
_UID = re.compile(r"^[0-9]+(\.[0-9]+)*$")


class WorklistError(ValueError):
    """Pedido inválido (campo obrigatório ausente ou formato DICOM incorreto)."""


def _clean(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    # Caracteres de controle e o separador "\\" (multivalor DICOM) não entram em campos simples.
    text = re.sub(r"[\x00-\x1f\\\\]", " ", text).strip()
    return text or None


def normalize_date(value: Any) -> str | None:
    text = _clean(value)
    if text is None:
        return None
    text = text.replace("-", "")[:8]
    if not _DA.match(text):
        raise WorklistError("Data inválida: use AAAAMMDD ou AAAA-MM-DD")
    try:
        date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    except ValueError as exc:
        raise WorklistError("Data inexistente") from exc
    return text


def normalize_time(value: Any) -> str | None:
    text = _clean(value)
    if text is None:
        return None
    text = text.replace(":", "").split(".")[0][:6]
    if not _TM.match(text) or int(text[:2]) > 23 or (len(text) >= 4 and int(text[2:4]) > 59):
        raise WorklistError("Hora inválida: use HHMM, HHMMSS ou HH:MM")
    return text


def normalize_item(fields: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {name: _clean(fields.get(name)) for name in FIELDS}
    for name, limit in LIMITS.items():
        if item[name] and len(item[name]) > limit:
            raise WorklistError(f"{name}: no máximo {limit} caracteres")
    for name in ("accession_number", "patient_id", "patient_name", "modality"):
        if not item[name]:
            raise WorklistError(f"{name} é obrigatório")
    item["modality"] = item["modality"].upper()
    item["patient_sex"] = (item["patient_sex"] or "").upper()[:1] or None
    if item["patient_sex"] not in (None, "M", "F", "O"):
        item["patient_sex"] = "O"
    item["patient_birth_date"] = normalize_date(item["patient_birth_date"])
    item["scheduled_date"] = normalize_date(item["scheduled_date"]) or date.today().strftime("%Y%m%d")
    item["scheduled_time"] = normalize_time(item["scheduled_time"])
    item["requested_procedure_id"] = item["requested_procedure_id"] or item["accession_number"]
    item["step_id"] = item["step_id"] or item["accession_number"]
    if item["study_instance_uid"] and not _UID.match(item["study_instance_uid"]):
        raise WorklistError("study_instance_uid inválido")
    # Sem UID do RIS, o Router gera um: a modalidade usa o mesmo UID no estudo, e o laudo casa pelo accession.
    item["study_instance_uid"] = item["study_instance_uid"] or generate_uid()
    return item


class WorklistStore:
    def __init__(self, database: Database) -> None:
        self.database = database

    # --- Escrita ---------------------------------------------------------------------------
    def upsert(self, source: str, source_key: str, fields: dict[str, Any]) -> tuple[int, bool]:
        """Cria ou atualiza pelo par (origem, chave). Retorna (id, criado)."""
        if source not in SOURCES:
            raise WorklistError("Origem inválida")
        key = _clean(source_key)
        if not key:
            raise WorklistError("Chave de origem obrigatória")
        with self.database.transaction() as connection:
            current = connection.execute(
                "SELECT id, status, study_instance_uid FROM worklist_items WHERE source = ? AND source_key = ?", (source, key)
            ).fetchone()
            if current is not None and not _clean(fields.get("study_instance_uid")):
                # Atualização sem UID não troca o UID já entregue à modalidade.
                fields = {**fields, "study_instance_uid": current["study_instance_uid"]}
            item = normalize_item(fields)
            if current is None:
                columns = ", ".join(FIELDS)
                marks = ", ".join("?" * len(FIELDS))
                cursor = connection.execute(
                    f"INSERT INTO worklist_items(source, source_key, {columns}) VALUES (?, ?, {marks})",  # noqa: S608 - colunas fixas
                    (source, key, *(item[name] for name in FIELDS)),
                )
                return int(cursor.lastrowid), True
            assignments = ", ".join(f"{name} = ?" for name in FIELDS)
            status = current["status"] if current["status"] in PERFORMED else "SCHEDULED"
            connection.execute(
                f"UPDATE worklist_items SET {assignments}, status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",  # noqa: S608 - colunas fixas
                (*(item[name] for name in FIELDS), status, int(current["id"])),
            )
            return int(current["id"]), False

    def update_item(self, item_id: int, fields: dict[str, Any]) -> None:
        row = self.get(item_id)
        if row is None:
            raise KeyError(item_id)
        self.upsert(row["source"], row["source_key"], {**row, **fields})

    def set_status(self, item_id: int, status: str) -> bool:
        if status not in STATUSES:
            raise WorklistError("Status inválido")
        with self.database.transaction() as connection:
            return connection.execute(
                "UPDATE worklist_items SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (status, item_id)
            ).rowcount > 0

    def set_status_by_source(self, source: str, source_key: str, status: str) -> bool:
        """Cancelamento/suspensão vindos do HIS/RIS. Exame já realizado não volta a cancelado."""
        with self.database.transaction() as connection:
            return connection.execute(
                f"UPDATE worklist_items SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE source = ? AND source_key = ? AND status NOT IN ({','.join('?' * len(PERFORMED))})",  # noqa: S608
                (status, source, _clean(source_key), *PERFORMED),
            ).rowcount > 0

    def update_patient(self, patient_id: str, fields: dict[str, Any]) -> int:
        """ADT^A08/A31: corrige nome, nascimento e sexo nos pedidos ainda não realizados."""
        changes = {name: fields[name] for name in ("patient_name", "patient_birth_date", "patient_sex") if _clean(fields.get(name))}
        if not changes or not _clean(patient_id):
            return 0
        if "patient_birth_date" in changes:
            changes["patient_birth_date"] = normalize_date(changes["patient_birth_date"])
        if "patient_sex" in changes:
            changes["patient_sex"] = str(changes["patient_sex"]).strip().upper()[:1]
        assignments = ", ".join(f"{name} = ?" for name in changes)
        with self.database.transaction() as connection:
            return connection.execute(
                f"UPDATE worklist_items SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE patient_id = ? AND status = 'SCHEDULED'",  # noqa: S608
                (*(_clean(value) for value in changes.values()), _clean(patient_id)),
            ).rowcount

    def merge_patient(self, old_patient_id: str, new_patient_id: str) -> int:
        """ADT^A40: o prontuário antigo foi unificado no novo."""
        if not _clean(old_patient_id) or not _clean(new_patient_id):
            return 0
        with self.database.transaction() as connection:
            return connection.execute(
                "UPDATE worklist_items SET patient_id = ?, updated_at = CURRENT_TIMESTAMP WHERE patient_id = ? AND status = 'SCHEDULED'",
                (_clean(new_patient_id), _clean(old_patient_id)),
            ).rowcount

    def apply_mpps(self, status: str, mpps_uid: str, accession: str | None, step_id: str | None, study_uid: str | None) -> int:
        """MPPS (N-CREATE EM ANDAMENTO / N-SET CONCLUÍDO ou INTERROMPIDO) da modalidade."""
        mapped = {"IN PROGRESS": "IN_PROGRESS", "COMPLETED": "COMPLETED", "DISCONTINUED": "DISCONTINUED"}.get(status.upper())
        if mapped is None:
            return 0
        with self.database.transaction() as connection:
            if mpps_uid:
                updated = connection.execute(
                    "UPDATE worklist_items SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE mpps_uid = ?", (mapped, mpps_uid)
                ).rowcount
                if updated:
                    return updated
            clauses, values = [], []
            for column, value in (("study_instance_uid", study_uid), ("accession_number", accession), ("step_id", step_id)):
                if _clean(value):
                    clauses.append(f"{column} = ?")
                    values.append(_clean(value))
            if not clauses:
                return 0
            return connection.execute(
                f"UPDATE worklist_items SET status = ?, mpps_uid = COALESCE(mpps_uid, ?), updated_at = CURRENT_TIMESTAMP WHERE status IN ('SCHEDULED','IN_PROGRESS') AND ({' OR '.join(clauses)})",  # noqa: S608
                (mapped, mpps_uid or None, *values),
            ).rowcount

    def purge(self, retention_days: int) -> int:
        """Remove pedidos agendados há mais de `retention_days` dias (a modalidade não os usa mais)."""
        cutoff = (date.today() - timedelta(days=max(1, int(retention_days)))).strftime("%Y%m%d")
        with self.database.transaction() as connection:
            removed = connection.execute("DELETE FROM worklist_items WHERE scheduled_date < ?", (cutoff,)).rowcount
            connection.execute("DELETE FROM hl7_messages WHERE created_at < datetime('now', '-30 days')")
            return removed

    # --- Leitura ---------------------------------------------------------------------------
    def get(self, item_id: int) -> dict[str, Any] | None:
        row = self.database.query_one("SELECT * FROM worklist_items WHERE id = ?", (item_id,))
        return dict(row) if row else None

    def list(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
        modality: str | None = None,
        status: str | None = None,
        text: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses, values = ["1 = 1"], []
        if date_from:
            clauses.append("scheduled_date >= ?")
            values.append(normalize_date(date_from))
        if date_to:
            clauses.append("scheduled_date <= ?")
            values.append(normalize_date(date_to))
        if modality:
            clauses.append("modality = ?")
            values.append(modality.strip().upper())
        if status:
            clauses.append("status = ?")
            values.append(status)
        if text and text.strip():
            like = f"%{text.strip()}%"
            clauses.append("(accession_number LIKE ? OR patient_id LIKE ? OR patient_name LIKE ?)")
            values.extend([like, like, like])
        values.append(max(1, min(int(limit), 1000)))
        rows = self.database.query_all(
            f"SELECT * FROM worklist_items WHERE {' AND '.join(clauses)} ORDER BY scheduled_date DESC, scheduled_time DESC, id DESC LIMIT ?",  # noqa: S608
            tuple(values),
        )
        return [dict(row) for row in rows]

    def find_scheduled(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        """Consulta do C-FIND MWL: só pedidos agendados; filtros já traduzidos de DICOM (ver mwl.py)."""
        clauses, values = ["status = 'SCHEDULED'"], []
        for column in ("modality", "station_ae_title", "accession_number", "patient_id", "requested_procedure_id", "step_id", "study_instance_uid"):
            value = filters.get(column)
            if value:
                if "%" in value or "_" in value:
                    clauses.append(f"{column} LIKE ? ESCAPE '!'")
                else:
                    clauses.append(f"{column} = ?")
                values.append(value)
        if filters.get("patient_name"):
            clauses.append("UPPER(patient_name) LIKE UPPER(?) ESCAPE '!'")
            values.append(filters["patient_name"])
        if filters.get("date_from"):
            clauses.append("scheduled_date >= ?")
            values.append(filters["date_from"])
        if filters.get("date_to"):
            clauses.append("scheduled_date <= ?")
            values.append(filters["date_to"])
        rows = self.database.query_all(
            f"SELECT * FROM worklist_items WHERE {' AND '.join(clauses)} ORDER BY scheduled_date, scheduled_time, id LIMIT 500",  # noqa: S608
            tuple(values),
        )
        return [dict(row) for row in rows]

    def counts(self) -> dict[str, int]:
        today = date.today().strftime("%Y%m%d")
        row = self.database.query_one(
            "SELECT SUM(status = 'SCHEDULED' AND scheduled_date = ?) AS today, SUM(status = 'SCHEDULED') AS scheduled, SUM(status = 'IN_PROGRESS') AS in_progress, SUM(status = 'COMPLETED' AND scheduled_date = ?) AS completed_today FROM worklist_items",
            (today, today),
        )
        return {key: int(row[key] or 0) for key in ("today", "scheduled", "in_progress", "completed_today")} if row else {}

    # --- Mensagens HL7 (só metadados) ------------------------------------------------------
    def record_hl7(self, source_ip: str, message_type: str | None, control_id: str | None, ack_code: str, detail: str | None) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO hl7_messages(source_ip, message_type, control_id, ack_code, detail) VALUES (?, ?, ?, ?, ?)",
                (source_ip, (message_type or "")[:20] or None, (control_id or "")[:64] or None, ack_code, (detail or "")[:300] or None),
            )

    def hl7_history(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.database.query_all("SELECT * FROM hl7_messages ORDER BY id DESC LIMIT ?", (max(1, min(limit, 500)),))
        return [dict(row) for row in rows]
