"""Vigia da conexão com o VOXEL: C-ECHO periódico aos destinos habilitados e túnel VPN no ar.

Com o Router ocioso, nada passava pelo túnel e uma queda só era percebida no próximo envio (com
backoff de até 15 min). O vigia:
- mantém tráfego no túnel e detecta queda/retorno (eventos LINK_DOWN / LINK_UP em Logs);
- ao voltar, libera na hora os itens em RETRY daquele destino;
- reinicia o serviço do túnel VOXEL VPN se ele estiver configurado e parado.
O resultado fica só em memória: não altera o C-ECHO validado do destino (que libera o envio).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

from app.cloud.connectors import DicomCloudConnector, echo_verified, outbound_ae_title
from app.config.settings import Settings
from app.core.database import Database
from app.core.logging import get_logger
from app.queue.manager import QueueManager

LOGGER = get_logger(__name__)
DEFAULT_LINK_CHECK_SECONDS = 60


class LinkMonitor:
    def __init__(
        self,
        database: Database,
        settings: Settings,
        queue: QueueManager,
        connector_factory: Callable[[int], DicomCloudConnector],
        vpn: Any | None = None,
    ) -> None:
        self.database = database
        self.settings = settings
        self.queue = queue
        self.connector_factory = connector_factory
        self.vpn = vpn
        self.state: dict[int, dict[str, Any]] = {}
        self.last_check_at: float | None = None
        self._stop = asyncio.Event()

    def interval(self) -> int:
        return max(15, int(self.settings.get("queue", "link_check_seconds", default=DEFAULT_LINK_CHECK_SECONDS)))

    async def run(self) -> None:
        self._stop.clear()
        while not self._stop.is_set():
            try:
                await self.check_once()
            except Exception:
                LOGGER.exception("link_check_failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval())
            except TimeoutError:
                pass

    async def stop(self) -> None:
        self._stop.set()

    async def check_once(self) -> dict[int, dict[str, Any]]:
        self.last_check_at = time.time()
        await self._ensure_vpn()
        calling_ae = outbound_ae_title(self.settings)
        rows = self.database.query_all("SELECT * FROM destinations WHERE kind = 'DICOM' AND enabled = 1")
        active = [row for row in rows if calling_ae and echo_verified(calling_ae, row)]
        seen: set[int] = set()
        for row in active:
            destination_id = int(row["id"])
            seen.add(destination_id)
            error = await self.connector_factory(destination_id).probe()
            self._update(destination_id, str(row["name"]), error)
        for destination_id in list(self.state):
            if destination_id not in seen:
                del self.state[destination_id]
        return self.state

    async def _ensure_vpn(self) -> None:
        if self.vpn is None:
            return
        try:
            started = await asyncio.to_thread(self.vpn.ensure_running)
        except Exception as exc:
            self._event("VPN", "ERROR", "VPN_START_FAILED", f"Túnel VOXEL VPN parado e não foi possível iniciá-lo: {exc}")
            return
        if started:
            self._event("VPN", "WARNING", "VPN_RESTARTED", "Túnel VOXEL VPN estava parado e foi iniciado de novo pelo Router")

    def _update(self, destination_id: int, name: str, error: str | None) -> None:
        now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        previous = self.state.get(destination_id)
        status = "UP" if error is None else "DOWN"
        if previous is None or previous["status"] != status:
            since = now
            if status == "DOWN":
                self._event("CLOUD", "WARNING", "LINK_DOWN", f"Sem resposta do destino {name} ({error})")
            elif previous is not None:
                released = self.queue.retry_waiting_now(destination_id)
                self._event("CLOUD", "INFO", "LINK_UP", f"Destino {name} respondeu de novo; {released} envio(s) liberado(s) para agora")
        else:
            since = previous["since"]
        self.state[destination_id] = {"destination_id": destination_id, "name": name, "status": status, "error": error, "since": since, "checked_at": now}

    def snapshot(self) -> list[dict[str, Any]]:
        return list(self.state.values())

    def _event(self, category: str, severity: str, code: str, message: str) -> None:
        if severity == "INFO":
            LOGGER.info("link_event", code=code)
        else:
            LOGGER.warning("link_event", code=code)
        try:
            with self.database.transaction() as connection:
                connection.execute(
                    "INSERT INTO system_events(category, severity, code, message) VALUES (?, ?, ?, ?)",
                    (category, severity, code, message[:500]),
                )
        except Exception:
            LOGGER.exception("link_event_record_failed")
