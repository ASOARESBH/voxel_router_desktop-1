"""Storage Commitment Push Model (SCP): confirma à modalidade que os objetos estão gravados no Router.

Fluxo (DICOM PS3.4 Anexo J): a modalidade envia N-ACTION (Action Type 1) com a lista de SOP Instances;
o Router responde N-ACTION-RSP e, depois, devolve o resultado em N-EVENT-REPORT:
- tipo 1: todas as instâncias estão gravadas; tipo 2: há falhas (FailedSOPSequence).
Entrega do N-EVENT-REPORT (configuração `dicom.storage_commitment_reply`):
- "same": na mesma associação do N-ACTION;
- "new": em nova associação aberta pelo Router para IP de origem + porta cadastrada da modalidade
  (Router no papel SCP, negociado por role selection);
- "auto" (padrão): mesma associação se ainda aberta; senão (ou se falhar), nova associação.
Só confirma o que está no banco do Router com o arquivo presente: nada é confirmado "por padrão".
"""

from __future__ import annotations

import ipaddress
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydicom.dataset import Dataset
from pynetdicom import AE, build_role
from pynetdicom.sop_class import StorageCommitmentPushModel, StorageCommitmentPushModelInstance, Verification

from app.core.database import Database
from app.core.logging import get_logger

LOGGER = get_logger(__name__)

REPLY_MODES = ("auto", "same", "new")
EVENT_ALL_SUCCESS = 1
EVENT_FAILURES_EXIST = 2
# Status N-ACTION.
STATUS_SUCCESS = 0x0000
STATUS_PROCESSING_FAILURE = 0x0110
STATUS_NO_SUCH_ACTION_TYPE = 0x0123
STATUS_INVALID_ARGUMENT = 0x0115
# Failure Reason (0008,1197).
FAILURE_NO_SUCH_OBJECT = 0x0112
FAILURE_CLASS_INSTANCE_CONFLICT = 0x0119
# Espera antes de usar a mesma associação: a modalidade que fecha logo após o N-ACTION-RSP já terá pedido release.
SAME_ASSOCIATION_GRACE_SECONDS = 0.3
MAX_RECORDED_COMMITMENTS = 100


def build_event_information(database: Database, objects_path: Path, request: Dataset) -> tuple[int, Dataset, int, int]:
    """Monta o Event Information. Devolve (event_type, dataset, solicitadas, falhas)."""
    info = Dataset()
    info.TransactionUID = request.TransactionUID
    succeeded: list[Dataset] = []
    failed: list[Dataset] = []
    for item in request.ReferencedSOPSequence:
        class_uid = str(item.get("ReferencedSOPClassUID", ""))
        instance_uid = str(item.get("ReferencedSOPInstanceUID", ""))
        row = database.query_one("SELECT sop_class_uid, sha256 FROM instances WHERE sop_instance_uid = ?", (instance_uid,)) if instance_uid else None
        reference = Dataset()
        reference.ReferencedSOPClassUID = class_uid
        reference.ReferencedSOPInstanceUID = instance_uid
        if row is None or not (objects_path / str(row["sha256"])[:2] / f"{row['sha256']}.dcm").is_file():
            reference.FailureReason = FAILURE_NO_SUCH_OBJECT
            failed.append(reference)
        elif row["sop_class_uid"] and class_uid and str(row["sop_class_uid"]) != class_uid:
            reference.FailureReason = FAILURE_CLASS_INSTANCE_CONFLICT
            failed.append(reference)
        else:
            succeeded.append(reference)
    if succeeded:
        info.ReferencedSOPSequence = succeeded
    if failed:
        info.FailedSOPSequence = failed
    event_type = EVENT_FAILURES_EXIST if failed else EVENT_ALL_SUCCESS
    return event_type, info, len(succeeded) + len(failed), len(failed)


class StorageCommitmentService:
    def __init__(
        self,
        database: Database,
        objects_path: Path,
        router_ae_title: str,
        config: Callable[[], dict[str, Any]],
        is_allowed: Callable[[str, str], bool],
        timeout_seconds: int = 15,
    ) -> None:
        self.database = database
        self.objects_path = objects_path
        self.router_ae_title = router_ae_title
        self.config = config
        self.is_allowed = is_allowed
        self.timeout_seconds = timeout_seconds
        self._threads: list[threading.Thread] = []

    def enabled(self) -> bool:
        return bool(self.config().get("enabled", True))

    def reply_mode(self) -> str:
        mode = str(self.config().get("reply", "auto"))
        return mode if mode in REPLY_MODES else "auto"

    # --- N-ACTION -----------------------------------------------------------------------------
    def handle_action(self, event: Any) -> tuple[int, Dataset | None]:
        requestor = event.assoc.requestor
        calling_ae = str(requestor.ae_title).strip()
        source_ip = str(requestor.address)
        if not self.enabled():
            LOGGER.warning("dicom_commitment_disabled", calling_ae=calling_ae)
            return STATUS_PROCESSING_FAILURE, None
        if not self.is_allowed(calling_ae, source_ip):
            LOGGER.warning("dicom_commitment_not_authorized", calling_ae=calling_ae, source_ip=source_ip)
            return STATUS_PROCESSING_FAILURE, None
        if int(event.action_type) != 1:
            return STATUS_NO_SUCH_ACTION_TYPE, None
        try:
            request = event.action_information
            if not request.get("TransactionUID") or "ReferencedSOPSequence" not in request or not len(request.ReferencedSOPSequence):
                return STATUS_INVALID_ARGUMENT, None
            event_type, info, requested, failed = build_event_information(self.database, self.objects_path, request)
        except Exception:
            LOGGER.exception("dicom_commitment_parse_failed")
            return STATUS_PROCESSING_FAILURE, None
        commitment_id = self._record(str(request.TransactionUID), calling_ae, source_ip, requested, failed)
        LOGGER.info("dicom_commitment_requested", calling_ae=calling_ae, requested=requested, failed=failed)
        # O N-EVENT-REPORT só pode sair depois do N-ACTION-RSP: fora do handler, em outra thread.
        thread = threading.Thread(
            target=self._deliver,
            args=(commitment_id, event.assoc, calling_ae, source_ip, event_type, info),
            name="voxel-storage-commitment",
            daemon=True,
        )
        self._threads = [item for item in self._threads if item.is_alive()] + [thread]
        thread.start()
        return STATUS_SUCCESS, None

    def wait_idle(self, timeout: float = 10.0) -> None:
        """Para testes: aguarda as entregas em andamento."""
        deadline = time.monotonic() + timeout
        for thread in list(self._threads):
            thread.join(max(0.0, deadline - time.monotonic()))

    # --- N-EVENT-REPORT -----------------------------------------------------------------------
    def _deliver(self, commitment_id: int, assoc: Any, calling_ae: str, source_ip: str, event_type: int, info: Dataset) -> None:
        mode = self.reply_mode()
        errors: list[str] = []
        if mode in ("auto", "same"):
            time.sleep(SAME_ASSOCIATION_GRACE_SECONDS)
            if assoc.is_established:
                try:
                    self._send_report(assoc, event_type, info)
                    self._finish(commitment_id, "SENT", "SAME", None)
                    return
                except Exception as exc:
                    errors.append(f"mesma associação: {type(exc).__name__}: {exc}"[:200])
            else:
                errors.append("mesma associação já encerrada pela modalidade")
            if mode == "same":
                self._finish(commitment_id, "FAILED", "SAME", "; ".join(errors))
                return
        try:
            self.send_on_new_association(calling_ae, source_ip, event_type, info)
            self._finish(commitment_id, "SENT", "NEW", None)
        except Exception as exc:
            errors.append(f"nova associação: {exc}"[:200])
            self._finish(commitment_id, "FAILED", "NEW", "; ".join(errors))

    @staticmethod
    def _send_report(assoc: Any, event_type: int, info: Dataset) -> None:
        status, _ = assoc.send_n_event_report(info, event_type, StorageCommitmentPushModel, StorageCommitmentPushModelInstance)
        if not status or "Status" not in status:
            raise RuntimeError("sem resposta ao N-EVENT-REPORT")
        if int(status.Status) != 0x0000:
            raise RuntimeError(f"modalidade respondeu status 0x{int(status.Status):04X}")

    def node_port(self, calling_ae: str, source_ip: str) -> int:
        rows = self.database.query_all("SELECT host, port FROM dicom_nodes WHERE enabled = 1 AND TRIM(ae_title) = ?", (calling_ae,))
        address = ipaddress.ip_address(source_ip)
        for row in rows:
            try:
                if address in ipaddress.ip_network(str(row["host"]).strip(), strict=False):
                    return int(row["port"])
            except ValueError:
                continue
        raise RuntimeError("modalidade não cadastrada para devolver a confirmação")

    def new_ae(self) -> AE:
        ae = AE(ae_title=self.router_ae_title)
        ae.connection_timeout = self.timeout_seconds
        ae.acse_timeout = self.timeout_seconds
        ae.dimse_timeout = self.timeout_seconds
        ae.network_timeout = self.timeout_seconds
        ae.add_requested_context(StorageCommitmentPushModel)
        # Verification junto: sem ele, uma modalidade que não aceita o papel SCP aborta a associação inteira
        # e o diagnóstico não distingue "não escuta" de "não aceita a confirmação em nova associação".
        ae.add_requested_context(Verification)
        return ae

    def associate_as_commitment_scp(self, host: str, port: int, called_ae: str) -> Any:
        """Abre associação com a modalidade propondo Storage Commitment com o Router no papel SCP."""
        ae = self.new_ae()
        role = build_role(StorageCommitmentPushModel, scu_role=False, scp_role=True)
        return ae.associate(host, port, ae_title=called_ae, ext_neg=[role])

    def send_on_new_association(self, calling_ae: str, source_ip: str, event_type: int, info: Dataset) -> None:
        port = self.node_port(calling_ae, source_ip)
        assoc = self.associate_as_commitment_scp(source_ip, port, calling_ae)
        if not assoc.is_established:
            raise RuntimeError(f"{'associação recusada' if assoc.is_rejected else 'sem resposta'} em {source_ip}:{port} (AE {calling_ae})")
        try:
            self._send_report(assoc, event_type, info)
        finally:
            assoc.release()

    # --- Registro para diagnóstico ------------------------------------------------------------
    def _record(self, transaction_uid: str, calling_ae: str, source_ip: str, requested: int, failed: int) -> int:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO storage_commitments(transaction_uid, calling_ae, source_ip, requested_count, failed_count, status) VALUES (?, ?, ?, ?, ?, 'PENDING')",
                (transaction_uid[:64], calling_ae[:64], source_ip[:64], requested, failed),
            )
            connection.execute(
                "DELETE FROM storage_commitments WHERE id NOT IN (SELECT id FROM storage_commitments ORDER BY id DESC LIMIT ?)",
                (MAX_RECORDED_COMMITMENTS,),
            )
            return int(cursor.lastrowid)

    def _finish(self, commitment_id: int, status: str, delivery: str, error: str | None) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE storage_commitments SET status = ?, delivery = ?, error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (status, delivery, error, commitment_id),
            )
        if status == "SENT":
            LOGGER.info("dicom_commitment_reported", delivery=delivery)
        else:
            LOGGER.warning("dicom_commitment_report_failed", delivery=delivery, error=error)

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.database.query_all(
            "SELECT id, calling_ae, source_ip, requested_count, failed_count, status, delivery, error, created_at, updated_at FROM storage_commitments ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        return [dict(row) for row in rows]
