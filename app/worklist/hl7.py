"""Receptor HL7 v2 por MLLP: pedidos do HIS/RIS para a worklist local.

Mensagens tratadas:
- ORM^O01 e OMG^O19 (pedido) / OMI^O23 (pedido de imagem, com segmento IPC): ORC-1 NW/XO/RL criam ou
  atualizam; CA/OC/HD cancelam; DC/OD interrompem; SC com ORC-5 (CM/IP/CA) muda o status.
- ADT^A08/A31 corrigem dados do paciente; ADT^A40 unifica prontuários (MRG-1).
Toda mensagem recebe ACK (MSA AA/AE/AR). O conteúdo nunca vai para log: só tipo, ID de controle e resultado.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.core.logging import get_logger
from app.worklist.store import WorklistError, WorklistStore

LOGGER = get_logger(__name__)

START_BLOCK = b"\x0b"
END_BLOCK = b"\x1c\x0d"
IDLE_TIMEOUT_SECONDS = 120
# Campos configuráveis por integração: "SEG-campo" ou "SEG-campo.componente" (ex.: OBR-18, ZDS-1.1).
FIELD_PATH = re.compile(r"^([A-Z][A-Z0-9]{2})-(\d{1,3})(?:\.(\d{1,2}))?$")
DEFAULT_MAPPING = {
    "accession": "OBR-18",
    "modality": "OBR-24",
    "station_ae": "OBR-21",
    "scheduled": "OBR-36",
    "study_uid": "ZDS-1",
}
NEW_ORDER = {"NW", "XO", "RL", "SN", "XX"}
CANCEL = {"CA", "OC", "HD", "CR"}
DISCONTINUE = {"DC", "OD", "DR"}
ORDER_STATUS = {"CM": "COMPLETED", "IP": "IN_PROGRESS", "CA": "CANCELLED", "DC": "DISCONTINUED", "SC": "SCHEDULED"}


def valid_mapping(mapping: dict[str, Any]) -> dict[str, str]:
    result = dict(DEFAULT_MAPPING)
    for key, value in (mapping or {}).items():
        if key not in DEFAULT_MAPPING:
            raise ValueError(f"Campo HL7 desconhecido: {key}")
        text = str(value or "").strip().upper()
        if text and not FIELD_PATH.match(text):
            raise ValueError(f"{key}: use o formato SEG-n ou SEG-n.c (ex.: OBR-18)")
        result[key] = text
    return result


@dataclass
class Message:
    segments: list[list[str]]
    component: str = "^"
    repetition: str = "~"
    escape: str = "\\"
    subcomponent: str = "&"
    _index: dict[str, list[list[str]]] = field(default_factory=dict)

    @classmethod
    def parse(cls, text: str) -> Message:
        text = text.replace("\r\n", "\r").replace("\n", "\r").strip("\r\x0b\x1c ")
        if not text.startswith("MSH") or len(text) < 8:
            raise ValueError("Mensagem sem segmento MSH")
        separator = text[3]
        encoding = text[4:8]
        lines = [line for line in text.split("\r") if line.strip()]
        segments = []
        for line in lines:
            parts = line.split(separator)
            if parts[0] == "MSH":
                # MSH-1 é o próprio separador: alinha a numeração (MSH-2 = caracteres de codificação).
                parts = ["MSH", separator, *parts[1:]]
            segments.append(parts)
        message = cls(segments, component=encoding[0], repetition=encoding[1], escape=encoding[2], subcomponent=encoding[3] if len(encoding) > 3 else "&")
        for segment in segments:
            message._index.setdefault(segment[0], []).append(segment)
        return message

    def unescape(self, value: str) -> str:
        e = self.escape
        if e not in value:
            return value
        replacements = {"F": "|", "S": self.component, "T": self.subcomponent, "R": self.repetition, "E": e, ".br": " "}
        return re.sub(re.escape(e) + r"(\.br|[FSTRE])" + re.escape(e), lambda match: replacements[match.group(1)], value)

    def has(self, segment: str) -> bool:
        return segment in self._index

    def get(self, segment: str, field_number: int, component: int = 0, occurrence: int = 0) -> str:
        """Campo (primeira repetição); component 0 = campo inteiro (sem repetições), 1.. = componente."""
        rows = self._index.get(segment) or []
        if occurrence >= len(rows) or field_number >= len(rows[occurrence]):
            return ""
        value = rows[occurrence][field_number].split(self.repetition)[0] if segment != "MSH" or field_number != 2 else rows[occurrence][field_number]
        if component:
            parts = value.split(self.component)
            value = parts[component - 1] if component - 1 < len(parts) else ""
            value = value.split(self.subcomponent)[0]
        return self.unescape(value).strip()

    def path(self, spec: str) -> str:
        match = FIELD_PATH.match(spec or "")
        if not match:
            return ""
        segment, number, component = match.group(1), int(match.group(2)), int(match.group(3) or 0)
        value = self.get(segment, number, component)
        if not component:
            value = value.split(self.component)[0]
        return value

    def person_name(self, segment: str, field_number: int, offset: int = 0) -> str:
        """XPN/XCN → PN DICOM (Família^Nome^Meio^Prefixo^Sufixo). XCN tem o ID antes (offset 1)."""
        parts = [self.get(segment, field_number, offset + index) for index in (1, 2, 3, 5, 4)]
        return "^".join(parts).rstrip("^")

    @property
    def message_type(self) -> str:
        code, event = self.get("MSH", 9, 1), self.get("MSH", 9, 2)
        return f"{code}^{event}" if event else code

    @property
    def control_id(self) -> str:
        return self.get("MSH", 10)


def hl7_date(value: str) -> tuple[str | None, str | None]:
    digits = re.sub(r"[^0-9]", "", value or "")
    if len(digits) < 8:
        return None, None
    return digits[:8], (digits[8:14] or None)


def build_ack(message: Message | None, code: str, text: str, router_id: str) -> bytes:
    now = datetime.now().strftime("%Y%m%d%H%M%S")
    if message is not None:
        receiving_app, receiving_facility = message.get("MSH", 3), message.get("MSH", 4)
        event = message.get("MSH", 9, 2)
        control, version = message.control_id, message.get("MSH", 12) or "2.5"
    else:
        receiving_app = receiving_facility = event = control = ""
        version = "2.5"
    clean = re.sub(r"[|^~\\&\r\n]", " ", text)[:80]
    msh = f"MSH|^~\\&|VOXES_ROUTER|{router_id}|{receiving_app}|{receiving_facility}|{now}||ACK^{event}^ACK|ACK{now}{control[-6:]}|P|{version}"
    msa = f"MSA|{code}|{control}|{clean}"
    return START_BLOCK + f"{msh}\r{msa}\r".encode() + END_BLOCK


class Hl7Handler:
    """Aplica uma mensagem HL7 à worklist. Retorna (código ACK, texto)."""

    def __init__(self, store: WorklistStore, mapping: dict[str, Any] | None = None, default_station_ae: str = "") -> None:
        self.store = store
        self.mapping = valid_mapping(mapping or {})
        self.default_station_ae = default_station_ae

    def handle(self, message: Message) -> tuple[str, str]:
        kind = message.get("MSH", 9, 1)
        try:
            if kind in ("ORM", "OMG", "OMI"):
                return self._order(message)
            if kind == "ADT":
                return self._adt(message)
        except WorklistError as exc:
            return "AE", str(exc)
        return "AR", f"Tipo de mensagem não suportado: {message.message_type}"

    def _order(self, message: Message) -> tuple[str, str]:
        if not message.has("ORC"):
            return "AE", "Pedido sem segmento ORC"
        control = message.get("ORC", 1).upper() or "NW"
        placer = message.get("ORC", 2, 1) or message.get("OBR", 2, 1)
        filler = message.get("ORC", 3, 1) or message.get("OBR", 3, 1)
        accession = message.get("IPC", 1, 1) if message.has("IPC") else ""
        accession = accession or message.path(self.mapping["accession"]) or filler or placer
        key = filler or placer or accession
        if not key:
            return "AE", "Pedido sem número (ORC-2/ORC-3/OBR-18)"
        if control in CANCEL:
            changed = self.store.set_status_by_source("HL7", key, "CANCELLED")
            return "AA", "Pedido cancelado" if changed else "Pedido não encontrado ou já realizado"
        if control in DISCONTINUE:
            changed = self.store.set_status_by_source("HL7", key, "DISCONTINUED")
            return "AA", "Pedido interrompido" if changed else "Pedido não encontrado ou já realizado"
        if control == "SC":
            status = ORDER_STATUS.get(message.get("ORC", 5).upper())
            if status is None:
                return "AA", "Status sem efeito na worklist"
            if status == "SCHEDULED":
                control = "NW"
            else:
                self.store.set_status_by_source("HL7", key, status)
                return "AA", "Status atualizado"
        if control not in NEW_ORDER:
            return "AA", f"ORC-1 {control} sem efeito na worklist"
        date_value, time_value = hl7_date(
            message.path(self.mapping["scheduled"]) or message.get("TQ1", 7, 1) or message.get("ORC", 7, 4) or message.get("OBR", 7, 1)
        )
        ipc = message.has("IPC")
        fields = {
            "accession_number": accession,
            "patient_id": message.get("PID", 3, 1),
            "patient_name": message.person_name("PID", 5),
            "patient_birth_date": hl7_date(message.get("PID", 7, 1))[0],
            "patient_sex": message.get("PID", 8),
            "modality": (message.get("IPC", 5, 1) if ipc else "") or message.path(self.mapping["modality"]),
            "station_ae_title": (message.get("IPC", 9, 1) if ipc else "") or message.path(self.mapping["station_ae"]) or self.default_station_ae,
            "scheduled_date": date_value,
            "scheduled_time": time_value,
            "procedure_code": message.get("OBR", 4, 1),
            "procedure_description": message.get("OBR", 4, 2) or message.get("OBR", 4, 1),
            "requested_procedure_id": (message.get("IPC", 2, 1) if ipc else "") or message.get("OBR", 19, 1),
            "step_id": (message.get("IPC", 4, 1) if ipc else "") or message.get("OBR", 20, 1),
            "referring_physician": message.person_name("PV1", 8, offset=1) or message.person_name("ORC", 12, offset=1),
            "study_instance_uid": (message.get("IPC", 3, 1) if ipc else "") or message.path(self.mapping["study_uid"]),
        }
        item_id, created = self.store.upsert("HL7", key, fields)
        LOGGER.info("worklist_hl7_order", item_id=item_id, created=created, order_control=control)
        return "AA", "Pedido incluído" if created else "Pedido atualizado"

    def _adt(self, message: Message) -> tuple[str, str]:
        event = message.get("MSH", 9, 2)
        if event in ("A08", "A31", "A28"):
            changed = self.store.update_patient(
                message.get("PID", 3, 1),
                {"patient_name": message.person_name("PID", 5), "patient_birth_date": hl7_date(message.get("PID", 7, 1))[0], "patient_sex": message.get("PID", 8)},
            )
            return "AA", f"Paciente atualizado em {changed} pedido(s)"
        if event == "A40":
            changed = self.store.merge_patient(message.get("MRG", 1, 1), message.get("PID", 3, 1))
            return "AA", f"Prontuário unificado em {changed} pedido(s)"
        return "AA", f"ADT^{event} sem efeito na worklist"


def source_allowed(source_ip: str, allowed: list[str]) -> bool:
    try:
        address = ipaddress.ip_address(source_ip)
    except ValueError:
        return False
    for network in allowed or []:
        try:
            if address in ipaddress.ip_network(str(network).strip(), strict=False):
                return True
        except ValueError:
            continue
    return False


class MllpServer:
    """Servidor MLLP (TCP) em asyncio. Só aceita conexões dos IPs/CIDR liberados."""

    def __init__(self, handler: Hl7Handler, bind_host: str, port: int, allowed_sources: list[str], router_id: str, max_bytes: int = 512 * 1024) -> None:
        self.handler = handler
        self.bind_host = bind_host
        self.port = port
        self.allowed_sources = list(allowed_sources)
        self.router_id = router_id
        self.max_bytes = max_bytes
        self._server: asyncio.base_events.Server | None = None

    @property
    def running(self) -> bool:
        return self._server is not None

    async def start(self) -> None:
        if self._server is None:
            self._server = await asyncio.start_server(self._client, self.bind_host, self.port)
            LOGGER.info("hl7_mllp_started", bind_host=self.bind_host, port=self.port, allowed=len(self.allowed_sources))

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            LOGGER.info("hl7_mllp_stopped", port=self.port)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername") or ("?", 0)
        source_ip = str(peer[0])
        store = self.handler.store
        if not source_allowed(source_ip, self.allowed_sources):
            LOGGER.warning("hl7_source_rejected", source_ip=source_ip)
            store.record_hl7(source_ip, None, None, "AR", "Origem não liberada")
            writer.close()
            return
        buffer = b""
        try:
            while True:
                chunk = await asyncio.wait_for(reader.read(65536), timeout=IDLE_TIMEOUT_SECONDS)
                if not chunk:
                    break
                buffer += chunk
                if len(buffer) > self.max_bytes:
                    store.record_hl7(source_ip, None, None, "AR", "Mensagem acima do limite")
                    writer.write(build_ack(None, "AR", "Mensagem acima do limite", self.router_id))
                    await writer.drain()
                    break
                while END_BLOCK in buffer:
                    frame, buffer = buffer.split(END_BLOCK, 1)
                    start = frame.find(START_BLOCK)
                    payload = frame[start + 1:] if start >= 0 else frame
                    writer.write(await asyncio.to_thread(self.process, payload, source_ip))
                    await writer.drain()
        except (TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    def process(self, payload: bytes, source_ip: str) -> bytes:
        message = None
        try:
            try:
                text = payload.decode("utf-8")
            except UnicodeDecodeError:
                text = payload.decode("latin-1")
            message = Message.parse(text)
            code, detail = self.handler.handle(message)
        except ValueError as exc:
            code, detail = "AR", str(exc)
        except Exception:
            LOGGER.exception("hl7_processing_failed")
            code, detail = "AE", "Erro interno ao processar a mensagem"
        self.handler.store.record_hl7(source_ip, message.message_type if message else None, message.control_id if message else None, code, detail)
        LOGGER.info("hl7_message", source_ip=source_ip, message_type=message.message_type if message else None, ack=code)
        return build_ack(message, code, detail, self.router_id)
