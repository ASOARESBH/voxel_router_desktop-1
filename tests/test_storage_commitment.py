"""Storage Commitment (N-ACTION → N-EVENT-REPORT), testes de diagnóstico e select de modalidades."""

from __future__ import annotations

import socket
import threading
import time

import pytest
from pydicom.dataset import Dataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid
from pynetdicom import AE, evt
from pynetdicom.sop_class import StorageCommitmentPushModel, StorageCommitmentPushModelInstance, Verification

from app.dicom.commitment import StorageCommitmentService
from app.dicom.ingest import DicomIngestor
from app.dicom.scp import DicomScp
from tests.test_dicom_access import ROUTER_AE, add_node, synthetic_ct

MODALITY_AE = "DRX_STORE"


def available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
        candidate.bind(("127.0.0.1", 0))
        return int(candidate.getsockname()[1])


class Config:
    def __init__(self, enabled: bool = True, reply: str = "auto") -> None:
        self.values = {"enabled": enabled, "reply": reply}

    def __call__(self) -> dict:
        return dict(self.values)


def make_scp(database, paths, config: Config) -> DicomScp:
    ingestor = DicomIngestor(database, paths)
    server = DicomScp(ingestor, ROUTER_AE, available_port(), bind_host="127.0.0.1")
    server.commitment = StorageCommitmentService(database, ingestor.objects_path, ROUTER_AE, config, server.access.is_allowed, timeout_seconds=3)
    server.start()
    time.sleep(0.1)
    return server


@pytest.fixture
def config():
    return Config()


@pytest.fixture
def scp(database, paths, config):
    server = make_scp(database, paths, config)
    yield server
    server.stop()


def commitment_request(instances: list[tuple[str, str]]) -> Dataset:
    request = Dataset()
    request.TransactionUID = generate_uid()
    items = []
    for class_uid, instance_uid in instances:
        item = Dataset()
        item.ReferencedSOPClassUID = class_uid
        item.ReferencedSOPInstanceUID = instance_uid
        items.append(item)
    request.ReferencedSOPSequence = items
    return request


def store_and_commit(port: int, extra: list[tuple[str, str]] | None = None, keep_open: bool = True):
    """Modalidade sintética: C-STORE de um CT e N-ACTION pedindo confirmação. Devolve (status N-ACTION, eventos)."""
    events: list[tuple[int, Dataset]] = []
    received = threading.Event()

    def on_report(event):
        events.append((int(event.event_type), event.event_information))
        received.set()
        return 0x0000, None

    scu = AE(ae_title=MODALITY_AE)
    scu.acse_timeout = scu.dimse_timeout = 5
    scu.add_requested_context(CTImageStorage, ExplicitVRLittleEndian)
    scu.add_requested_context(StorageCommitmentPushModel)
    assoc = scu.associate("127.0.0.1", port, ae_title=ROUTER_AE, evt_handlers=[(evt.EVT_N_EVENT_REPORT, on_report)])
    assert assoc.is_established
    dataset = synthetic_ct()
    assert assoc.send_c_store(dataset).Status == 0x0000
    request = commitment_request([(CTImageStorage, dataset.SOPInstanceUID), *(extra or [])])
    status, _ = assoc.send_n_action(request, 1, StorageCommitmentPushModel, StorageCommitmentPushModelInstance)
    if keep_open:
        received.wait(5)
        time.sleep(0.3)  # o N-EVENT-REPORT-RSP sai depois que o handler retorna
    assoc.release()
    return status, events, request


def test_commitment_reported_on_same_association(database, scp):
    add_node(database, MODALITY_AE, "127.0.0.1")

    status, events, request = store_and_commit(scp.port)

    assert status.Status == 0x0000
    assert len(events) == 1
    event_type, info = events[0]
    assert event_type == 1
    assert info.TransactionUID == request.TransactionUID
    assert len(info.ReferencedSOPSequence) == 1 and "FailedSOPSequence" not in info
    scp.commitment.wait_idle()
    row = scp.commitment.recent()[0]
    assert (row["status"], row["delivery"], row["requested_count"], row["failed_count"]) == ("SENT", "SAME", 1, 0)


def test_commitment_reports_missing_instances_as_failed(database, scp):
    add_node(database, MODALITY_AE, "127.0.0.1")

    _, events, _ = store_and_commit(scp.port, extra=[(CTImageStorage, generate_uid())])

    event_type, info = events[0]
    assert event_type == 2
    assert len(info.ReferencedSOPSequence) == 1
    assert len(info.FailedSOPSequence) == 1 and info.FailedSOPSequence[0].FailureReason == 0x0112


def fake_modality_scp(port: int, accept_scp_role: bool = True):
    """SCP da modalidade que recebe o N-EVENT-REPORT em nova associação."""
    reports: list[int] = []

    def on_report(event):
        reports.append(int(event.event_type))
        return 0x0000, None

    ae = AE(ae_title=MODALITY_AE)
    ae.add_supported_context(Verification)
    if accept_scp_role:
        ae.add_supported_context(StorageCommitmentPushModel, scu_role=False, scp_role=True)
    server = ae.start_server(("127.0.0.1", port), block=False, evt_handlers=[(evt.EVT_N_EVENT_REPORT, on_report)])
    return server, reports


def test_commitment_reported_on_new_association_when_modality_closes(database, scp):
    modality_port = available_port()
    with database.transaction() as connection:
        connection.execute("INSERT INTO dicom_nodes(name, ae_title, host, port, enabled) VALUES ('DRX', ?, '127.0.0.1', ?, 1)", (MODALITY_AE, modality_port))
    server, reports = fake_modality_scp(modality_port)
    try:
        status, events, _ = store_and_commit(scp.port, keep_open=False)
        scp.commitment.wait_idle()
    finally:
        server.shutdown()

    assert status.Status == 0x0000
    assert events == []
    assert reports == [1]
    row = scp.commitment.recent()[0]
    assert (row["status"], row["delivery"]) == ("SENT", "NEW")


def test_commitment_failure_is_recorded_when_modality_is_unreachable(database, scp, config):
    config.values["reply"] = "new"
    with database.transaction() as connection:
        connection.execute("INSERT INTO dicom_nodes(name, ae_title, host, port, enabled) VALUES ('DRX', ?, '127.0.0.1', ?, 1)", (MODALITY_AE, available_port()))

    store_and_commit(scp.port, keep_open=False)
    scp.commitment.wait_idle()

    row = scp.commitment.recent()[0]
    assert row["status"] == "FAILED" and row["delivery"] == "NEW" and "sem resposta" in row["error"]


def test_commitment_disabled_is_not_negotiated(database, paths):
    add_node(database, MODALITY_AE, "127.0.0.1")
    server = make_scp(database, paths, Config(enabled=False))
    try:
        scu = AE(ae_title=MODALITY_AE)
        scu.add_requested_context(StorageCommitmentPushModel)
        scu.add_requested_context(CTImageStorage, ExplicitVRLittleEndian)
        assoc = scu.associate("127.0.0.1", server.port, ae_title=ROUTER_AE)
        assert assoc.is_established
        assert StorageCommitmentPushModel not in [context.abstract_syntax for context in assoc.accepted_contexts]
        assoc.release()
        assert not server.commitment_active
    finally:
        server.stop()


def test_commitment_from_unregistered_origin_is_rejected(database, scp):
    scu = AE(ae_title="DESCONHECIDO")
    scu.acse_timeout = 5
    scu.add_requested_context(StorageCommitmentPushModel)
    assert scu.associate("127.0.0.1", scp.port, ae_title=ROUTER_AE).is_rejected


# --- API: modalidades e diagnóstico ----------------------------------------------------------
def test_modality_codes_and_validation(client, database):
    codes = {item["code"] for item in client.get("/api/dicom/modality-codes").json()}
    assert {"CR", "DX", "CT", "MR", "US", "MG", "OT"} <= codes

    base = {"name": "Raio X", "ae_title": "DRX", "host": "10.0.0.5", "port": 104}
    assert client.post("/api/modalities", json={**base, "modality": "RAIO X"}).status_code == 422
    created = client.post("/api/modalities", json={**base, "modality": " dx "})
    assert created.status_code == 201
    assert database.query_one("SELECT modality FROM dicom_nodes WHERE id = ?", (created.json()["id"],))["modality"] == "DX"

    # Registro antigo com texto livre continua editável sem trocar a modalidade.
    with database.transaction() as connection:
        legacy = connection.execute("INSERT INTO dicom_nodes(name, ae_title, host, port, modality) VALUES ('Antigo', 'OLD', '10.0.0.6', 104, 'RX')").lastrowid
    update = {"name": "Antigo", "ae_title": "OLD", "host": "10.0.0.6", "port": 104, "modality": "RX", "enabled": False}
    assert client.put(f"/api/modalities/{legacy}", json=update).status_code == 204
    assert client.put(f"/api/modalities/{legacy}", json={**update, "modality": "XYZ"}).status_code == 422


def test_commitment_settings_validation(client):
    assert client.patch("/api/settings/dicom", json={"values": {"storage_commitment_reply": "talvez"}}).status_code == 422
    assert client.patch("/api/settings/dicom", json={"values": {"storage_commitment_enabled": "sim"}}).status_code == 422
    assert client.patch("/api/settings/dicom", json={"values": {"storage_commitment_reply": "new", "storage_commitment_enabled": False}}).status_code == 200
    overview = client.get("/api/diagnostics").json()
    assert overview["storage_commitment"]["reply"] == "new" and overview["storage_commitment"]["enabled"] is False
    assert overview["reply_modes"] == ["auto", "same", "new"]


def test_diagnostic_tests_against_synthetic_modality(client, database):
    modality_port = available_port()
    with database.transaction() as connection:
        node_id = connection.execute("INSERT INTO dicom_nodes(name, ae_title, host, port) VALUES ('DRX', ?, '127.0.0.1', ?)", (MODALITY_AE, modality_port)).lastrowid
        cidr_id = connection.execute("INSERT INTO dicom_nodes(name, ae_title, host, port) VALUES ('Faixa', 'US1', '10.0.0.0/24', 104)").lastrowid

    assert client.post(f"/api/diagnostics/modalities/{node_id}/echo").json()["code"] == "UNAVAILABLE"
    assert client.post(f"/api/diagnostics/modalities/{cidr_id}/echo").status_code == 400
    assert client.post("/api/diagnostics/local-echo").json()["code"] == "SCP_STOPPED"

    server, _ = fake_modality_scp(modality_port)
    try:
        echo = client.post(f"/api/diagnostics/modalities/{node_id}/echo").json()
        commitment = client.post(f"/api/diagnostics/modalities/{node_id}/commitment").json()
    finally:
        server.shutdown()
    assert echo["ok"] and echo["code"] == "SUCCESS"
    assert commitment["ok"] and commitment["code"] == "SUCCESS"

    other_port = available_port()
    with database.transaction() as connection:
        connection.execute("UPDATE dicom_nodes SET port = ? WHERE id = ?", (other_port, node_id))
    server, _ = fake_modality_scp(other_port, accept_scp_role=False)
    try:
        assert client.post(f"/api/diagnostics/modalities/{node_id}/commitment").json()["code"] == "CONTEXT_REJECTED"
    finally:
        server.shutdown()

    actions = {row["action"] for row in database.query_all("SELECT action FROM audit_logs")}
    assert {"TEST_MODALITY_ECHO", "TEST_MODALITY_COMMITMENT", "TEST_LOCAL_ECHO"} <= actions
