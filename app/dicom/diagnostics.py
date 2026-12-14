"""Testes de diagnóstico DICOM disparados em Configurações (nunca enviam dado de paciente)."""

from __future__ import annotations

import ipaddress
import time
from typing import Any

from pynetdicom import AE
from pynetdicom.sop_class import StorageCommitmentPushModel, Verification

from app.dicom.commitment import StorageCommitmentService


def single_host(host: str) -> str:
    """O teste precisa de um IP: cadastro em faixa CIDR com mais de um endereço não serve."""
    network = ipaddress.ip_network(str(host).strip(), strict=False)
    if network.num_addresses != 1:
        raise ValueError("A modalidade está cadastrada com uma faixa CIDR; o teste precisa de um IP único")
    return str(network.network_address)


def _result(ok: bool, code: str, message: str, started: float, **extra: Any) -> dict[str, Any]:
    return {"ok": ok, "code": code, "message": message, "elapsed_ms": int((time.monotonic() - started) * 1000), **extra}


def c_echo(calling_ae: str, host: str, port: int, called_ae: str, timeout: int) -> dict[str, Any]:
    started = time.monotonic()
    ae = AE(ae_title=calling_ae)
    ae.connection_timeout = ae.acse_timeout = ae.dimse_timeout = ae.network_timeout = timeout
    ae.add_requested_context(Verification)
    assoc = ae.associate(host, int(port), ae_title=called_ae)
    if not assoc.is_established:
        if assoc.is_rejected:
            return _result(False, "REJECTED", f"Associação recusada por {called_ae} em {host}:{port} (confira o AE Title)", started)
        return _result(False, "UNAVAILABLE", f"Sem resposta em {host}:{port} (rede, porta ou firewall)", started)
    try:
        status = assoc.send_c_echo()
    finally:
        assoc.release()
    if status and "Status" in status and int(status.Status) == 0x0000:
        return _result(True, "SUCCESS", f"C-ECHO respondido por {called_ae} em {host}:{port}", started)
    return _result(False, "ECHO_FAILED", "A associação foi aceita, mas o C-ECHO não teve sucesso", started)


def commitment_negotiation(service: StorageCommitmentService, host: str, port: int, called_ae: str) -> dict[str, Any]:
    """Verifica se a modalidade aceita receber a confirmação de armazenamento em nova associação.

    Só negocia (A-ASSOCIATE com role selection) e libera: nenhum N-EVENT-REPORT é enviado.
    """
    started = time.monotonic()
    assoc = service.associate_as_commitment_scp(host, int(port), called_ae)
    if not assoc.is_established:
        if assoc.is_rejected:
            return _result(False, "REJECTED", f"{called_ae} em {host}:{port} recusou a associação (confira AE e porta)", started)
        return _result(False, "UNAVAILABLE", f"Sem resposta em {host}:{port}: a modalidade não escuta nessa porta", started)
    try:
        contexts = [context for context in assoc.accepted_contexts if context.abstract_syntax == StorageCommitmentPushModel]
        accepted = bool(contexts) and bool(contexts[0].as_scp)
    finally:
        assoc.release()
    if accepted:
        return _result(True, "SUCCESS", "A modalidade aceita receber a confirmação de armazenamento em nova associação", started)
    return _result(False, "CONTEXT_REJECTED", "A modalidade respondeu, mas não aceita a confirmação em nova associação: use o modo 'mesma associação'", started)
