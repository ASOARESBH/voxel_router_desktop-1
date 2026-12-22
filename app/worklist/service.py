"""Orquestra a worklist: atende C-FIND MWL e MPPS no SCP, recebe HL7 e sincroniza a worklist de origem."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import Any

from pydicom.dataset import Dataset

from app.cloud.connectors import outbound_ae_title
from app.core.database import Database
from app.core.logging import get_logger
from app.worklist import mwl
from app.worklist.hl7 import Hl7Handler, MllpServer
from app.worklist.store import WorklistStore
from app.worklist.upstream import sync

LOGGER = get_logger(__name__)

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "mpps_enabled": True,
    "retention_days": 7,
    "hl7_enabled": False,
    "hl7_bind_host": "0.0.0.0",
    "hl7_port": 2575,
    "hl7_allowed_sources": [],
    "hl7_max_message_kb": 512,
    "hl7_default_station_ae": "",
    "hl7_mapping": {},
    "upstream_enabled": False,
    "upstream_ae_title": "",
    "upstream_host": "",
    "upstream_port": 104,
    "upstream_modality": "",
    "upstream_station_ae": "",
    "upstream_days_ahead": 1,
    "upstream_sync_minutes": 5,
}


class WorklistService:
    def __init__(self, settings: Any, database: Database, is_allowed: Callable[[str, str], bool]) -> None:
        self.settings = settings
        self.store = WorklistStore(database)
        self.is_allowed = is_allowed
        self.hl7: MllpServer | None = None
        self.hl7_error: str | None = None
        self.last_sync: dict[str, Any] | None = None

    def config(self) -> dict[str, Any]:
        section = self.settings.get("worklist", default={}) or {}
        return {**DEFAULTS, **section}

    def enabled(self) -> bool:
        return bool(self.config()["enabled"])

    def mpps_enabled(self) -> bool:
        config = self.config()
        return bool(config["enabled"] and config["mpps_enabled"])

    # --- DICOM (chamado pelas threads do SCP) ----------------------------------------------
    def handle_find(self, event: Any) -> Iterator[tuple[int, Dataset | None]]:
        requestor = event.assoc.requestor
        calling_ae, source_ip = str(requestor.ae_title).strip(), str(requestor.address)
        if not self.is_allowed(calling_ae, source_ip):
            LOGGER.warning("worklist_find_not_authorized", calling_ae=calling_ae, source_ip=source_ip)
            yield mwl.STATUS_NOT_AUTHORIZED, None
            return
        try:
            identifier = event.identifier
            rows = self.store.find_scheduled(mwl.query_filters(identifier))
        except Exception:
            LOGGER.exception("worklist_find_failed")
            yield mwl.STATUS_UNABLE_TO_PROCESS, None
            return
        LOGGER.info("worklist_find", calling_ae=calling_ae, results=len(rows))
        for row in rows:
            if event.is_cancelled:
                yield 0xFE00, None
                return
            yield mwl.STATUS_PENDING, mwl.response(row, identifier)
        yield mwl.STATUS_SUCCESS, None

    def handle_mpps_create(self, event: Any) -> tuple[int, Dataset | None]:
        return self._mpps(event, event.request.AffectedSOPInstanceUID, event.attribute_list)

    def handle_mpps_set(self, event: Any) -> tuple[int, Dataset | None]:
        return self._mpps(event, event.request.RequestedSOPInstanceUID, event.modification_list)

    def _mpps(self, event: Any, instance_uid: Any, dataset: Dataset | None) -> tuple[int, Dataset | None]:
        requestor = event.assoc.requestor
        calling_ae, source_ip = str(requestor.ae_title).strip(), str(requestor.address)
        if not self.is_allowed(calling_ae, source_ip):
            LOGGER.warning("worklist_mpps_not_authorized", calling_ae=calling_ae, source_ip=source_ip)
            return mwl.STATUS_NOT_AUTHORIZED, None
        try:
            status, accession, step_id, study_uid = mwl.mpps_references(dataset)
            changed = self.store.apply_mpps(status, str(instance_uid or ""), accession, step_id, study_uid) if status else 0
        except Exception:
            LOGGER.exception("worklist_mpps_failed")
            return mwl.STATUS_PROCESSING_FAILURE, None
        LOGGER.info("worklist_mpps", calling_ae=calling_ae, status=status or "-", matched=changed)
        return mwl.STATUS_SUCCESS, dataset if dataset is not None else Dataset()

    # --- HL7 e sincronização (loop do engine) ----------------------------------------------
    async def apply_hl7_config(self) -> None:
        """(Re)inicia o receptor HL7 conforme a configuração atual."""
        if self.hl7 is not None:
            await self.hl7.stop()
            self.hl7 = None
        config = self.config()
        self.hl7_error = None
        if not (config["enabled"] and config["hl7_enabled"]):
            return
        if not config["hl7_allowed_sources"]:
            self.hl7_error = "Nenhuma origem HL7 liberada"
            return
        handler = Hl7Handler(self.store, config["hl7_mapping"], str(config["hl7_default_station_ae"] or ""))
        server = MllpServer(
            handler,
            str(config["hl7_bind_host"]),
            int(config["hl7_port"]),
            list(config["hl7_allowed_sources"]),
            str(self.settings.get("system", "router_id", default="")),
            int(config["hl7_max_message_kb"]) * 1024,
        )
        try:
            await server.start()
            self.hl7 = server
        except OSError as exc:
            self.hl7_error = f"Porta {config['hl7_port']} indisponível ({exc.strerror or type(exc).__name__})"
            LOGGER.warning("hl7_mllp_start_failed", port=config["hl7_port"])

    def sync_now(self) -> dict[str, Any]:
        calling = outbound_ae_title(self.settings) or str(self.settings.get("dicom", "ae_title", default="VOXEL_ROUTER"))
        self.last_sync = sync(self.store, self.config(), calling)
        return self.last_sync

    async def run(self) -> None:
        """Rotina supervisionada: HL7, sincronização da origem e limpeza diária."""
        await self.apply_hl7_config()
        last_purge = 0.0
        last_sync = 0.0
        loop = asyncio.get_running_loop()
        try:
            while True:
                config = self.config()
                now = loop.time()
                if config["enabled"] and config["upstream_enabled"] and now - last_sync >= max(1, int(config["upstream_sync_minutes"])) * 60:
                    last_sync = now
                    await asyncio.to_thread(self.sync_now)
                if now - last_purge >= 3600:
                    last_purge = now
                    removed = await asyncio.to_thread(self.store.purge, int(config["retention_days"]))
                    if removed:
                        LOGGER.info("worklist_purged", removed=removed)
                await asyncio.sleep(15)
        finally:
            if self.hl7 is not None:
                await self.hl7.stop()
                self.hl7 = None

    def status(self) -> dict[str, Any]:
        config = self.config()
        return {
            "enabled": bool(config["enabled"]),
            "mpps_enabled": bool(config["mpps_enabled"]),
            "hl7": {"enabled": bool(config["hl7_enabled"]), "running": self.hl7 is not None and self.hl7.running, "port": int(config["hl7_port"]), "error": self.hl7_error},
            "upstream": {"enabled": bool(config["upstream_enabled"]), "last_sync": self.last_sync},
            "counts": self.store.counts(),
        }
