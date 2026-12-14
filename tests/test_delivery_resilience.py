"""Envio resiliente: rotinas supervisionadas, SENDING travado, vigia de conexão e conferência no destino."""

from __future__ import annotations

import asyncio
import socket

import pytest
from pydicom.dataset import Dataset
from pynetdicom import AE, AllStoragePresentationContexts, evt
from pynetdicom.sop_class import StudyRootQueryRetrieveInformationModelFind, Verification

from app.cloud.connectors import DicomCloudConnector, echo_target
from app.core.engine import RouterEngine
from app.dicom.ingest import DicomIngestor
from app.queue.manager import QueueManager
from app.transfer.link import LinkMonitor
from app.transfer.manager import TransferManager
from tests.test_queue import ingest, make_due, queued_item

CALLING_AE = "VOXEL_ROUTER"


def available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
        candidate.bind(("127.0.0.1", 0))
        return int(candidate.getsockname()[1])


def fake_voxel(port: int, find: str | None = "count"):
    """Destino sintético: aceita C-STORE e, conforme `find`, responde C-FIND com contagem, vazio ou não aceita."""
    stored: dict[str, int] = {}

    def on_store(event):
        uid = str(event.dataset.StudyInstanceUID)
        stored[uid] = stored.get(uid, 0) + 1
        return 0x0000

    def on_find(event):
        uid = str(event.identifier.StudyInstanceUID)
        if find == "count" and uid in stored:
            answer = Dataset()
            answer.QueryRetrieveLevel = "STUDY"
            answer.StudyInstanceUID = uid
            answer.NumberOfStudyRelatedInstances = stored[uid]
            yield 0xFF00, answer

    ae = AE(ae_title="DESTINO")
    ae.add_supported_context(Verification)
    for context in AllStoragePresentationContexts:
        ae.add_supported_context(context.abstract_syntax)
    if find is not None:
        ae.add_supported_context(StudyRootQueryRetrieveInformationModelFind)
    server = ae.start_server(("127.0.0.1", port), block=False, evt_handlers=[(evt.EVT_C_STORE, on_store), (evt.EVT_C_FIND, on_find)])
    return server, stored


def verified_destination(database, port: int) -> int:
    with database.transaction() as connection:
        destination_id = int(connection.execute("INSERT INTO destinations(name, kind, ae_title, host, port) VALUES ('VOXEL', 'DICOM', 'DESTINO', '127.0.0.1', ?)", (port,)).lastrowid)
        row = connection.execute("SELECT * FROM destinations WHERE id = ?", (destination_id,)).fetchone()
        connection.execute("UPDATE destinations SET echo_status = 'SUCCESS', echo_target = ? WHERE id = ?", (echo_target(CALLING_AE, row), destination_id))
    return destination_id


async def send_one(database, paths, find: str | None) -> dict:
    port = available_port()
    server, _ = fake_voxel(port, find)
    try:
        destination_id = verified_destination(database, port)
        ingest(DicomIngestor(database, paths))
        study_id = int(database.query_one("SELECT id FROM studies")["id"])
        connector = DicomCloudConnector(database, paths.storage, destination_id, CALLING_AE, association_timeout_seconds=3)
        await connector.connect()
        result = await connector.send_study(study_id)
    finally:
        server.shutdown()
    return {"status": result.verify_status, "detail": result.verify_detail, "instances": result.instances_sent}


@pytest.mark.parametrize(("find", "expected"), [("count", "CONFIRMED"), ("empty", "NOT_FOUND"), (None, "UNSUPPORTED")])
def test_send_verifies_study_on_destination(database, paths, find, expected):
    result = asyncio.run(send_one(database, paths, find))
    assert result["instances"] == 1
    assert result["status"] == expected


def test_not_found_after_send_raises_dashboard_alert(database, paths):
    queue = QueueManager(database)
    queue_id = queued_item(database, paths, queue)
    item = queue.claim_next()
    queue.complete(item, 10, 1, "VOXEL", "C-STORE response accepted", "NOT_FOUND", "não aparece")

    row = database.query_one("SELECT status, verify_status FROM queue WHERE id = ?", (queue_id,))
    assert (row["status"], row["verify_status"]) == ("SENT", "NOT_FOUND")
    assert "VERIFY_NOT_CONFIRMED" in [alert["code"] for alert in queue.backlog_status()["alerts"]]
    assert [row["code"] for row in database.query_all("SELECT code FROM system_events")] == ["VERIFY_NOT_FOUND"]
    assert queue.search(verify="NOT_FOUND")[0]["id"] == queue_id
    assert queue.search(text="PID-QUEUE")[0]["id"] == queue_id
    assert queue.search(status="RETRY") == []
    assert queue.history(queue_id)["attempts"][0]["success"] == 1


def test_stale_sending_returns_to_retry_unless_in_flight(database, paths):
    queue = QueueManager(database)
    queue_id = queued_item(database, paths, queue)
    queue.claim_next()
    with database.transaction() as connection:
        connection.execute("UPDATE queue SET locked_at = datetime('now', '-30 minutes') WHERE id = ?", (queue_id,))

    assert queue.release_stale_sending(10, {queue_id}) == 0
    assert queue.release_stale_sending(10, set()) == 1
    row = database.query_one("SELECT status, last_error_code FROM queue WHERE id = ?", (queue_id,))
    assert (row["status"], row["last_error_code"]) == ("RETRY", "STALE_SENDING")


def test_transfer_loop_survives_database_errors(database, paths, settings):
    queue = QueueManager(database)
    calls = {"n": 0}
    original = queue.claim_next

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database is locked")
        return original()

    queue.claim_next = flaky  # type: ignore[method-assign]
    transfer = TransferManager(database, settings, queue)

    async def scenario():
        task = asyncio.create_task(transfer.run(poll_interval_seconds=0.01))
        await asyncio.sleep(5.3)
        await transfer.stop()
        await asyncio.wait_for(task, 5)

    asyncio.run(scenario())
    assert calls["n"] >= 2


def test_engine_restarts_crashed_worker_and_reports_it(settings, database, monkeypatch):
    settings.update("orthanc", {"enabled": False})
    engine = RouterEngine(settings, database)
    runs = {"n": 0}

    async def crashing():
        runs["n"] += 1
        if runs["n"] == 1:
            raise RuntimeError("falha simulada")
        await asyncio.sleep(3600)

    monkeypatch.setattr(engine.link, "run", crashing)
    monkeypatch.setattr("app.core.engine.asyncio.sleep", _fast_sleep)

    async def scenario():
        engine.start_background_tasks()
        for _ in range(100):
            await _real_sleep(0.01)
            if runs["n"] >= 2:
                break
        status = engine.worker_status()
        await engine.stop()
        return status

    status = asyncio.run(scenario())
    assert runs["n"] == 2
    assert status["workers"]["vigia_conexao"] == {"alive": True, "restarts": 1}
    assert status["all_alive"]
    assert database.query_one("SELECT code FROM system_events WHERE category = 'ENGINE'")["code"] == "WORKER_RESTARTED"


_real_sleep = asyncio.sleep


async def _fast_sleep(seconds: float) -> None:
    await _real_sleep(min(seconds, 0.01))


class FakeVpn:
    def __init__(self) -> None:
        self.calls = 0

    def ensure_running(self) -> bool:
        self.calls += 1
        return self.calls == 1


def test_link_monitor_detects_down_and_up_and_releases_retries(database, paths, settings):
    settings.update("dicom", {"outbound_ae_title": CALLING_AE, "association_timeout_seconds": 2, "network_timeout_seconds": 2})
    queue = QueueManager(database)
    queue_id = queued_item(database, paths, queue)
    with database.transaction() as connection:
        connection.execute("UPDATE destinations SET enabled = 0")
    port = available_port()
    destination_id = verified_destination(database, port)
    transfer = TransferManager(database, settings, queue)
    vpn = FakeVpn()
    monitor = LinkMonitor(database, settings, queue, transfer.dicom_connector, vpn)

    asyncio.run(monitor.check_once())
    assert monitor.snapshot()[0]["status"] == "DOWN"

    # Item em RETRY com backoff longo: ao voltar a conexão, sai na hora.
    with database.transaction() as connection:
        connection.execute("UPDATE queue SET destination_id = ?, status = 'RETRY', next_attempt_at = datetime('now', '+15 minutes') WHERE id = ?", (destination_id, queue_id))
    server, _ = fake_voxel(port)
    try:
        asyncio.run(monitor.check_once())
    finally:
        server.shutdown()
    assert monitor.snapshot()[0]["status"] == "UP"
    due = database.query_one("SELECT next_attempt_at <= CURRENT_TIMESTAMP AS due FROM queue WHERE id = ?", (queue_id,))["due"]
    assert due == 1
    codes = [row["code"] for row in database.query_all("SELECT code FROM system_events ORDER BY id")]
    assert codes == ["VPN_RESTARTED", "LINK_DOWN", "LINK_UP"]
    make_due(database, queue_id)


def test_queue_search_and_verify_api(client, database, paths, settings):
    settings.update("dicom", {"outbound_ae_title": CALLING_AE})
    port = available_port()
    server, stored = fake_voxel(port)
    try:
        queue = QueueManager(database)
        queue_id = queued_item(database, paths, queue)
        destination_id = verified_destination(database, port)
        with database.transaction() as connection:
            connection.execute("UPDATE queue SET destination_id = ? WHERE id = ?", (destination_id, queue_id))
        item = queue.claim_next()
        queue.complete(item, 10, 1)

        # Nada chegou de fato ao destino sintético: a consulta mostra NOT_FOUND.
        response = client.post(f"/api/queue/{queue_id}/verify")
        assert response.status_code == 200 and response.json()["verify_status"] == "NOT_FOUND"
        stored[str(database.query_one("SELECT study_instance_uid FROM studies")["study_instance_uid"])] = 1
        assert client.post(f"/api/queue/{queue_id}/verify").json()["verify_status"] == "CONFIRMED"
    finally:
        server.shutdown()

    assert client.get("/api/queue/search", params={"verify": "CONFIRMED"}).json()[0]["id"] == queue_id
    assert client.get("/api/queue/search", params={"status_filter": "NADA"}).status_code == 400
    assert client.get(f"/api/queue/{queue_id}/history").json()["attempts"]
    assert client.get("/api/queue/999/history").status_code == 404
    assert database.query_one("SELECT COUNT(*) AS n FROM audit_logs WHERE action = 'VERIFY_QUEUE'")["n"] == 2
