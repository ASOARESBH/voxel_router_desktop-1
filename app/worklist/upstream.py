"""Worklist DICOM de origem: o Router consulta a MWL do RIS (C-FIND SCU) e guarda uma cópia local.

Assim a modalidade continua recebendo a worklist mesmo com o RIS fora do ar, e quem conversa com o
RIS é só o Router. Pedidos que somem da origem dentro da janela consultada viram CANCELADO.
"""

from __future__ import annotations

import time
from datetime import date, timedelta
from typing import Any

from pydicom.dataset import Dataset
from pynetdicom import AE
from pynetdicom.sop_class import ModalityWorklistInformationFind

from app.core.logging import get_logger
from app.worklist.store import WorklistError, WorklistStore

LOGGER = get_logger(__name__)


def _text(dataset: Dataset | None, keyword: str) -> str:
    if dataset is None or keyword not in dataset or dataset.get(keyword) is None:
        return ""
    return str(dataset.get(keyword)).strip()


def query_identifier(day_from: str, day_to: str, modality: str = "", station_ae: str = "") -> Dataset:
    identifier = Dataset()
    for keyword in (
        "AccessionNumber", "PatientName", "PatientID", "PatientBirthDate", "PatientSex", "StudyInstanceUID",
        "RequestedProcedureID", "RequestedProcedureDescription", "ReferringPhysicianName",
    ):
        setattr(identifier, keyword, "")
    step = Dataset()
    step.Modality = modality
    step.ScheduledStationAETitle = station_ae
    step.ScheduledStationName = ""
    step.ScheduledProcedureStepStartDate = f"{day_from}-{day_to}"
    step.ScheduledProcedureStepStartTime = ""
    step.ScheduledProcedureStepID = ""
    step.ScheduledProcedureStepDescription = ""
    identifier.ScheduledProcedureStepSequence = [step]
    identifier.RequestedProcedureCodeSequence = []
    return identifier


def item_fields(result: Dataset) -> dict[str, Any]:
    step = result.ScheduledProcedureStepSequence[0] if "ScheduledProcedureStepSequence" in result and result.ScheduledProcedureStepSequence else None
    code = ""
    if "RequestedProcedureCodeSequence" in result and result.RequestedProcedureCodeSequence:
        code = _text(result.RequestedProcedureCodeSequence[0], "CodeValue")
    return {
        "accession_number": _text(result, "AccessionNumber"),
        "patient_id": _text(result, "PatientID"),
        "patient_name": _text(result, "PatientName"),
        "patient_birth_date": _text(result, "PatientBirthDate") or None,
        "patient_sex": _text(result, "PatientSex"),
        "modality": _text(step, "Modality"),
        "station_ae_title": _text(step, "ScheduledStationAETitle"),
        "station_name": _text(step, "ScheduledStationName"),
        "scheduled_date": _text(step, "ScheduledProcedureStepStartDate") or None,
        "scheduled_time": (_text(step, "ScheduledProcedureStepStartTime") or "")[:6] or None,
        "procedure_code": code,
        "procedure_description": _text(result, "RequestedProcedureDescription") or _text(step, "ScheduledProcedureStepDescription"),
        "requested_procedure_id": _text(result, "RequestedProcedureID"),
        "step_id": _text(step, "ScheduledProcedureStepID"),
        "referring_physician": _text(result, "ReferringPhysicianName"),
        "study_instance_uid": _text(result, "StudyInstanceUID"),
    }


def sync(store: WorklistStore, config: dict[str, Any], calling_ae: str, timeout: int = 30) -> dict[str, Any]:
    """Uma rodada de sincronização. Retorna contagens e o resultado (nunca dados de paciente)."""
    started = time.monotonic()
    days = max(0, min(int(config.get("upstream_days_ahead", 1)), 7))
    day_from = date.today().strftime("%Y%m%d")
    day_to = (date.today() + timedelta(days=days)).strftime("%Y%m%d")
    host, port, called = str(config.get("upstream_host") or ""), int(config.get("upstream_port") or 0), str(config.get("upstream_ae_title") or "")
    if not host or not port or not called:
        return {"ok": False, "code": "NOT_CONFIGURED", "message": "Informe AE, IP e porta da worklist de origem"}
    ae = AE(ae_title=calling_ae)
    ae.connection_timeout = ae.acse_timeout = ae.dimse_timeout = ae.network_timeout = timeout
    ae.add_requested_context(ModalityWorklistInformationFind)
    assoc = ae.associate(host, port, ae_title=called)
    if not assoc.is_established:
        code = "REJECTED" if assoc.is_rejected else "UNAVAILABLE"
        message = f"{called} em {host}:{port} recusou a associação (confira os AE)" if assoc.is_rejected else f"Sem resposta em {host}:{port}"
        LOGGER.warning("worklist_upstream_failed", code=code)
        return {"ok": False, "code": code, "message": message}
    created = updated = invalid = 0
    seen: set[str] = set()
    complete = False
    try:
        identifier = query_identifier(day_from, day_to, str(config.get("upstream_modality") or ""), str(config.get("upstream_station_ae") or ""))
        for status, result in assoc.send_c_find(identifier, ModalityWorklistInformationFind):
            if status is None or "Status" not in status:
                break
            code = int(status.Status)
            if code in (0xFF00, 0xFF01) and result is not None:
                fields = item_fields(result)
                key = "|".join(part for part in (fields["accession_number"], fields["step_id"]) if part)
                try:
                    _, was_created = store.upsert("MWL", key, fields)
                except WorklistError:
                    invalid += 1
                    continue
                seen.add(key)
                created += int(was_created)
                updated += int(not was_created)
            elif code == 0x0000:
                complete = True
            else:
                break
    finally:
        assoc.release()
    cancelled = 0
    if complete:
        # Só com a resposta completa: uma consulta interrompida não pode cancelar pedidos.
        rows = store.database.query_all(
            "SELECT source_key FROM worklist_items WHERE source = 'MWL' AND status = 'SCHEDULED' AND scheduled_date BETWEEN ? AND ?", (day_from, day_to)
        )
        for row in rows:
            if row["source_key"] not in seen:
                cancelled += int(store.set_status_by_source("MWL", row["source_key"], "CANCELLED"))
    result = {
        "ok": complete,
        "code": "SUCCESS" if complete else "INCOMPLETE",
        "message": f"{created} novo(s), {updated} atualizado(s), {cancelled} cancelado(s), {invalid} inválido(s)" if complete else "A worklist de origem não concluiu a resposta",
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
    LOGGER.info("worklist_upstream_sync", code=result["code"], created=created, updated=updated, cancelled=cancelled, invalid=invalid)
    return result
