"""API local do VOXEL Router. Por padrão, deve ser publicada apenas em loopback."""

from __future__ import annotations

import asyncio
import ipaddress
import os
import platform
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path, PureWindowsPath
from typing import Any

from fastapi import Cookie, Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from app.auth.recovery import PasswordRecoveryService, RecoveryError, RecoveryUnavailableError, load_public_keys
from app.auth.service import AccountLockedError, AuthenticationError, AuthenticationService
from app.cloud.connectors import CloudConnectorError, echo_target, echo_verified, outbound_ae_title
from app.config.settings import APP_VERSION
from app.core.engine import RouterEngine
from app.core.logging import get_logger
from app.dicom.access import LEARNING_MAX_HOURS, normalize_ae_title, normalize_host_network
from app.dicom.commitment import REPLY_MODES
from app.dicom.diagnostics import c_echo, commitment_negotiation, single_host
from app.dicom.modalities import MODALITY_CODES, is_known_modality, normalize_modality
from app.monitoring.network import local_ipv4_addresses
from app.queue.manager import QueueStateError
from app.security.secrets import SecretStoreError, WindowsSecretStore
from app.vpn.wireguard import VpnError, VpnKit, allowed_ips, client_address, endpoint, wireguard_key
from app.worklist.hl7 import valid_mapping
from app.worklist.store import STATUSES as WORKLIST_STATUSES
from app.worklist.store import WorklistError

LOGGER = get_logger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_ROOT = PROJECT_ROOT / "frontend"


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=512)


class ProvisionRequest(BaseModel):
    username: str = Field(default="voxeladmin", min_length=3, max_length=64)
    password: str = Field(min_length=12, max_length=512)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=512)
    new_password: str = Field(min_length=12, max_length=512)


class RecoveryRequestPayload(BaseModel):
    username: str = Field(default="voxeladmin", min_length=3, max_length=64)


class RecoveryCompletePayload(BaseModel):
    response_code: str = Field(min_length=10, max_length=256)
    new_password: str = Field(min_length=12, max_length=512)


class UsernameChangeRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)


class NodePayload(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    description: str | None = Field(default=None, max_length=500)
    ae_title: str = Field(min_length=1, max_length=16)
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)
    modality: str | None = Field(default=None, max_length=16)
    manufacturer: str | None = Field(default=None, max_length=128)
    location: str | None = Field(default=None, max_length=128)
    enabled: bool = True
    # AE que a modalidade usa no C-FIND da worklist/MPPS, quando diferente do AE de envio.
    worklist_ae_title: str | None = Field(default=None, max_length=16)

    @field_validator("ae_title")
    @classmethod
    def validate_ae_title(cls, value: str) -> str:
        return normalize_ae_title(value)

    @field_validator("worklist_ae_title")
    @classmethod
    def validate_worklist_ae_title(cls, value: str | None) -> str | None:
        return normalize_ae_title(value) if value and value.strip() else None

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        # O SCP só conhece o IP de origem: o cadastro precisa ser IP ou faixa CIDR.
        return normalize_host_network(value)

    @field_validator("modality")
    @classmethod
    def validate_modality(cls, value: str | None) -> str | None:
        # Lista fechada é conferida no endpoint: registros antigos com texto livre continuam editáveis.
        return normalize_modality(value)


class WorklistItemPayload(BaseModel):
    accession_number: str = Field(min_length=1, max_length=16)
    patient_id: str = Field(min_length=1, max_length=64)
    patient_name: str = Field(min_length=1, max_length=64)
    patient_birth_date: str | None = Field(default=None, max_length=10)
    patient_sex: str | None = Field(default=None, max_length=1)
    modality: str = Field(min_length=1, max_length=16)
    station_ae_title: str | None = Field(default=None, max_length=16)
    station_name: str | None = Field(default=None, max_length=16)
    scheduled_date: str | None = Field(default=None, max_length=10)
    scheduled_time: str | None = Field(default=None, max_length=8)
    procedure_code: str | None = Field(default=None, max_length=16)
    procedure_description: str | None = Field(default=None, max_length=64)
    referring_physician: str | None = Field(default=None, max_length=64)


class WorklistStatusPayload(BaseModel):
    status: str = Field(pattern="^(SCHEDULED|IN_PROGRESS|COMPLETED|DISCONTINUED|CANCELLED)$")


class WorklistConfigPayload(BaseModel):
    enabled: bool | None = None
    mpps_enabled: bool | None = None
    retention_days: int | None = Field(default=None, ge=1, le=90)
    hl7_enabled: bool | None = None
    hl7_bind_host: str | None = Field(default=None, max_length=45)
    hl7_port: int | None = Field(default=None, ge=1, le=65535)
    hl7_allowed_sources: list[str] | None = Field(default=None, max_length=32)
    hl7_max_message_kb: int | None = Field(default=None, ge=16, le=4096)
    hl7_default_station_ae: str | None = Field(default=None, max_length=16)
    hl7_mapping: dict[str, str] | None = None
    upstream_enabled: bool | None = None
    upstream_ae_title: str | None = Field(default=None, max_length=16)
    upstream_host: str | None = Field(default=None, max_length=45)
    upstream_port: int | None = Field(default=None, ge=1, le=65535)
    upstream_modality: str | None = Field(default=None, max_length=16)
    upstream_station_ae: str | None = Field(default=None, max_length=16)
    upstream_days_ahead: int | None = Field(default=None, ge=0, le=7)
    upstream_sync_minutes: int | None = Field(default=None, ge=1, le=1440)


class LearningModePayload(BaseModel):
    hours: int = Field(ge=1, le=LEARNING_MAX_HOURS)


class RegisterAttemptPayload(BaseModel):
    # Com node_id, a tentativa corrige o AE de uma modalidade já cadastrada para o mesmo IP (name é ignorado).
    node_id: int | None = Field(default=None, ge=1)
    name: str | None = Field(default=None, min_length=2, max_length=128)
    modality: str | None = Field(default=None, max_length=16)
    location: str | None = Field(default=None, max_length=128)
    port: int = Field(default=104, ge=1, le=65535)

    @field_validator("modality")
    @classmethod
    def validate_modality(cls, value: str | None) -> str | None:
        return normalize_modality(value)


class DestinationPayload(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    # Só DICOM: não há envio DICOMweb/CLOUD implementado. Registros antigos desses tipos só são listados.
    kind: str = Field(default="DICOM", pattern="^DICOM$")
    ae_title: str = Field(min_length=1, max_length=16)
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)
    tls_enabled: bool = False
    priority: int = Field(default=3, ge=1, le=4)
    # Sem `enabled`: destino nasce PAUSED e só é habilitado por /enable após C-ECHO com sucesso.

    @field_validator("ae_title")
    @classmethod
    def validate_ae_title(cls, value: str) -> str:
        return normalize_ae_title(value)

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        text = value.strip()
        if not text or any(char.isspace() or char in "/@\\" for char in text):
            raise ValueError("Host inválido")
        return text


class VpnKeysPayload(BaseModel):
    rotate: bool = False


class VpnKitPayload(BaseModel):
    """Campos do kit VPN-only do VOXEL PACS. Não existe campo para chave privada."""

    address: str = Field(min_length=7, max_length=18)
    gateway_public_key: str = Field(min_length=44, max_length=44)
    endpoint: str = Field(min_length=3, max_length=260)
    allowed_ips: str = Field(default="10.200.10.1/32", min_length=9, max_length=200)
    keepalive: int = Field(default=25, ge=10, le=120)
    destination_host: str = Field(min_length=7, max_length=15)
    destination_port: int = Field(ge=1, le=65535)
    called_ae: str = Field(min_length=1, max_length=16)
    calling_ae: str = Field(min_length=1, max_length=16)

    @field_validator("address")
    @classmethod
    def validate_address(cls, value: str) -> str:
        return client_address(value)

    @field_validator("gateway_public_key")
    @classmethod
    def validate_gateway_key(cls, value: str) -> str:
        return wireguard_key(value, "Chave pública do concentrador")

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        return endpoint(value)

    @field_validator("allowed_ips")
    @classmethod
    def validate_allowed_ips(cls, value: str) -> str:
        return allowed_ips(value)

    @field_validator("called_ae", "calling_ae")
    @classmethod
    def validate_ae(cls, value: str) -> str:
        return normalize_ae_title(value)

    @field_validator("destination_host")
    @classmethod
    def validate_destination_host(cls, value: str) -> str:
        return str(ipaddress.IPv4Address(value.strip()))


class QueuePriorityPayload(BaseModel):
    priority: int = Field(ge=1, le=4)


class SettingsPatch(BaseModel):
    values: dict[str, Any]


class NonDicomConfigPayload(BaseModel):
    values: dict[str, Any]
    voxel_pacs_token: str | None = Field(default=None, min_length=1, max_length=4096)


def create_app(engine: RouterEngine | None = None, start_engine: bool = False) -> FastAPI:
    current_engine = engine or RouterEngine()
    database = current_engine.database
    settings = current_engine.settings
    auth = AuthenticationService(database, int(settings.get("api", "session_minutes", default=30)))
    recovery = PasswordRecoveryService(database, auth, str(settings.get("system", "router_id", default="")), load_public_keys())

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        database.initialize()
        if start_engine:
            current_engine.initialize()
            # Sem isso a API sobe, o SCP recebe, mas nada é reconciliado nem enviado.
            current_engine.start_background_tasks()
        yield
        if start_engine:
            await current_engine.stop()

    app = FastAPI(title="VOXEL Router Local API", version=APP_VERSION, docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.engine = current_engine
    app.state.database = database
    app.state.settings = settings
    app.state.auth = auth
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]", "testserver"])
    app.mount("/assets", StaticFiles(directory=FRONTEND_ROOT / "static"), name="assets")

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "127.0.0.1"

    def get_token(request: Request, session: str | None = Cookie(default=None, alias="voxel_session")) -> str | None:
        if session:
            return session
        authorization = request.headers.get("authorization", "")
        return authorization[7:] if authorization.lower().startswith("bearer ") else None

    def current_user(request: Request, token: str | None = Depends(get_token)) -> dict[str, Any]:
        if not token:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Não autenticado")
        user = auth.current_user(token)
        if user is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sessão expirada ou inválida")
        return user

    def configured_user(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        if user["must_change_password"]:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Altere a senha inicial antes de continuar")
        return user

    @app.get("/")
    @app.get("/dashboard", include_in_schema=False)
    @app.get("/admin", include_in_schema=False)
    async def frontend() -> FileResponse:
        """Entrega a SPA existente; o cliente consulta a sessão antes de exibir o Dashboard."""
        return FileResponse(FRONTEND_ROOT / "index.html")

    @app.get("/health")
    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return await current_engine.health.snapshot()

    @app.get("/health/orthanc")
    @app.get("/api/health/orthanc")
    async def health_orthanc() -> dict[str, Any]:
        result = await current_engine.orthanc.health()
        return {"status": result.status, "detail": result.detail}

    @app.get("/health/cloud")
    @app.get("/api/health/cloud")
    async def health_cloud() -> dict[str, Any]:
        return current_engine.health.cloud()

    @app.get("/health/dicom")
    @app.get("/api/health/dicom")
    async def health_dicom() -> dict[str, Any]:
        return {"status": "LISTENING" if current_engine.scp.running else "OFFLINE", "ae_title": current_engine.scp.ae_title, "port": current_engine.scp.port}

    @app.get("/health/storage")
    @app.get("/api/health/storage")
    async def health_storage() -> dict[str, Any]:
        return current_engine.health.storage()

    @app.get("/api/auth/bootstrap-status")
    async def bootstrap_status() -> dict[str, Any]:
        return {"provisioned": auth.has_administrator(), "version": APP_VERSION}

    @app.get("/api/auth/recovery")
    async def recovery_status() -> dict[str, Any]:
        return {"configured": recovery.configured}

    @app.post("/api/auth/recovery/request", status_code=status.HTTP_201_CREATED)
    async def recovery_request(payload: RecoveryRequestPayload, request: Request) -> dict[str, Any]:
        try:
            return recovery.create_request(payload.username, client_ip(request))
        except RecoveryUnavailableError as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        except RecoveryError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    @app.post("/api/auth/recovery/complete")
    async def recovery_complete(payload: RecoveryCompletePayload, request: Request) -> dict[str, str]:
        try:
            username = recovery.complete(payload.response_code, payload.new_password, client_ip(request))
        except RecoveryUnavailableError as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        except (RecoveryError, ValueError) as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        return {"username": username, "message": "Senha redefinida. Entre com a nova senha; a troca será exigida no primeiro acesso."}

    @app.post("/api/auth/provision", status_code=status.HTTP_201_CREATED)
    async def provision(payload: ProvisionRequest, request: Request) -> dict[str, str]:
        try:
            user_id = auth.provision_administrator(payload.username, payload.password)
            auth.audit(user_id, "PROVISION_ADMIN", "USER", str(user_id), client_ip(request), "SUCCESS")
            return {"message": "Administrador provisionado. Altere a senha no primeiro login."}
        except ValueError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

    @app.post("/api/auth/login")
    async def login(payload: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        try:
            result = auth.login(payload.username, payload.password, client_ip(request))
        except (AuthenticationError, AccountLockedError):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Usuário ou senha inválidos.") from None
        response.set_cookie("voxel_session", result.pop("token"), httponly=True, secure=False, samesite="strict", max_age=int(settings.get("api", "session_minutes", default=30)) * 60, path="/")
        return result

    @app.post("/api/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
    async def logout(request: Request, response: Response, token: str | None = Depends(get_token)) -> None:
        if token:
            auth.logout(token, client_ip(request))
        response.delete_cookie("voxel_session", path="/")

    @app.get("/api/auth/me")
    async def me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        return {"id": user["id"], "username": user["username"], "must_change_password": bool(user["must_change_password"])}

    @app.post("/api/auth/change-password", status_code=status.HTTP_204_NO_CONTENT)
    async def change_password(payload: PasswordChangeRequest, request: Request, response: Response, user: dict[str, Any] = Depends(current_user)) -> None:
        try:
            auth.change_password(int(user["id"]), payload.current_password, payload.new_password, client_ip(request))
        except (AuthenticationError, ValueError) as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        response.delete_cookie("voxel_session", path="/")

    @app.put("/api/auth/username", status_code=status.HTTP_204_NO_CONTENT)
    async def change_username(payload: UsernameChangeRequest, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        try:
            auth.update_username(int(user["id"]), payload.username, client_ip(request))
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    @app.get("/api/system")
    async def system(_: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        health_data = await current_engine.health.snapshot()
        return {"version": APP_VERSION, "router_id": settings.get("system", "router_id"), "queue": current_engine.queue.stats(), "health": health_data}

    @app.get("/api/settings/{section}")
    async def get_settings(section: str, _: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        try:
            return settings.section(section)
        except KeyError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Seção não encontrada") from exc

    @app.patch("/api/settings/{section}")
    async def patch_settings(section: str, payload: SettingsPatch, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        allowed = {
            "system": {"equipment_name", "timezone", "language"},
            "dicom": {"ae_title", "outbound_ae_title", "port", "association_timeout_seconds", "network_timeout_seconds", "max_associations", "study_quiet_window_seconds", "tls_enabled", "storage_commitment_enabled", "storage_commitment_reply"},
            "queue": {"max_concurrent_transfers", "retry_delays_seconds", "pending_alert_minutes"},
            "storage": {"retention_hours", "auto_delete", "warning_percent", "critical_percent", "emergency_percent"},
        }
        if section not in allowed or not set(payload.values).issubset(allowed[section]):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Alteração de configuração não permitida")
        values = dict(payload.values)
        details = None
        if section == "dicom":
            for key in ("ae_title", "outbound_ae_title"):
                if key in values:
                    try:
                        values[key] = normalize_ae_title(values[key])
                    except ValueError as exc:
                        raise HTTPException(422, f"{key}: {exc}") from exc
            if "storage_commitment_enabled" in values and not isinstance(values["storage_commitment_enabled"], bool):
                raise HTTPException(422, "storage_commitment_enabled: use true ou false")
            if "storage_commitment_reply" in values and values["storage_commitment_reply"] not in REPLY_MODES:
                raise HTTPException(422, f"storage_commitment_reply: use {', '.join(REPLY_MODES)}")
            previous = outbound_ae_title(settings)
            if "outbound_ae_title" in values and values["outbound_ae_title"] != previous:
                # Novo Calling AE: o VOXEL precisa conhecê-lo. Pausa os destinos DICOM até novo C-ECHO.
                with database.transaction() as connection:
                    paused = connection.execute("UPDATE destinations SET enabled = 0, updated_at = CURRENT_TIMESTAMP WHERE kind = 'DICOM' AND enabled = 1").rowcount
                details = f"outbound_ae:{previous or '-'}->{values['outbound_ae_title']};destinos_pausados={paused}"
        try:
            result = settings.update(section, values)
            scp = current_engine.scp
            if section == "dicom" and "storage_commitment_enabled" in values and scp.running and scp.commitment_active != bool(values["storage_commitment_enabled"]):
                # Ligar/desligar muda os contextos negociados: reinicia o SCP (associações em curso terminam).
                scp.stop()
                scp.start()
            auth.audit(int(user["id"]), "UPDATE_SETTINGS", "SETTINGS", section, client_ip(request), "SUCCESS", details)
            return result
        except (KeyError, ValueError) as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Configuração inválida") from exc

    @app.get("/api/non-dicom/status")
    async def non_dicom_status(_: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        return current_engine.non_dicom.status()

    @app.get("/api/non-dicom/queue")
    async def non_dicom_queue(_: dict[str, Any] = Depends(configured_user)) -> list[dict[str, Any]]:
        return current_engine.non_dicom.manager.list()

    @app.get("/api/non-dicom/history")
    async def non_dicom_history(_: dict[str, Any] = Depends(configured_user)) -> list[dict[str, Any]]:
        return current_engine.non_dicom.manager.list(history=True)

    @app.get("/api/non-dicom/config")
    async def non_dicom_config(_: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        return current_engine.non_dicom.configured

    @app.post("/api/non-dicom/config")
    async def update_non_dicom_config(payload: NonDicomConfigPayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        allowed = {"enabled", "root_path", "input_mode", "allowed_local_roots", "polling_interval_seconds", "max_attempts", "retry_delays_seconds", "delete_file_after_success", "max_file_size_mb", "max_xml_size_kb", "allowed_mime_types", "voxel_pacs_url", "status_path", "pending_path", "document_path", "metadata_path", "upload_path", "acknowledge_path", "status_update_path", "site_id", "router_id", "timeout_seconds", "tls_enabled", "philips_pull_enabled", "philips_input_path", "philips_completed_path", "philips_failed_path"}
        if not set(payload.values).issubset(allowed):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Alteração de configuração Non-DICOM não permitida")
        root = payload.values.get("root_path")
        if root and not (Path(str(root)).is_absolute() or PureWindowsPath(str(root)).is_absolute()):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Diretório raiz deve ser absoluto")
        for key in ("philips_input_path", "philips_completed_path", "philips_failed_path"):
            value = payload.values.get(key)
            if value and not (Path(str(value)).is_absolute() or PureWindowsPath(str(value)).is_absolute()):
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Diretório Philips deve ser absoluto")
        if payload.values.get("input_mode") and payload.values["input_mode"] not in {"LOCAL_PATH", "VOXEL_MANAGED_FILE"}:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Modo de arquivo Non-DICOM inválido")
        try:
            if payload.voxel_pacs_token:
                WindowsSecretStore(settings.paths).put("non_dicom.voxel_pacs_token", payload.voxel_pacs_token)
            result = settings.update("non_dicom", payload.values)
            current_engine.non_dicom.reconfigure()
            auth.audit(int(user["id"]), "UPDATE_NON_DICOM_SETTINGS", "NON_DICOM", "config", client_ip(request), "SUCCESS")
            return result
        except (KeyError, ValueError, SecretStoreError) as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Configuração Non-DICOM inválida") from exc

    @app.post("/api/non-dicom/test")
    async def test_non_dicom(request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        worker = current_engine.non_dicom
        directory_ok = all(path.is_dir() for path in (worker.paths.input, worker.paths.processing, worker.paths.completed, worker.paths.failed, worker.paths.retry, worker.paths.files))
        connection = await worker.test_connection()
        auth.audit(int(user["id"]), "TEST_NON_DICOM", "NON_DICOM", "config", client_ip(request), "SUCCESS" if directory_ok else "FAILURE")
        return {"directory": "OK" if directory_ok else "ERROR", "connection": connection, "root_path": str(worker.paths.root)}

    @app.post("/api/non-dicom/manual-test")
    async def run_non_dicom_manual_test(payload: dict[str, str], request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, str]:
        if payload.get("confirmation") != "single-manual-test":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Confirmação do teste manual é obrigatória")
        try:
            result = await current_engine.non_dicom.run_manual_test_once()
            auth.audit(int(user["id"]), "RUN_NON_DICOM_MANUAL_TEST", "NON_DICOM", "manual-test", client_ip(request), "SUCCESS")
            return result
        except RuntimeError as exc:
            auth.audit(int(user["id"]), "RUN_NON_DICOM_MANUAL_TEST", "NON_DICOM", "manual-test", client_ip(request), "FAILURE")
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

    def get_non_dicom_submission(submission_id: str) -> dict[str, Any]:
        row = database.query_one("SELECT * FROM non_dicom_submissions WHERE id = ?", (submission_id,))
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Tarefa Non-DICOM não encontrada")
        return dict(row)

    @app.get("/api/non-dicom/{submission_id}/xml", response_class=PlainTextResponse)
    async def non_dicom_xml(submission_id: str, _: dict[str, Any] = Depends(configured_user)) -> str:
        item = get_non_dicom_submission(submission_id)
        path = Path(str(item["source_xml_path"]))
        if not path.is_file():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "XML local não encontrado")
        return path.read_text(encoding="utf-8", errors="replace")

    @app.post("/api/non-dicom/{submission_id}/open-folder", status_code=status.HTTP_204_NO_CONTENT)
    async def open_non_dicom_folder(submission_id: str, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        item = get_non_dicom_submission(submission_id)
        directory = Path(str(item["file_path"])).parent
        if not directory.is_dir():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Pasta local não encontrada")
        if platform.system() != "Windows":
            raise HTTPException(status.HTTP_501_NOT_IMPLEMENTED, "Abrir pasta requer a instalação Windows")
        os.startfile(directory)  # type: ignore[attr-defined]  # noqa: S606
        auth.audit(int(user["id"]), "OPEN_NON_DICOM_FOLDER", "NON_DICOM", submission_id, client_ip(request), "SUCCESS")

    @app.post("/api/non-dicom/retry/{submission_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def retry_non_dicom(submission_id: str, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        try:
            current_engine.non_dicom.manager.retry_now(submission_id)
        except KeyError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        auth.audit(int(user["id"]), "RETRY_NON_DICOM", "NON_DICOM", submission_id, client_ip(request), "SUCCESS")

    @app.post("/api/non-dicom/retry-all")
    async def retry_all_non_dicom(request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, int]:
        count = current_engine.non_dicom.manager.retry_all_failed()
        auth.audit(int(user["id"]), "RETRY_ALL_NON_DICOM", "NON_DICOM", None, client_ip(request), "SUCCESS")
        return {"requeued": count}

    @app.post("/api/non-dicom/process")
    async def process_non_dicom(request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        worker = current_engine.non_dicom
        discovered = worker.scan_input()
        processed = await worker.process_once()
        auth.audit(int(user["id"]), "PROCESS_NON_DICOM", "NON_DICOM", None, client_ip(request), "SUCCESS")
        return {"discovered": discovered, "processed": processed}

    @app.get("/api/dicom")
    async def dicom_status(_: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        # IPs da LAN só para usuário autenticado: é o que o operador informa à modalidade.
        return {**await health_dicom(), "bind_host": current_engine.scp.bind_host, "local_ipv4": local_ipv4_addresses()}

    @app.post("/api/dicom/start")
    async def dicom_start(request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, str]:
        current_engine.scp.start()
        auth.audit(int(user["id"]), "START_DICOM_SCP", "DICOM", None, client_ip(request), "SUCCESS")
        return {"status": "LISTENING"}

    @app.post("/api/dicom/stop")
    async def dicom_stop(request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, str]:
        current_engine.scp.stop()
        auth.audit(int(user["id"]), "STOP_DICOM_SCP", "DICOM", None, client_ip(request), "SUCCESS")
        return {"status": "OFFLINE"}

    @app.get("/api/modalities")
    async def list_modalities(_: dict[str, Any] = Depends(configured_user)) -> list[dict[str, Any]]:
        return [dict(row) for row in database.query_all("SELECT * FROM dicom_nodes ORDER BY name")]

    def node_audit(row: Any) -> str:
        """Resumo do que controla o acesso (AE, IP/CIDR, habilitada) para a trilha de auditoria."""
        return f"ae={row['ae_title']};host={row['host']};enabled={int(bool(row['enabled']))}"

    def insert_node(fields: dict[str, Any]) -> int:
        try:
            with database.transaction() as connection:
                cursor = connection.execute(
                    "INSERT INTO dicom_nodes(name, description, ae_title, host, port, modality, manufacturer, location, enabled, worklist_ae_title) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (fields["name"], fields.get("description"), fields["ae_title"], fields["host"], fields["port"], fields.get("modality"), fields.get("manufacturer"), fields.get("location"), int(bool(fields.get("enabled", True))), fields.get("worklist_ae_title")),
                )
                return int(cursor.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, "Já existe uma modalidade com esse nome") from exc

    def require_known_modality(value: str | None, current: str | None = None) -> None:
        if not is_known_modality(value) and value != normalize_modality(current):
            raise HTTPException(422, "Modalidade inválida: escolha um código DICOM da lista")

    @app.get("/api/dicom/modality-codes")
    async def modality_codes(_: dict[str, Any] = Depends(configured_user)) -> list[dict[str, str]]:
        return [{"code": code, "label": label} for code, label in MODALITY_CODES.items()]

    @app.post("/api/modalities", status_code=status.HTTP_201_CREATED)
    async def create_modality(payload: NodePayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, int]:
        fields = payload.model_dump()
        require_known_modality(fields["modality"])
        node_id = insert_node(fields)
        auth.audit(int(user["id"]), "CREATE_MODALITY", "DICOM_NODE", str(node_id), client_ip(request), "SUCCESS", node_audit(fields))
        return {"id": node_id}

    @app.put("/api/modalities/{node_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def update_modality(node_id: int, payload: NodePayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        fields = payload.model_dump()
        try:
            with database.transaction() as connection:
                before = connection.execute("SELECT ae_title, host, enabled, modality FROM dicom_nodes WHERE id = ?", (node_id,)).fetchone()
                if before is None:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "Modalidade não encontrada")
                require_known_modality(fields["modality"], before["modality"])
                connection.execute(
                    "UPDATE dicom_nodes SET name=?, description=?, ae_title=?, host=?, port=?, modality=?, manufacturer=?, location=?, enabled=?, worklist_ae_title=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (*(fields[name] for name in ("name", "description", "ae_title", "host", "port", "modality", "manufacturer", "location", "enabled", "worklist_ae_title")), node_id),
                )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, "Já existe uma modalidade com esse nome") from exc
        auth.audit(int(user["id"]), "UPDATE_MODALITY", "DICOM_NODE", str(node_id), client_ip(request), "SUCCESS", f"antes:{node_audit(before)} depois:{node_audit(fields)}")

    @app.delete("/api/modalities/{node_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_modality(node_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        with database.transaction() as connection:
            before = connection.execute("SELECT ae_title, host, enabled FROM dicom_nodes WHERE id = ?", (node_id,)).fetchone()
            if before is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Modalidade não encontrada")
            connection.execute("DELETE FROM dicom_nodes WHERE id = ?", (node_id,))
        auth.audit(int(user["id"]), "DELETE_MODALITY", "DICOM_NODE", str(node_id), client_ip(request), "SUCCESS", node_audit(before))

    # --- Worklist (MWL) -------------------------------------------------------------------
    def worklist_service() -> Any:
        return current_engine.worklist

    def worklist_call(function: Any, *args: Any) -> Any:
        try:
            return function(*args)
        except WorklistError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/worklist")
    async def worklist_list(
        date_from: str | None = None,
        date_to: str | None = None,
        modality: str | None = None,
        status_filter: str | None = None,
        q: str | None = None,
        limit: int = 200,
        _: dict[str, Any] = Depends(configured_user),
    ) -> list[dict[str, Any]]:
        if status_filter and status_filter not in WORKLIST_STATUSES:
            raise HTTPException(422, "Status inválido")
        if q and len(q) > 64:
            raise HTTPException(422, "Busca muito longa")
        return worklist_call(worklist_service().store.list, date_from, date_to, modality, status_filter, q, limit)

    @app.get("/api/worklist/status")
    async def worklist_status(_: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        scp = current_engine.scp
        return {**worklist_service().status(), "router_ae_title": scp.ae_title, "port": scp.port, "scp_worklist": scp.worklist_active, "scp_mpps": scp.mpps_active}

    @app.post("/api/worklist/items", status_code=status.HTTP_201_CREATED)
    async def worklist_create(payload: WorklistItemPayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, int]:
        fields = payload.model_dump()
        require_known_modality(normalize_modality(fields["modality"]))
        item_id, created = worklist_call(worklist_service().store.upsert, "MANUAL", fields["accession_number"], fields)
        if not created:
            raise HTTPException(status.HTTP_409_CONFLICT, "Já existe pedido manual com esse accession number")
        auth.audit(int(user["id"]), "CREATE_WORKLIST_ITEM", "WORKLIST", str(item_id), client_ip(request), "SUCCESS", f"modalidade={fields['modality']}")
        return {"id": item_id}

    @app.put("/api/worklist/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def worklist_update(item_id: int, payload: WorklistItemPayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        current = worklist_service().store.get(item_id)
        if current is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Pedido não encontrado")
        if current["source"] != "MANUAL":
            # Pedido do HIS/RIS seria sobrescrito na próxima mensagem: a correção deve ser feita na origem.
            raise HTTPException(status.HTTP_409_CONFLICT, "Pedido do HIS/RIS: corrija na origem (aqui só muda o status)")
        fields = payload.model_dump()
        if fields["accession_number"] != current["accession_number"]:
            raise HTTPException(422, "O accession number não pode mudar")
        require_known_modality(normalize_modality(fields["modality"]), current["modality"])
        worklist_call(worklist_service().store.update_item, item_id, fields)
        auth.audit(int(user["id"]), "UPDATE_WORKLIST_ITEM", "WORKLIST", str(item_id), client_ip(request), "SUCCESS")

    @app.post("/api/worklist/items/{item_id}/status", status_code=status.HTTP_204_NO_CONTENT)
    async def worklist_set_status(item_id: int, payload: WorklistStatusPayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        if not worklist_call(worklist_service().store.set_status, item_id, payload.status):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Pedido não encontrado")
        auth.audit(int(user["id"]), "UPDATE_WORKLIST_STATUS", "WORKLIST", str(item_id), client_ip(request), "SUCCESS", payload.status)

    @app.get("/api/worklist/config")
    async def worklist_config(_: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        return worklist_service().config()

    @app.put("/api/worklist/config")
    async def worklist_save_config(payload: WorklistConfigPayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        values = {key: value for key, value in payload.model_dump().items() if value is not None}
        try:
            for key in ("hl7_default_station_ae", "upstream_ae_title", "upstream_station_ae"):
                if key in values:
                    values[key] = normalize_ae_title(values[key]) if values[key].strip() else ""
            for key in ("hl7_bind_host", "upstream_host"):
                if key in values and values[key].strip():
                    values[key] = str(ipaddress.IPv4Address(values[key].strip()))
            if "hl7_allowed_sources" in values:
                values["hl7_allowed_sources"] = [normalize_host_network(item) for item in values["hl7_allowed_sources"] if str(item).strip()]
            if "hl7_mapping" in values:
                values["hl7_mapping"] = valid_mapping(values["hl7_mapping"])
            if "upstream_modality" in values and values["upstream_modality"].strip():
                require_known_modality(normalize_modality(values["upstream_modality"]))
                values["upstream_modality"] = normalize_modality(values["upstream_modality"])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        merged = {**worklist_service().config(), **values}
        if merged["hl7_enabled"] and not merged["hl7_allowed_sources"]:
            raise HTTPException(422, "Para ligar o HL7, libere ao menos um IP/faixa do HIS/RIS")
        if merged["hl7_enabled"] and int(merged["hl7_port"]) in (int(current_engine.scp.port), int(settings.get("api", "port", default=8765)), 8042):
            raise HTTPException(422, "Porta HL7 em uso pelo Router ou pelo Orthanc")
        if merged["upstream_enabled"] and not (merged["upstream_ae_title"] and merged["upstream_host"] and merged["upstream_port"]):
            raise HTTPException(422, "Para sincronizar, informe AE, IP e porta da worklist de origem")
        before = worklist_service().config()
        # A seção "worklist" entra no router.json existente ao carregar (seções novas do padrão).
        result = settings.update("worklist", values)
        scp = current_engine.scp
        if scp.running and (bool(merged["enabled"]) != scp.worklist_active or bool(merged["enabled"] and merged["mpps_enabled"]) != scp.mpps_active):
            # Ligar/desligar worklist ou MPPS muda os contextos negociados: reinicia o SCP.
            scp.stop()
            scp.start()
        hl7_keys = ("enabled", "hl7_enabled", "hl7_bind_host", "hl7_port", "hl7_allowed_sources", "hl7_max_message_kb", "hl7_default_station_ae", "hl7_mapping")
        if any(before.get(key) != merged.get(key) for key in hl7_keys):
            await worklist_service().apply_hl7_config()
        changed = ",".join(sorted(key for key in values if before.get(key) != values[key]))
        auth.audit(int(user["id"]), "UPDATE_WORKLIST_SETTINGS", "SETTINGS", "worklist", client_ip(request), "SUCCESS", changed[:300] or None)
        return result

    @app.post("/api/worklist/sync")
    async def worklist_sync(request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        result = await asyncio.to_thread(worklist_service().sync_now)
        return audited_test(user, request, "SYNC_WORKLIST", None, {"elapsed_ms": 0, **result})

    @app.post("/api/worklist/upstream/echo")
    async def worklist_upstream_echo(request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        config = worklist_service().config()
        if not (config["upstream_ae_title"] and config["upstream_host"] and config["upstream_port"]):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Informe AE, IP e porta da worklist de origem")
        calling = outbound_ae_title(settings) or current_engine.scp.ae_title
        result = await asyncio.to_thread(c_echo, calling, config["upstream_host"], int(config["upstream_port"]), config["upstream_ae_title"], diagnostic_timeout())
        return audited_test(user, request, "TEST_WORKLIST_UPSTREAM_ECHO", None, result)

    @app.get("/api/worklist/hl7")
    async def worklist_hl7(_: dict[str, Any] = Depends(configured_user)) -> list[dict[str, Any]]:
        return worklist_service().store.hl7_history()

    @app.get("/api/dicom/access")
    async def dicom_access(_: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        access = current_engine.scp.access
        return {"nodes": access.node_counts(), "learning_mode_until": access.learning_until(), "learning_max_hours": LEARNING_MAX_HOURS, "router_ae_title": current_engine.scp.ae_title, "attempts": access.list_attempts()}

    @app.post("/api/dicom/learning")
    async def enable_learning(payload: LearningModePayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, str]:
        until = current_engine.scp.access.enable_learning(payload.hours)
        auth.audit(int(user["id"]), "ENABLE_DICOM_LEARNING", "DICOM", None, client_ip(request), "SUCCESS", f"hours={payload.hours};until={until}")
        return {"learning_mode_until": until}

    @app.delete("/api/dicom/learning", status_code=status.HTTP_204_NO_CONTENT)
    async def disable_learning(request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        current_engine.scp.access.disable_learning()
        auth.audit(int(user["id"]), "DISABLE_DICOM_LEARNING", "DICOM", None, client_ip(request), "SUCCESS")

    @app.post("/api/dicom/attempts/{attempt_id}/register", status_code=status.HTTP_201_CREATED)
    async def register_attempt(attempt_id: int, payload: RegisterAttemptPayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, int]:
        """Cadastro com um clique a partir de uma tentativa registrada; é sempre ação explícita do operador."""
        attempt = database.query_one("SELECT calling_ae, called_ae, source_ip, reason FROM dicom_access_attempts WHERE id = ?", (attempt_id,))
        if attempt is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Tentativa não encontrada")
        if attempt["reason"] == "CALLED_AE":
            # Cadastrar a origem não resolve: o equipamento chamou outro AE (ex.: WORKLIST), não o do Router.
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"O equipamento chamou o AE '{attempt['called_ae']}'. Configure no equipamento o AE de destino do Router ({current_engine.scp.ae_title}); cadastrar a origem não resolve.")
        try:
            ae_title = normalize_ae_title(attempt["calling_ae"])
            host = normalize_host_network(attempt["source_ip"])
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        if payload.node_id is not None:
            node_id = payload.node_id
            with database.transaction() as connection:
                before = connection.execute("SELECT ae_title, host, enabled FROM dicom_nodes WHERE id = ?", (node_id,)).fetchone()
                if before is None:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "Modalidade não encontrada")
                if node_id not in {node["id"] for node in current_engine.scp.access.nodes_for_ip(attempt["source_ip"])}:
                    raise HTTPException(status.HTTP_400_BAD_REQUEST, "O IP da tentativa não pertence ao IP/CIDR dessa modalidade")
                connection.execute("UPDATE dicom_nodes SET ae_title = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (ae_title, node_id))
                connection.execute("DELETE FROM dicom_access_attempts WHERE calling_ae = ? AND source_ip = ?", (attempt["calling_ae"], attempt["source_ip"]))
            after = {"ae_title": ae_title, "host": before["host"], "enabled": before["enabled"]}
            auth.audit(int(user["id"]), "UPDATE_MODALITY", "DICOM_NODE", str(node_id), client_ip(request), "SUCCESS", f"origem=aprendizado;antes:{node_audit(before)} depois:{node_audit(after)}")
            return {"id": node_id}
        if payload.name is None:
            raise HTTPException(422, "Informe o nome da modalidade")
        require_known_modality(payload.modality)
        fields = {**payload.model_dump(exclude={"node_id"}), "ae_title": ae_title, "host": host, "enabled": True}
        node_id = insert_node(fields)
        with database.transaction() as connection:
            connection.execute("DELETE FROM dicom_access_attempts WHERE calling_ae = ? AND source_ip = ?", (attempt["calling_ae"], attempt["source_ip"]))
        auth.audit(int(user["id"]), "CREATE_MODALITY", "DICOM_NODE", str(node_id), client_ip(request), "SUCCESS", f"origem=aprendizado;{node_audit(fields)}")
        return {"id": node_id}

    @app.delete("/api/dicom/attempts/{attempt_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def discard_attempt(attempt_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        with database.transaction() as connection:
            if connection.execute("DELETE FROM dicom_access_attempts WHERE id = ?", (attempt_id,)).rowcount != 1:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Tentativa não encontrada")
        auth.audit(int(user["id"]), "DISCARD_DICOM_ATTEMPT", "DICOM", str(attempt_id), client_ip(request), "SUCCESS")

    # --- Diagnóstico (Configurações → Testes) ---------------------------------------------------
    def diagnostic_timeout() -> int:
        return int(settings.get("dicom", "association_timeout_seconds", default=15))

    def get_node(node_id: int) -> Any:
        row = database.query_one("SELECT * FROM dicom_nodes WHERE id = ?", (node_id,))
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Modalidade não encontrada")
        return row

    def audited_test(user: dict[str, Any], request: Request, action: str, entity_id: str | None, result: dict[str, Any]) -> dict[str, Any]:
        auth.audit(int(user["id"]), action, "DIAGNOSTIC", entity_id, client_ip(request), "SUCCESS" if result["ok"] else "FAILURE", result["code"])
        return result

    @app.get("/api/diagnostics")
    async def diagnostics_overview(_: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        scp = current_engine.scp
        return {
            "router_ae_title": scp.ae_title,
            "port": scp.port,
            "scp_running": scp.running,
            "storage_commitment": {**current_engine.storage_commitment_config(), "active": scp.commitment_active},
            "reply_modes": list(REPLY_MODES),
            "commitments": scp.commitment.recent() if scp.commitment else [],
        }

    @app.post("/api/diagnostics/local-echo")
    async def diagnostic_local_echo(request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        scp = current_engine.scp
        if not scp.running:
            return audited_test(user, request, "TEST_LOCAL_ECHO", None, {"ok": False, "code": "SCP_STOPPED", "message": "O SCP do Router está parado (DICOM local → INICIAR)", "elapsed_ms": 0})
        host = "127.0.0.1" if scp.bind_host == "0.0.0.0" else scp.bind_host
        result = await asyncio.to_thread(c_echo, scp.ae_title, host, scp.port, scp.ae_title, diagnostic_timeout())
        return audited_test(user, request, "TEST_LOCAL_ECHO", None, result)

    @app.post("/api/diagnostics/modalities/{node_id}/echo")
    async def diagnostic_modality_echo(node_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        node = get_node(node_id)
        try:
            host = single_host(node["host"])
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        result = await asyncio.to_thread(c_echo, current_engine.scp.ae_title, host, int(node["port"]), str(node["ae_title"]).strip(), diagnostic_timeout())
        return audited_test(user, request, "TEST_MODALITY_ECHO", str(node_id), result)

    @app.post("/api/diagnostics/modalities/{node_id}/commitment")
    async def diagnostic_modality_commitment(node_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        node = get_node(node_id)
        service = current_engine.scp.commitment
        if service is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Confirmação de armazenamento indisponível")
        try:
            host = single_host(node["host"])
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        result = await asyncio.to_thread(commitment_negotiation, service, host, int(node["port"]), str(node["ae_title"]).strip())
        return audited_test(user, request, "TEST_MODALITY_COMMITMENT", str(node_id), result)

    destination_identity = ("kind", "ae_title", "host", "port", "tls_enabled")

    def destination_audit(row: Any) -> str:
        return f"ae={row['ae_title']};host={row['host']};port={row['port']};tls={int(bool(row['tls_enabled']))};enabled={int(bool(row['enabled']))}"

    def destination_view(row: Any) -> dict[str, Any]:
        calling_ae = outbound_ae_title(settings)
        return {**dict(row), "outbound_ae_title": calling_ae, "echo_valid": row["kind"] == "DICOM" and bool(calling_ae) and echo_verified(calling_ae, row)}

    def get_destination(destination_id: int) -> Any:
        row = database.query_one("SELECT * FROM destinations WHERE id = ?", (destination_id,))
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Destino não encontrado")
        return row

    @app.get("/api/destinations")
    async def list_destinations(_: dict[str, Any] = Depends(configured_user)) -> list[dict[str, Any]]:
        return [destination_view(row) for row in database.query_all("SELECT * FROM destinations ORDER BY priority, name")]

    @app.post("/api/destinations", status_code=status.HTTP_201_CREATED)
    async def create_destination(payload: DestinationPayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, int]:
        values = payload.model_dump()
        try:
            with database.transaction() as connection:
                # Todo destino novo nasce PAUSED (enabled = 0).
                cursor = connection.execute(
                    "INSERT INTO destinations(name, kind, ae_title, host, port, tls_enabled, priority, enabled) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                    (values["name"], values["kind"], values["ae_title"], values["host"], values["port"], int(values["tls_enabled"]), values["priority"]),
                )
                destination_id = int(cursor.lastrowid)
                row = connection.execute("SELECT * FROM destinations WHERE id = ?", (destination_id,)).fetchone()
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, "Já existe um destino com esse nome") from exc
        auth.audit(int(user["id"]), "CREATE_DESTINATION", "DESTINATION", str(destination_id), client_ip(request), "SUCCESS", destination_audit(row))
        return {"id": destination_id}

    @app.put("/api/destinations/{destination_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def update_destination(destination_id: int, payload: DestinationPayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        values = payload.model_dump()
        try:
            with database.transaction() as connection:
                before = connection.execute("SELECT * FROM destinations WHERE id = ?", (destination_id,)).fetchone()
                if before is None:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "Destino não encontrado")
                connection.execute(
                    "UPDATE destinations SET name=?, kind=?, ae_title=?, host=?, port=?, endpoint=NULL, tls_enabled=?, priority=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (values["name"], values["kind"], values["ae_title"], values["host"], values["port"], int(values["tls_enabled"]), values["priority"], destination_id),
                )
                if any(before[key] != (int(values[key]) if key == "tls_enabled" else values[key]) for key in destination_identity):
                    # Mudou para onde/como enviar: pausa e exige novo C-ECHO antes de habilitar.
                    connection.execute("UPDATE destinations SET enabled = 0, echo_status = NULL, echo_at = NULL, echo_error = NULL, echo_target = NULL WHERE id = ?", (destination_id,))
                after = connection.execute("SELECT * FROM destinations WHERE id = ?", (destination_id,)).fetchone()
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, "Já existe um destino com esse nome") from exc
        auth.audit(int(user["id"]), "UPDATE_DESTINATION", "DESTINATION", str(destination_id), client_ip(request), "SUCCESS", f"antes:{destination_audit(before)} depois:{destination_audit(after)}")

    @app.post("/api/destinations/{destination_id}/echo")
    async def echo_destination(destination_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        row = get_destination(destination_id)
        if row["kind"] != "DICOM":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "C-ECHO só se aplica a destinos DICOM")
        calling_ae = outbound_ae_title(settings)
        connector = current_engine.transfer.dicom_connector(destination_id)
        error: str | None = None
        try:
            await connector.test_echo()
        except CloudConnectorError as exc:
            error = str(exc)
        except Exception:
            LOGGER.exception("destination_echo_unexpected", destination_id=destination_id)
            error = "ECHO_UNEXPECTED"
        finally:
            await connector.disconnect()
        result = "SUCCESS" if error is None else "FAILURE"
        with database.transaction() as connection:
            connection.execute(
                "UPDATE destinations SET echo_status = ?, echo_at = CURRENT_TIMESTAMP, echo_error = ?, echo_target = ? WHERE id = ?",
                ("SUCCESS" if error is None else "FAILED", error, echo_target(calling_ae, row) if error is None else None, destination_id),
            )
        auth.audit(int(user["id"]), "TEST_DESTINATION_ECHO", "DESTINATION", str(destination_id), client_ip(request), result, f"calling={calling_ae};{destination_audit(row)}" + (f";erro={error}" if error else ""))
        return destination_view(get_destination(destination_id))

    @app.post("/api/destinations/{destination_id}/enable")
    async def enable_destination(destination_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        with database.transaction() as connection:
            row = connection.execute("SELECT * FROM destinations WHERE id = ?", (destination_id,)).fetchone()
            if row is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Destino não encontrado")
            allowed = destination_view(row)["echo_valid"]
            if allowed:
                connection.execute("UPDATE destinations SET enabled = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (destination_id,))
        if not allowed:
            auth.audit(int(user["id"]), "ENABLE_DESTINATION", "DESTINATION", str(destination_id), client_ip(request), "DENIED", "sem C-ECHO válido para a configuração atual")
            raise HTTPException(status.HTTP_409_CONFLICT, "Execute Testar C-ECHO com sucesso antes de habilitar este destino")
        auth.audit(int(user["id"]), "ENABLE_DESTINATION", "DESTINATION", str(destination_id), client_ip(request), "SUCCESS", destination_audit(row))
        # Estudos que aguardavam destino entram na fila sem esperar o próximo ciclo.
        current_engine.queue.enqueue_ready_studies()
        return destination_view(get_destination(destination_id))

    @app.post("/api/destinations/{destination_id}/pause")
    async def pause_destination(destination_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        with database.transaction() as connection:
            if connection.execute("UPDATE destinations SET enabled = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (destination_id,)).rowcount != 1:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Destino não encontrado")
        auth.audit(int(user["id"]), "PAUSE_DESTINATION", "DESTINATION", str(destination_id), client_ip(request), "SUCCESS")
        return destination_view(get_destination(destination_id))

    @app.delete("/api/destinations/{destination_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_destination(destination_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        with database.transaction() as connection:
            before = connection.execute("SELECT * FROM destinations WHERE id = ?", (destination_id,)).fetchone()
            if before is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Destino não encontrado")
            connection.execute("DELETE FROM destinations WHERE id = ?", (destination_id,))
        auth.audit(int(user["id"]), "DELETE_DESTINATION", "DESTINATION", str(destination_id), client_ip(request), "SUCCESS", destination_audit(before))

    # ---------- VOXEL VPN (WireGuard) ----------
    VPN_DESTINATION_NAME = "VOXEL PACS (VPN)"

    def vpn_call(action: str, operation: Any, request: Request, user: dict[str, Any], details: str | None = None) -> Any:
        try:
            result = operation()
        except (VpnError, SecretStoreError) as exc:
            auth.audit(int(user["id"]), action, "VPN", "VOXELVPN", client_ip(request), "FAILURE", str(exc))
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        auth.audit(int(user["id"]), action, "VPN", "VOXELVPN", client_ip(request), "SUCCESS", details)
        return result

    @app.get("/api/vpn")
    async def vpn_status(_: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        return current_engine.vpn.status()

    @app.post("/api/vpn/keys")
    async def vpn_keys(payload: VpnKeysPayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        public = vpn_call("GENERATE_VPN_KEYS", lambda: current_engine.vpn.generate_keys(rotate=payload.rotate), request, user, f"rotate={int(payload.rotate)}")
        return {"public_key": public}

    @app.post("/api/vpn/kit")
    async def vpn_kit(payload: VpnKitPayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        """Aplica o kit: túnel protegido + destino DICOM VOXEL criado/atualizado sempre PAUSADO."""
        values = payload.model_dump()
        routes = [ipaddress.IPv4Network(part.strip()) for part in values["allowed_ips"].split(",")]
        if not any(ipaddress.IPv4Address(values["destination_host"]) in route for route in routes):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "O host DICOM do VOXEL precisa estar dentro do AllowedIPs do túnel")
        kit = VpnKit(**values)
        vpn_call("APPLY_VPN_KIT", lambda: current_engine.vpn.apply_kit(kit), request, user, f"endpoint={kit.endpoint};address={kit.address};destino={kit.destination_host}:{kit.destination_port};called={kit.called_ae};calling={kit.calling_ae}")
        # O Calling AE cadastrado na célula vira o AE de saída desta instalação.
        settings.update("dicom", {"outbound_ae_title": kit.calling_ae})
        with database.transaction() as connection:
            row = connection.execute("SELECT id FROM destinations WHERE name = ?", (VPN_DESTINATION_NAME,)).fetchone()
            if row is None:
                cursor = connection.execute(
                    "INSERT INTO destinations(name, kind, ae_title, host, port, tls_enabled, priority, enabled) VALUES (?, 'DICOM', ?, ?, ?, 0, 1, 0)",
                    (VPN_DESTINATION_NAME, kit.called_ae, kit.destination_host, kit.destination_port),
                )
                destination_id = int(cursor.lastrowid)
            else:
                destination_id = int(row["id"])
                # Kit novo = destino pausado e C-ECHO obrigatório de novo, mesmo que os valores não mudem.
                connection.execute(
                    """UPDATE destinations SET kind='DICOM', ae_title=?, host=?, port=?, endpoint=NULL, tls_enabled=0, enabled=0,
                       echo_status=NULL, echo_at=NULL, echo_error=NULL, echo_target=NULL, updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (kit.called_ae, kit.destination_host, kit.destination_port, destination_id),
                )
            after = connection.execute("SELECT * FROM destinations WHERE id = ?", (destination_id,)).fetchone()
        auth.audit(int(user["id"]), "UPDATE_DESTINATION", "DESTINATION", str(destination_id), client_ip(request), "SUCCESS", f"origem=kit_vpn;{destination_audit(after)}")
        return {"vpn": current_engine.vpn.status(), "destination": destination_view(after)}

    @app.delete("/api/vpn/tunnel", status_code=status.HTTP_204_NO_CONTENT)
    async def vpn_remove(request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        vpn_call("REMOVE_VPN_TUNNEL", current_engine.vpn.remove_tunnel, request, user)
        with database.transaction() as connection:
            connection.execute("UPDATE destinations SET enabled = 0, updated_at = CURRENT_TIMESTAMP WHERE name = ?", (VPN_DESTINATION_NAME,))

    @app.get("/api/studies")
    async def list_studies(limit: int = 200, _: dict[str, Any] = Depends(configured_user)) -> list[dict[str, Any]]:
        rows = database.query_all("SELECT * FROM studies ORDER BY received_at DESC LIMIT ?", (min(max(limit, 1), 1000),))
        return [dict(row) for row in rows]

    @app.get("/api/studies/{study_id}")
    async def study_detail(study_id: int, _: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        study = database.query_one("SELECT * FROM studies WHERE id = ?", (study_id,))
        if study is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Estudo não encontrado")
        timelines = database.query_all("SELECT 'TRANSFER' AS kind, started_at AS occurred_at, status, remote_reference FROM transfers WHERE queue_id IN (SELECT id FROM queue WHERE study_id = ?) UNION ALL SELECT 'QUEUE' AS kind, created_at, status, NULL FROM queue WHERE study_id = ? ORDER BY occurred_at", (study_id, study_id))
        return {"study": dict(study), "series": [dict(row) for row in database.query_all("SELECT * FROM series WHERE study_id = ?", (study_id,))], "timeline": [dict(row) for row in timelines]}

    @app.get("/api/queue")
    async def list_queue(_: dict[str, Any] = Depends(configured_user)) -> list[dict[str, Any]]:
        return current_engine.queue.list_items()

    queue_statuses = {"QUEUED", "SENDING", "SENT", "RETRY", "PAUSED", "CANCELLED", "ERROR"}
    verify_statuses = {"CONFIRMED", "PARTIAL", "NOT_FOUND", "UNSUPPORTED", "ERROR", "PENDING"}

    @app.get("/api/queue/search")
    async def search_queue(status_filter: str | None = None, q: str | None = None, verify: str | None = None, limit: int = 200, _: dict[str, Any] = Depends(configured_user)) -> list[dict[str, Any]]:
        """Pesquisa de envios (status, texto e conferência no destino) para investigar o que não chegou."""
        if status_filter and status_filter not in queue_statuses:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Status inválido")
        if verify and verify not in verify_statuses:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Conferência inválida")
        text = (q or "").strip()[:64] or None
        return current_engine.queue.search(status_filter or None, text, verify or None, limit)

    @app.get("/api/queue/{queue_id}/history")
    async def queue_history(queue_id: int, _: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        try:
            return current_engine.queue.history(queue_id)
        except KeyError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Item de fila não encontrado") from exc

    @app.post("/api/queue/{queue_id}/verify")
    async def queue_verify(queue_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> dict[str, Any]:
        """Consulta o destino (C-FIND) para saber se o estudo enviado está lá."""
        row = database.query_one("SELECT q.id, q.study_id, q.destination_id, d.kind FROM queue q JOIN destinations d ON d.id = q.destination_id WHERE q.id = ?", (queue_id,))
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Item de fila não encontrado")
        if row["kind"] != "DICOM":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Conferência disponível só para destinos DICOM")
        connector = current_engine.transfer.dicom_connector(int(row["destination_id"]))
        try:
            await connector.connect()
            verify_status, detail = await asyncio.to_thread(connector.verify_study, int(row["study_id"]))
        except CloudConnectorError as exc:
            verify_status, detail = "ERROR", f"Destino indisponível para consulta ({exc})"
        finally:
            await connector.disconnect()
        current_engine.queue.set_verification(queue_id, verify_status, detail)
        auth.audit(int(user["id"]), "VERIFY_QUEUE", "QUEUE", str(queue_id), client_ip(request), "SUCCESS" if verify_status == "CONFIRMED" else "FAILURE", verify_status)
        return {"verify_status": verify_status, "verify_detail": detail}

    def queue_transition(queue_id: int, action: str, transition: Any, request: Request, user: dict[str, Any]) -> None:
        try:
            transition(queue_id)
        except KeyError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Item de fila não encontrado") from exc
        except QueueStateError as exc:
            auth.audit(int(user["id"]), action, "QUEUE", str(queue_id), client_ip(request), "DENIED", str(exc))
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        auth.audit(int(user["id"]), action, "QUEUE", str(queue_id), client_ip(request), "SUCCESS")

    @app.post("/api/queue/{queue_id}/pause", status_code=status.HTTP_204_NO_CONTENT)
    async def queue_pause(queue_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        queue_transition(queue_id, "PAUSE_QUEUE", current_engine.queue.pause, request, user)

    @app.post("/api/queue/{queue_id}/resume", status_code=status.HTTP_204_NO_CONTENT)
    async def queue_resume(queue_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        queue_transition(queue_id, "RESUME_QUEUE", current_engine.queue.resume, request, user)

    @app.post("/api/queue/{queue_id}/retry", status_code=status.HTTP_204_NO_CONTENT)
    async def queue_retry(queue_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        current_engine.queue.retry_now(queue_id)
        auth.audit(int(user["id"]), "RETRY_QUEUE", "QUEUE", str(queue_id), client_ip(request), "SUCCESS")

    @app.post("/api/queue/{queue_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
    async def queue_cancel(queue_id: int, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        current_engine.queue.cancel(queue_id)
        auth.audit(int(user["id"]), "CANCEL_QUEUE", "QUEUE", str(queue_id), client_ip(request), "SUCCESS")

    @app.patch("/api/queue/{queue_id}/priority", status_code=status.HTTP_204_NO_CONTENT)
    async def queue_priority(queue_id: int, payload: QueuePriorityPayload, request: Request, user: dict[str, Any] = Depends(configured_user)) -> None:
        current_engine.queue.set_priority(queue_id, payload.priority)
        auth.audit(int(user["id"]), "UPDATE_QUEUE_PRIORITY", "QUEUE", str(queue_id), client_ip(request), "SUCCESS")

    @app.get("/api/logs")
    async def logs(limit: int = 200, _: dict[str, Any] = Depends(configured_user)) -> list[dict[str, Any]]:
        return [dict(row) for row in database.query_all("SELECT category, severity, code, message, created_at FROM system_events ORDER BY id DESC LIMIT ?", (min(max(limit, 1), 1000),))]

    @app.get("/api/audit")
    async def audit(limit: int = 200, _: dict[str, Any] = Depends(configured_user)) -> list[dict[str, Any]]:
        return [dict(row) for row in database.query_all("SELECT action, entity_type, entity_id, source_ip, result, created_at FROM audit_logs ORDER BY id DESC LIMIT ?", (min(max(limit, 1), 1000),))]

    return app
