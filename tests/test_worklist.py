"""Worklist: cadastro, HL7 (MLLP), C-FIND MWL, MPPS, sincronização com a origem e API. Só dados sintéticos."""

from __future__ import annotations

import asyncio
import socket
import time
from datetime import date

import pytest
from pydicom.dataset import Dataset
from pydicom.uid import generate_uid
from pynetdicom import AE, evt
from pynetdicom.sop_class import ModalityPerformedProcedureStep, ModalityWorklistInformationFind

from app.dicom.ingest import DicomIngestor
from app.dicom.scp import DicomScp
from app.worklist import mwl
from app.worklist.hl7 import END_BLOCK, START_BLOCK, Hl7Handler, Message, MllpServer, build_ack, valid_mapping
from app.worklist.service import WorklistService
from app.worklist.store import WorklistError, WorklistStore
from app.worklist.upstream import sync

ROUTER_AE = "VOXEL_ROUTER_T"
TODAY = date.today().strftime("%Y%m%d")


def available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
        candidate.bind(("127.0.0.1", 0))
        return int(candidate.getsockname()[1])


def item(**overrides):
    data = {
        "accession_number": "ACC001",
        "patient_id": "PID-SINT-1",
        "patient_name": "TESTE^SINTETICO",
        "patient_birth_date": "1980-01-02",
        "patient_sex": "F",
        "modality": "ct",
        "station_ae_title": "CT_SALA1",
        "scheduled_date": TODAY,
        "scheduled_time": "08:30",
        "procedure_description": "TC CRANIO",
    }
    data.update(overrides)
    return data


def obr(order, accession, station, modality, when):
    fields = [""] * 37
    fields[0], fields[1], fields[2], fields[3], fields[4] = "OBR", "1", order, f"{order}F", "TCCR^TC DE CRANIO"
    fields[18], fields[21], fields[24], fields[36] = accession, station, modality, when
    return "|".join(fields)


def orm(control="NW", accession="ACC100", order="ORD100", modality="CT", station="CT_SALA1", when=None):
    when = when or f"{TODAY}0930"
    segments = [
        f"MSH|^~\\&|HIS|HOSP|VOXES|ROUTER|{TODAY}0900||ORM^O01|MSG{order}{control}|P|2.5",
        "PID|1||PID-SINT-9^^^HOSP||SINTETICO^PACIENTE^DA||19700315|M",
        "PV1|1|O||||||123^MEDICO^SOLICITANTE",
        f"ORC|{control}|{order}|{order}F||SC",
        obr(order, accession, station, modality, when),
    ]
    return "\r".join(segments) + "\r"


# --- Cadastro ------------------------------------------------------------------------------
def test_store_normalizes_and_generates_uid(database):
    store = WorklistStore(database)
    item_id, created = store.upsert("MANUAL", "ACC001", item())
    row = store.get(item_id)
    assert created
    assert row["modality"] == "CT" and row["station_ae_title"] == "CT_SALA1"
    assert row["patient_birth_date"] == "19800102" and row["scheduled_time"] == "0830"
    assert row["step_id"] == "ACC001" and row["requested_procedure_id"] == "ACC001"
    assert row["study_instance_uid"].count(".") > 3
    # Atualização sem UID mantém o UID já entregue à modalidade.
    store.upsert("MANUAL", "ACC001", item(procedure_description="TC CRANIO SEM CONTRASTE"))
    assert store.get(item_id)["study_instance_uid"] == row["study_instance_uid"]


@pytest.mark.parametrize("override", [{"patient_name": ""}, {"scheduled_date": "2026-02-30"}, {"scheduled_time": "25:00"}, {"study_instance_uid": "abc"}])
def test_store_rejects_invalid(database, override):
    with pytest.raises(WorklistError):
        WorklistStore(database).upsert("MANUAL", "X", item(**override))


def test_performed_item_is_not_cancelled_or_rescheduled(database):
    store = WorklistStore(database)
    item_id, _ = store.upsert("HL7", "ORD1", item())
    store.set_status(item_id, "COMPLETED")
    assert store.set_status_by_source("HL7", "ORD1", "CANCELLED") is False
    store.upsert("HL7", "ORD1", item())
    assert store.get(item_id)["status"] == "COMPLETED"


# --- HL7 -----------------------------------------------------------------------------------
def test_hl7_order_new_update_and_cancel(database):
    store = WorklistStore(database)
    handler = Hl7Handler(store)
    assert handler.handle(Message.parse(orm())) == ("AA", "Pedido incluído")
    row = store.list()[0]
    assert row["source"] == "HL7" and row["source_key"] == "ORD100F"
    assert row["accession_number"] == "ACC100" and row["modality"] == "CT" and row["station_ae_title"] == "CT_SALA1"
    assert row["patient_name"] == "SINTETICO^PACIENTE^DA" and row["patient_birth_date"] == "19700315"
    assert row["referring_physician"] == "MEDICO^SOLICITANTE"
    assert row["scheduled_date"] == TODAY and row["scheduled_time"] == "0930"
    assert row["procedure_code"] == "TCCR" and row["procedure_description"] == "TC DE CRANIO"
    assert handler.handle(Message.parse(orm(control="XO", when=f"{TODAY}1000")))[1] == "Pedido atualizado"
    assert store.list()[0]["scheduled_time"] == "1000"
    assert handler.handle(Message.parse(orm(control="CA")))[0] == "AA"
    assert store.list()[0]["status"] == "CANCELLED"


def test_hl7_omi_uses_ipc_and_adt_updates_patient(database):
    store = WorklistStore(database)
    handler = Hl7Handler(store)
    uid = generate_uid()
    message = "\r".join([
        f"MSH|^~\\&|RIS|HOSP|VOXES|ROUTER|{TODAY}||OMI^O23|M1|P|2.5",
        "PID|1||PID-SINT-7||SINTETICO^MARIA||19900101|F",
        "ORC|NW|P7|F7",
        "OBR|1|P7|F7|RX01^RX TORAX",
        f"TQ1|1||||||{TODAY}1100",
        f"IPC|ACC7|RP7|{uid}|SPS7|DX||||DX_SALA2",
    ])
    assert handler.handle(Message.parse(message))[0] == "AA"
    row = store.list()[0]
    assert (row["accession_number"], row["requested_procedure_id"], row["step_id"], row["modality"], row["station_ae_title"]) == ("ACC7", "RP7", "SPS7", "DX", "DX_SALA2")
    assert row["study_instance_uid"] == uid and row["scheduled_time"] == "1100"
    adt = f"MSH|^~\\&|HIS|HOSP|VOXES|ROUTER|{TODAY}||ADT^A08|M2|P|2.5\rPID|1||PID-SINT-7||SINTETICA^MARIA^S||19900102|F"
    assert handler.handle(Message.parse(adt))[0] == "AA"
    row = store.list()[0]
    assert row["patient_name"] == "SINTETICA^MARIA^S" and row["patient_birth_date"] == "19900102"


def test_hl7_rejects_unsupported_and_escapes():
    message = Message.parse(f"MSH|^~\\&|A|B|C|D|{TODAY}||ORU^R01|M3|P|2.5\rPID|1||X||NOME\\S\\COM\\F\\SEP")
    assert message.get("PID", 5) == "NOME^COM|SEP"
    assert Hl7Handler(None).handle(message)[0] == "AR"
    ack = build_ack(message, "AA", "ok", "VR-TESTE")
    assert ack.startswith(START_BLOCK) and ack.endswith(END_BLOCK)
    assert b"MSA|AA|M3|ok" in ack


def test_hl7_mapping_validation():
    assert valid_mapping({"accession": "obr-19"})["accession"] == "OBR-19"
    with pytest.raises(ValueError):
        valid_mapping({"accession": "OBR19; DROP"})
    with pytest.raises(ValueError):
        valid_mapping({"desconhecido": "OBR-1"})


def test_mllp_server_acks_and_rejects_unlisted_source(database):
    store = WorklistStore(database)

    async def scenario():
        port = available_port()
        server = MllpServer(Hl7Handler(store), "127.0.0.1", port, ["127.0.0.1/32"], "VR-TESTE")
        await server.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(START_BLOCK + orm().encode() + END_BLOCK)
            await writer.drain()
            ack = await asyncio.wait_for(reader.readuntil(END_BLOCK), 5)
            writer.close()
            blocked = MllpServer(Hl7Handler(store), "127.0.0.1", available_port(), ["10.0.0.0/8"], "VR-TESTE")
            await blocked.start()
            reader2, writer2 = await asyncio.open_connection("127.0.0.1", blocked.port)
            closed = await asyncio.wait_for(reader2.read(), 5)
            writer2.close()
            await blocked.stop()
            return ack, closed
        finally:
            await server.stop()

    ack, closed = asyncio.run(scenario())
    assert b"MSA|AA|MSGORD100NW" in ack
    assert closed == b""
    history = store.hl7_history()
    assert [row["ack_code"] for row in history] == ["AR", "AA"]
    assert history[1]["message_type"] == "ORM^O01"
    # O log de mensagens guarda só metadados: nada do paciente.
    assert all("SINTETICO" not in str(row) for row in history)


# --- DICOM: C-FIND MWL e MPPS ----------------------------------------------------------------
@pytest.fixture
def worklist_scp(settings, database, paths):
    access_node(database)
    scp = DicomScp(DicomIngestor(database, paths), ROUTER_AE, available_port(), bind_host="127.0.0.1")
    service = WorklistService(settings, database, scp.access.is_allowed_worklist)
    scp.worklist = service
    scp.start()
    time.sleep(0.1)
    yield scp, service
    scp.stop()


def access_node(database):
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO dicom_nodes(name, ae_title, host, port, enabled, worklist_ae_title) VALUES ('TC', 'CT_STORE', '127.0.0.1', 104, 1, 'CT_MWL')"
        )


def find(port, calling, identifier):
    ae = AE(ae_title=calling)
    ae.add_requested_context(ModalityWorklistInformationFind)
    assoc = ae.associate("127.0.0.1", port, ae_title=ROUTER_AE)
    if not assoc.is_established:
        return None
    results = list(assoc.send_c_find(identifier, ModalityWorklistInformationFind))
    assoc.release()
    return results


def mwl_query(modality="CT", station=""):
    identifier = Dataset()
    identifier.PatientName = ""
    identifier.PatientID = ""
    identifier.AccessionNumber = ""
    identifier.StudyInstanceUID = ""
    identifier.PatientWeight = ""
    step = Dataset()
    step.Modality = modality
    step.ScheduledStationAETitle = station
    step.ScheduledProcedureStepStartDate = TODAY
    step.ScheduledProcedureStepStartTime = ""
    identifier.ScheduledProcedureStepSequence = [step]
    return identifier


def test_mwl_find_returns_scheduled_items_to_worklist_ae(worklist_scp, database):
    scp, service = worklist_scp
    service.store.upsert("MANUAL", "ACC001", item())
    service.store.upsert("MANUAL", "ACC002", item(accession_number="ACC002", modality="MR"))
    cancelled, _ = service.store.upsert("MANUAL", "ACC003", item(accession_number="ACC003"))
    service.store.set_status(cancelled, "CANCELLED")
    results = find(scp.port, "CT_MWL", mwl_query())
    pending = [data for status, data in results if int(status.Status) == 0xFF00]
    assert int(results[-1][0].Status) == 0x0000
    assert [data.AccessionNumber for data in pending] == ["ACC001"]
    answer = pending[0]
    assert str(answer.PatientName) == "TESTE^SINTETICO" and answer.ScheduledProcedureStepSequence[0].ScheduledStationAETitle == "CT_SALA1"
    assert "PatientWeight" in answer  # chave pedida e não guardada volta vazia
    # O AE de envio também consulta; filtro por estação que não existe não devolve nada.
    results = find(scp.port, "CT_STORE", mwl_query(station="OUTRA"))
    assert [int(status.Status) for status, _ in results] == [0x0000]


def test_mwl_find_rejected_for_unregistered_ae(worklist_scp):
    scp, _ = worklist_scp
    assert find(scp.port, "INTRUSO", mwl_query()) is None


def test_mpps_moves_item_to_in_progress_and_completed(worklist_scp):
    scp, service = worklist_scp
    item_id, _ = service.store.upsert("MANUAL", "ACC001", item())
    uid = service.store.get(item_id)["study_instance_uid"]
    ae = AE(ae_title="CT_MWL")
    ae.add_requested_context(ModalityPerformedProcedureStep)
    assoc = ae.associate("127.0.0.1", scp.port, ae_title=ROUTER_AE)
    assert assoc.is_established
    instance = generate_uid()
    created = Dataset()
    created.PerformedProcedureStepStatus = "IN PROGRESS"
    attributes = Dataset()
    attributes.AccessionNumber = "ACC001"
    attributes.StudyInstanceUID = uid
    attributes.ScheduledProcedureStepID = "ACC001"
    created.ScheduledStepAttributesSequence = [attributes]
    status, _ = assoc.send_n_create(created, ModalityPerformedProcedureStep, instance)
    assert int(status.Status) == 0x0000
    assert service.store.get(item_id)["status"] == "IN_PROGRESS"
    final = Dataset()
    final.PerformedProcedureStepStatus = "COMPLETED"
    status, _ = assoc.send_n_set(final, ModalityPerformedProcedureStep, instance)
    assoc.release()
    assert int(status.Status) == 0x0000
    assert service.store.get(item_id)["status"] == "COMPLETED"
    # Concluído não aparece mais na worklist.
    assert [int(s.Status) for s, _ in find(scp.port, "CT_MWL", mwl_query())] == [0x0000]


def test_worklist_disabled_does_not_negotiate_mwl(settings, database, paths):
    settings.update("worklist", {"enabled": False})
    access_node(database)
    scp = DicomScp(DicomIngestor(database, paths), ROUTER_AE, available_port(), bind_host="127.0.0.1")
    scp.worklist = WorklistService(settings, database, scp.access.is_allowed_worklist)
    scp.start()
    try:
        time.sleep(0.1)
        assert scp.worklist_active is False
        assert find(scp.port, "CT_MWL", mwl_query()) is None
    finally:
        scp.stop()


def test_query_filters_translate_wildcards():
    identifier = mwl_query(modality="CT", station="CT_*")
    identifier.PatientName = "SILVA*"
    filters = mwl.query_filters(identifier)
    assert filters["station_ae_title"] == "CT!_%"
    assert filters["patient_name"] == "SILVA%"
    assert filters["date_from"] == TODAY == filters["date_to"]
    assert mwl.date_range("20260101-") == ("20260101", None)


# --- Worklist de origem (C-FIND SCU) ---------------------------------------------------------
def test_upstream_sync_imports_and_cancels_missing(database):
    store = WorklistStore(database)
    port = available_port()
    answers = [item(accession_number="UP1"), item(accession_number="UP2", modality="MR")]

    def on_find(event):
        for data in answers:
            result = Dataset()
            result.AccessionNumber = data["accession_number"]
            result.PatientName = data["patient_name"]
            result.PatientID = data["patient_id"]
            result.StudyInstanceUID = generate_uid()
            step = Dataset()
            step.Modality = data["modality"].upper()
            step.ScheduledProcedureStepStartDate = TODAY
            step.ScheduledProcedureStepID = "S-" + data["accession_number"]
            result.ScheduledProcedureStepSequence = [step]
            yield 0xFF00, result
        yield 0x0000, None

    ris = AE(ae_title="RIS_MWL")
    ris.add_supported_context(ModalityWorklistInformationFind)
    server = ris.start_server(("127.0.0.1", port), block=False, evt_handlers=[(evt.EVT_C_FIND, on_find)])
    try:
        config = {"upstream_host": "127.0.0.1", "upstream_port": port, "upstream_ae_title": "RIS_MWL", "upstream_days_ahead": 0}
        result = sync(store, config, "VOXEL_ROUTER_T", timeout=5)
        assert result["ok"] and result["message"].startswith("2 novo(s)")
        answers.pop()
        result = sync(store, config, "VOXEL_ROUTER_T", timeout=5)
        assert "1 cancelado(s)" in result["message"]
        statuses = {row["accession_number"]: row["status"] for row in store.list()}
        assert statuses == {"UP1": "SCHEDULED", "UP2": "CANCELLED"}
    finally:
        server.shutdown()


def test_upstream_unavailable_does_not_cancel(database):
    store = WorklistStore(database)
    store.upsert("MWL", "UP9|S9", item(accession_number="UP9"))
    result = sync(store, {"upstream_host": "127.0.0.1", "upstream_port": available_port(), "upstream_ae_title": "RIS"}, "VOXEL_ROUTER_T", timeout=2)
    assert result["ok"] is False and result["code"] == "UNAVAILABLE"
    assert store.list()[0]["status"] == "SCHEDULED"


# --- API -------------------------------------------------------------------------------------
def test_api_manual_item_lifecycle_and_audit(client, database):
    created = client.post("/api/worklist/items", json=item())
    assert created.status_code == 201, created.text
    item_id = created.json()["id"]
    assert client.post("/api/worklist/items", json=item()).status_code == 409
    listed = client.get("/api/worklist", params={"q": "ACC001"}).json()
    assert [row["id"] for row in listed] == [item_id]
    assert client.put(f"/api/worklist/items/{item_id}", json=item(scheduled_time="1015")).status_code == 204
    assert client.post(f"/api/worklist/items/{item_id}/status", json={"status": "CANCELLED"}).status_code == 204
    assert client.get("/api/worklist", params={"status_filter": "CANCELLED"}).json()[0]["scheduled_time"] == "1015"
    assert client.post("/api/worklist/items", json=item(accession_number="X2", modality="ZZ")).status_code == 422
    audit = [row["action"] for row in database.query_all("SELECT action FROM audit_logs ORDER BY id")]
    assert {"CREATE_WORKLIST_ITEM", "UPDATE_WORKLIST_ITEM", "UPDATE_WORKLIST_STATUS"} <= set(audit)
    details = " ".join(str(row["details"]) for row in database.query_all("SELECT details FROM audit_logs"))
    assert "SINTETICO" not in details and "PID-SINT" not in details


def test_api_hl7_item_cannot_be_edited(client, database):
    item_id, _ = WorklistStore(database).upsert("HL7", "ORD1", item())
    assert client.put(f"/api/worklist/items/{item_id}", json=item()).status_code == 409


def test_api_config_validation(client):
    assert client.put("/api/worklist/config", json={"hl7_enabled": True}).status_code == 422
    assert client.put("/api/worklist/config", json={"hl7_allowed_sources": ["texto"]}).status_code == 422
    assert client.put("/api/worklist/config", json={"hl7_mapping": {"accession": "XX"}}).status_code == 422
    assert client.put("/api/worklist/config", json={"upstream_enabled": True}).status_code == 422
    saved = client.put("/api/worklist/config", json={"hl7_allowed_sources": ["192.168.0.10"], "hl7_mapping": {"accession": "obr-19"}, "retention_days": 10})
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["hl7_allowed_sources"] == ["192.168.0.10"] and body["hl7_mapping"]["accession"] == "OBR-19"
    status = client.get("/api/worklist/status").json()
    assert status["enabled"] is True and status["hl7"]["running"] is False


def test_modality_accepts_worklist_ae(client):
    payload = {"name": "TC Sala 1", "ae_title": "CT_STORE", "host": "192.168.0.20", "port": 104, "modality": "CT", "worklist_ae_title": "CT_MWL"}
    node_id = client.post("/api/modalities", json=payload).json()["id"]
    row = next(row for row in client.get("/api/modalities").json() if row["id"] == node_id)
    assert row["worklist_ae_title"] == "CT_MWL"
    assert client.put(f"/api/modalities/{node_id}", json={**payload, "worklist_ae_title": ""}).status_code == 204
    row = next(row for row in client.get("/api/modalities").json() if row["id"] == node_id)
    assert row["worklist_ae_title"] is None
