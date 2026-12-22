"""Orquestração resiliente do VOXEL Router Engine."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from app.config.settings import Settings
from app.core.database import Database
from app.core.logging import get_logger
from app.dicom.ingest import DicomIngestor
from app.dicom.commitment import StorageCommitmentService
from app.dicom.scp import DicomScp
from app.worklist.service import WorklistService
from app.monitoring.health import HealthMonitor, storage_status
from app.non_dicom.worker import NonDicomWorker
from app.orthanc.client import OrthancClient
from app.queue.manager import QueueManager
from app.security.secrets import SecretStoreError, WindowsSecretStore
from app.transfer.link import LinkMonitor
from app.transfer.manager import TransferManager
from app.vpn.wireguard import WireGuardManager

LOGGER = get_logger(__name__)
# Item em SENDING sem envio em andamento neste processo há mais que isso volta a RETRY.
STALE_SENDING_MINUTES = 10


class RouterEngine:
    def __init__(self, settings: Settings | None = None, database: Database | None = None) -> None:
        self.settings = settings or Settings()
        self.database = database or Database(self.settings.paths)
        self.ingestor = DicomIngestor(self.database, self.settings.paths)
        orthanc_password = None
        try:
            orthanc_password = WindowsSecretStore(self.settings.paths).get("orthanc.internal.password")
        except SecretStoreError:
            # Instalações de desenvolvimento podem não possuir DPAPI/cofre inicializado.
            pass
        self.orthanc = OrthancClient(
            str(self.settings.get("orthanc", "url", default="http://127.0.0.1:8042")),
            int(self.settings.get("orthanc", "timeout_seconds", default=10)),
            "voxel-router-internal" if orthanc_password else None,
            orthanc_password,
        )
        self.scp = DicomScp(
            self.ingestor,
            str(self.settings.get("dicom", "ae_title", default="VOXEL_ROUTER")),
            int(self.settings.get("dicom", "port", default=4242)),
            int(self.settings.get("dicom", "max_associations", default=8)),
            self.orthanc.store_instance_sync if bool(self.settings.get("orthanc", "enabled", default=True)) else None,
            bind_host=str(self.settings.get("dicom", "bind_host", default="0.0.0.0")),
            accept_storage=self.storage_accepts_new_objects,
        )
        self.scp.commitment = StorageCommitmentService(
            self.database,
            self.ingestor.objects_path,
            self.scp.ae_title,
            self.storage_commitment_config,
            self.scp.access.is_allowed,
            int(self.settings.get("dicom", "association_timeout_seconds", default=15)),
        )
        self.worklist = WorklistService(self.settings, self.database, self.scp.access.is_allowed_worklist)
        self.scp.worklist = self.worklist
        self.queue = QueueManager(
            self.database,
            list(self.settings.get("queue", "retry_delays_seconds", default=[30, 120, 300, 900])),
            int(self.settings.get("queue", "pending_alert_minutes", default=60)),
        )
        self.transfer = TransferManager(self.database, self.settings, self.queue)
        self.non_dicom = NonDicomWorker(self.settings, self.database)
        self.vpn = WireGuardManager(self.settings)
        self.link = LinkMonitor(self.database, self.settings, self.queue, self.transfer.dicom_connector, self.vpn)
        self.health = HealthMonitor(self.settings, self.orthanc, self.scp, non_dicom=self.non_dicom, queue=self.queue, vpn=self.vpn, engine=self)
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[Any]] = []
        self._workers: dict[str, asyncio.Task[Any]] = {}
        self.worker_restarts: dict[str, int] = {}

    def initialize(self, start_scp: bool = True) -> dict[str, int]:
        """Inicialização idempotente em ordem segura, apta a recuperação após reboot."""
        self.database.initialize()
        recovered = self.queue.recover_after_restart()
        non_dicom_recovered = self.non_dicom.manager.recover_after_restart()
        ready = self.queue.mark_complete_studies_ready(int(self.settings.get("dicom", "study_quiet_window_seconds", default=30)))
        enqueued = self.queue.enqueue_ready_studies()
        if start_scp:
            self.scp.start()
        LOGGER.info("router_engine_initialized", router_id=self.settings.get("system", "router_id"), recovered_items=recovered, non_dicom_recovered=non_dicom_recovered, ready_studies=ready, enqueued_items=enqueued)
        return {"recovered": recovered, "non_dicom_recovered": non_dicom_recovered, "ready": ready, "enqueued": enqueued}

    def start_background_tasks(self) -> None:
        """Inicia envio, Non-DICOM, reconciliação da fila e retenção no loop asyncio atual."""
        self._stop.clear()
        # Cada rotina roda supervisionada: se cair por exceção, é registrada em Logs e reiniciada.
        # Antes, uma exceção (ex.: banco ocupado) encerrava a rotina em silêncio e o Router parava de enviar.
        workers = {
            "envio": self.transfer.run,
            "non_dicom": self.non_dicom.run,
            "reconciliacao": self._reconcile_loop,
            "retencao": self._retention_loop,
            "vigia_conexao": self.link.run,
            "worklist": self.worklist.run,
        }
        self._workers = {name: asyncio.create_task(self._supervise(name, factory)) for name, factory in workers.items()}
        self._tasks = list(self._workers.values())

    async def _supervise(self, name: str, factory: Any) -> None:
        while not self._stop.is_set():
            try:
                await factory()
                if self._stop.is_set():
                    return
                raise RuntimeError("rotina encerrou sem pedido de parada")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.worker_restarts[name] = self.worker_restarts.get(name, 0) + 1
                LOGGER.exception("engine_worker_restarted", worker=name)
                self._record_event("ENGINE", "ERROR", "WORKER_RESTARTED", f"Rotina '{name}' falhou ({type(exc).__name__}) e foi reiniciada")
                await asyncio.sleep(5)

    def worker_status(self) -> dict[str, Any]:
        workers = {name: {"alive": not task.done(), "restarts": self.worker_restarts.get(name, 0)} for name, task in self._workers.items()}
        return {
            "workers": workers,
            "all_alive": bool(workers) and all(item["alive"] for item in workers.values()),
            "transfer_last_loop_at": self.transfer.last_loop_at,
            "link": self.link.snapshot(),
            "link_last_check_at": self.link.last_check_at,
        }

    def _record_event(self, category: str, severity: str, code: str, message: str) -> None:
        try:
            with self.database.transaction() as connection:
                connection.execute("INSERT INTO system_events(category, severity, code, message) VALUES (?, ?, ?, ?)", (category, severity, code, message[:500]))
        except Exception:
            LOGGER.exception("engine_event_record_failed")

    async def run(self) -> None:
        self.initialize()
        self.start_background_tasks()
        try:
            await self._stop.wait()
        finally:
            await self.stop()

    async def stop(self) -> None:
        if self._stop.is_set() and not self._tasks:
            return
        self._stop.set()
        await self.transfer.stop()
        await self.non_dicom.stop()
        await self.link.stop()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()
        self.scp.stop()
        LOGGER.info("router_engine_stopped")

    async def reconcile_once(self) -> dict[str, int]:
        ready = self.queue.mark_complete_studies_ready(int(self.settings.get("dicom", "study_quiet_window_seconds", default=30)))
        enqueued = self.queue.enqueue_ready_studies()
        return {"ready": ready, "enqueued": enqueued}

    async def _reconcile_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.reconcile_once()
                # SENDING sem worker (tarefa perdida) volta à fila sem depender de reiniciar o serviço.
                self.queue.release_stale_sending(STALE_SENDING_MINUTES, set(self.transfer.in_flight))
            except Exception:
                LOGGER.exception("reconcile_failed")
            await asyncio.sleep(5)

    async def _retention_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.apply_retention_policy()
            except Exception:
                LOGGER.exception("retention_failed")
            await asyncio.sleep(3600)

    def storage_commitment_config(self) -> dict[str, Any]:
        """Lido a cada pedido: alterações em Configurações valem sem reiniciar (exceto ligar/desligar)."""
        return {
            "enabled": bool(self.settings.get("dicom", "storage_commitment_enabled", default=True)),
            "reply": str(self.settings.get("dicom", "storage_commitment_reply", default="auto")),
        }

    def storage_accepts_new_objects(self) -> bool:
        """Em emergência de disco o SCP recusa C-STORE; falha ao medir o disco não bloqueia a recepção."""
        try:
            return storage_status(self.settings)["status"] != "EMERGENCY"
        except OSError:
            LOGGER.warning("storage_status_unavailable")
            return True

    def apply_retention_policy(self) -> int:
        """Remove cópias locais (Router e Orthanc) de estudos VALIDATED há mais de `retention_hours`.

        Só age com `auto_delete` ligado. Estudos em qualquer outro estado nunca são tocados. Se o
        Orthanc não confirmar a remoção, a instância e o arquivo do Router são mantidos para nova
        tentativa na próxima rodada.
        """
        if not bool(self.settings.get("storage", "auto_delete", default=False)):
            return 0
        hours = int(self.settings.get("storage", "retention_hours", default=168))
        cutoff = (datetime.now(UTC) - timedelta(hours=max(hours, 1))).strftime("%Y-%m-%d %H:%M:%S")
        rows = self.database.query_all(
            """SELECT i.id, i.sha256, i.orthanc_instance_id FROM instances i JOIN studies s ON s.id = i.study_id
               WHERE s.status = 'VALIDATED' AND s.validated_at < ?""",
            (cutoff,),
        )
        removed = kept = 0
        for row in rows:
            orthanc_id = row["orthanc_instance_id"]
            if orthanc_id and not self.orthanc.delete_instance_sync(str(orthanc_id)):
                kept += 1
                continue
            with self.database.transaction() as connection:
                # Revalida o estado: uma série tardia pode ter reaberto o estudo desde a consulta.
                still_validated = connection.execute(
                    "SELECT 1 FROM instances i JOIN studies s ON s.id = i.study_id WHERE i.id = ? AND s.status = 'VALIDATED'",
                    (row["id"],),
                ).fetchone()
                if still_validated is None:
                    kept += 1
                    continue
                connection.execute("DELETE FROM instances WHERE id = ?", (row["id"],))
            self.ingestor.instance_path(str(row["sha256"])).unlink(missing_ok=True)
            removed += 1
        if removed or kept:
            LOGGER.info("retention_applied", removed=removed, kept=kept)
        return removed
