"""Worker assíncrono de transmissão com limite de concorrência e retry persistente."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from app.cloud.connectors import CloudConnector, CloudConnectorError, DicomCloudConnector, UnavailableCloudConnector, outbound_ae_title
from app.config.settings import Settings
from app.core.database import Database
from app.core.logging import get_logger
from app.queue.manager import QueueItem, QueueManager

LOGGER = get_logger(__name__)


class TransferManager:
    def __init__(self, database: Database, settings: Settings, queue: QueueManager, connector_factory: Callable[[int], CloudConnector] | None = None) -> None:
        self.database = database
        self.settings = settings
        self.queue = queue
        self.connector_factory = connector_factory or self._default_connector
        self._stop_event = asyncio.Event()
        self._semaphore = asyncio.Semaphore(int(settings.get("queue", "max_concurrent_transfers", default=2)))
        self._tasks: set[asyncio.Task[None]] = set()
        # Itens com envio em andamento neste processo: o vigia de SENDING travado nunca os toca.
        self.in_flight: set[int] = set()
        self.last_loop_at: float | None = None

    async def run(self, poll_interval_seconds: float = 1.0) -> None:
        self._stop_event.clear()
        while not self._stop_event.is_set():
            self.last_loop_at = time.time()
            try:
                item = self.queue.claim_next()
            except Exception:
                # Ex.: banco ocupado. Antes, uma exceção aqui encerrava o laço e nada mais era enviado.
                LOGGER.exception("transfer_claim_failed")
                await asyncio.sleep(max(poll_interval_seconds, 5))
                continue
            if item is None:
                await asyncio.sleep(poll_interval_seconds)
                continue
            self.in_flight.add(item.id)
            task = asyncio.create_task(self._process(item))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            await asyncio.sleep(0)
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def stop(self) -> None:
        self._stop_event.set()

    async def process_once(self) -> bool:
        item = self.queue.claim_next()
        if item is None:
            return False
        self.in_flight.add(item.id)
        await self._process(item)
        return True

    async def _process(self, item: QueueItem) -> None:
        async with self._semaphore:
            connector = self.connector_factory(item.destination_id)
            try:
                await connector.connect()
                await connector.authenticate()
                result = await connector.send_study(item.study_id)
                self.queue.complete(
                    item,
                    result.bytes_sent,
                    result.instances_sent,
                    result.remote_reference,
                    result.validation_reference,
                    result.verify_status,
                    result.verify_detail,
                )
            except CloudConnectorError as exc:
                if exc.permanent:
                    message = "Envio rejeitado de forma definitiva; requer ação do operador antes de reenviar."
                else:
                    message = "Destino indisponível; o estudo permanecerá armazenado e será reenviado automaticamente."
                self.queue.fail(item, self._error_code(exc), message, permanent=exc.permanent)
            except Exception:
                # Falha não classificada: nunca descarta o estudo; continua em RETRY.
                LOGGER.exception("transfer_unexpected_failure", queue_id=item.id)
                try:
                    self.queue.fail(item, "TRANSFER_UNEXPECTED", "Falha inesperada na transmissão; o estudo será reenviado automaticamente.")
                except Exception:
                    # Nem a falha pôde ser gravada: o vigia de SENDING devolve o item à fila.
                    LOGGER.exception("transfer_fail_record_failed", queue_id=item.id)
            finally:
                self.in_flight.discard(item.id)
                try:
                    await connector.disconnect()
                except Exception:
                    LOGGER.warning("connector_disconnect_failed", queue_id=item.id)

    def _default_connector(self, destination_id: int) -> CloudConnector:
        destination = self.database.query_one("SELECT kind FROM destinations WHERE id = ?", (destination_id,))
        if destination and destination["kind"] == "DICOM":
            return self.dicom_connector(destination_id)
        return UnavailableCloudConnector()

    def dicom_connector(self, destination_id: int) -> DicomCloudConnector:
        """Conector C-STORE/C-ECHO com o AE de saída da instalação (nunca o AE local do SCP)."""
        return DicomCloudConnector(
            self.database,
            self.settings.paths.storage,
            destination_id,
            outbound_ae_title(self.settings),
            int(self.settings.get("dicom", "association_timeout_seconds", default=15)),
            int(self.settings.get("dicom", "network_timeout_seconds", default=30)),
        )

    @staticmethod
    def _error_code(exc: CloudConnectorError) -> str:
        value = str(exc)
        return value if value.replace("_", "").isalnum() and len(value) <= 64 else "CLOUD_UNAVAILABLE"
