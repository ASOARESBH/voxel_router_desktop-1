"""Tradução entre a worklist local e DICOM: C-FIND MWL (consulta) e MPPS (andamento do exame)."""

from __future__ import annotations

from typing import Any

from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

# Status C-FIND / N-CREATE / N-SET.
STATUS_SUCCESS = 0x0000
STATUS_PENDING = 0xFF00
STATUS_UNABLE_TO_PROCESS = 0xC000
STATUS_NOT_AUTHORIZED = 0x0124
STATUS_PROCESSING_FAILURE = 0x0110


def _value(dataset: Dataset | None, keyword: str) -> str:
    if dataset is None or keyword not in dataset:
        return ""
    value = dataset.get(keyword)
    return "" if value is None else str(value).strip()


def wildcard(value: str) -> str:
    """Padrão DICOM (* e ?) para LIKE do SQLite com ESCAPE '!'."""
    escaped = value.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return escaped.replace("*", "%").replace("?", "_")


def date_range(value: str) -> tuple[str | None, str | None]:
    """DA de consulta: "AAAAMMDD", "AAAAMMDD-AAAAMMDD", "-AAAAMMDD" ou "AAAAMMDD-"."""
    text = value.replace(" ", "")
    if not text:
        return None, None
    if "-" not in text:
        return text[:8], text[:8]
    start, _, end = text.partition("-")
    return (start[:8] or None), (end[:8] or None)


def query_filters(identifier: Dataset) -> dict[str, Any]:
    """Filtros de um identificador C-FIND MWL (chaves vazias = universal, só retorno)."""
    step = None
    if "ScheduledProcedureStepSequence" in identifier and identifier.ScheduledProcedureStepSequence:
        step = identifier.ScheduledProcedureStepSequence[0]
    filters: dict[str, Any] = {}
    for column, value in (
        ("modality", _value(step, "Modality")),
        ("station_ae_title", _value(step, "ScheduledStationAETitle")),
        ("step_id", _value(step, "ScheduledProcedureStepID")),
        ("accession_number", _value(identifier, "AccessionNumber")),
        ("patient_id", _value(identifier, "PatientID")),
        ("requested_procedure_id", _value(identifier, "RequestedProcedureID")),
        ("study_instance_uid", _value(identifier, "StudyInstanceUID")),
    ):
        if value and value != "*":
            filters[column] = wildcard(value)
    name = _value(identifier, "PatientName")
    if name and name != "*":
        # Componentes vazios do PN (ex.: "SILVA^*") seguem como curinga.
        filters["patient_name"] = wildcard(name.rstrip("^") + ("" if name.endswith("*") else "*"))
    filters["date_from"], filters["date_to"] = date_range(_value(step, "ScheduledProcedureStepStartDate"))
    return filters


def response(item: dict[str, Any], identifier: Dataset, charset: str = "ISO_IR 192") -> Dataset:
    """Monta a resposta com os atributos do perfil MWL (o que a modalidade pediu e o básico do IHE SWF)."""
    data = Dataset()
    data.SpecificCharacterSet = charset
    data.AccessionNumber = item["accession_number"]
    data.ReferringPhysicianName = item.get("referring_physician") or ""
    data.PatientName = item["patient_name"]
    data.PatientID = item["patient_id"]
    data.PatientBirthDate = item.get("patient_birth_date") or ""
    data.PatientSex = item.get("patient_sex") or ""
    data.StudyInstanceUID = item["study_instance_uid"]
    data.RequestedProcedureID = item.get("requested_procedure_id") or item["accession_number"]
    data.RequestedProcedureDescription = item.get("procedure_description") or ""
    data.RequestedProcedurePriority = ""
    code = item.get("procedure_code")
    if code:
        coded = Dataset()
        coded.CodeValue = code
        coded.CodingSchemeDesignator = "L"
        coded.CodeMeaning = (item.get("procedure_description") or code)[:64]
        data.RequestedProcedureCodeSequence = Sequence([coded])
    else:
        data.RequestedProcedureCodeSequence = Sequence([])
    step = Dataset()
    step.Modality = item["modality"]
    step.ScheduledStationAETitle = item.get("station_ae_title") or ""
    step.ScheduledStationName = item.get("station_name") or ""
    step.ScheduledProcedureStepStartDate = item["scheduled_date"]
    step.ScheduledProcedureStepStartTime = item.get("scheduled_time") or ""
    step.ScheduledPerformingPhysicianName = ""
    step.ScheduledProcedureStepDescription = item.get("procedure_description") or ""
    step.ScheduledProcedureStepID = item.get("step_id") or item["accession_number"]
    step.ScheduledProcedureStepStatus = "SCHEDULED"
    step.ScheduledProtocolCodeSequence = Sequence([])
    data.ScheduledProcedureStepSequence = Sequence([step])
    # Atributos pedidos pela modalidade que o Router não guarda voltam vazios (exigência do C-FIND).
    for element in identifier:
        if element.keyword and element.keyword not in data and element.keyword != "QueryRetrieveLevel":
            data.add_new(element.tag, element.VR, None)
    return data


def mpps_references(dataset: Dataset | None) -> tuple[str, str | None, str | None, str | None]:
    """(status, accession, step_id, study_uid) de um N-CREATE/N-SET do MPPS."""
    status = _value(dataset, "PerformedProcedureStepStatus")
    accession = step_id = study_uid = None
    if dataset is not None and "ScheduledStepAttributesSequence" in dataset and dataset.ScheduledStepAttributesSequence:
        attributes = dataset.ScheduledStepAttributesSequence[0]
        accession = _value(attributes, "AccessionNumber") or None
        step_id = _value(attributes, "ScheduledProcedureStepID") or None
        study_uid = _value(attributes, "StudyInstanceUID") or None
    return status, accession, step_id, study_uid
