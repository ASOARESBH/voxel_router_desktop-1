"""Ícone do VOXEL Router na área de notificação do Windows (ao lado do relógio).

Processo da sessão do usuário (VOXELTray.exe), separado do serviço: consulta a API local
(/api/health, pública e só em loopback) e mostra o "V" verde com o Router ativo ou vermelho com ele
parado. Não lê nem grava dados de paciente e não precisa de login.
"""

from __future__ import annotations

import threading
import webbrowser
from pathlib import Path
from typing import Any

import httpx

from app.config.settings import Settings

TOOLTIP_TITLE = "VOXES PACS"
POLL_SECONDS = 20
# O Windows corta a dica da bandeja em 127 caracteres.
TOOLTIP_LIMIT = 127


def tray_state(health: dict[str, Any] | None) -> tuple[bool, str]:
    """(ativo, dica). Ativo = API respondendo, SCP DICOM escutando e Orthanc gravando.

    Mesma regra do favicon da aba do painel (frontend/static/js/router.js, trayState).
    """
    if not health:
        return False, f"{TOOLTIP_TITLE} — Router parado (serviço VOXEL Router sem resposta)"
    if (health.get("dicom") or {}).get("status") != "ONLINE":
        return False, f"{TOOLTIP_TITLE} — Router parado (recepção DICOM desligada)"
    if (health.get("orthanc") or {}).get("status") != "ONLINE":
        return False, f"{TOOLTIP_TITLE} — Router parado (Orthanc local indisponível)"
    notes = []
    if (health.get("router") or {}).get("status") != "ONLINE":
        notes.append("rotina reiniciando")
    if (health.get("cloud") or {}).get("status") != "ONLINE":
        notes.append("VOXEL PACS desconectado")
    text = f"{TOOLTIP_TITLE} — Router ativo"
    if notes:
        text += f" ({', '.join(notes)})"
    return True, text[:TOOLTIP_LIMIT]


def fetch_health(base_url: str, timeout: float = 8.0) -> dict[str, Any] | None:
    try:
        response = httpx.get(f"{base_url}/api/health", timeout=timeout)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def base_url(settings: Settings) -> str:
    port = int(settings.get("api", "port", default=8765))
    return f"http://127.0.0.1:{port}"


def image_dir() -> Path:
    # Mesmo layout de app/api/server.py (FRONTEND_ROOT): no executável, frontend fica em _internal.
    return Path(__file__).resolve().parents[1] / "frontend" / "static" / "img"


def run() -> None:
    import pystray  # dependência só do Windows (bandeja)
    from PIL import Image

    url = base_url(Settings())
    images = {True: Image.open(image_dir() / "tray-active.ico"), False: Image.open(image_dir() / "tray-inactive.ico")}
    stop = threading.Event()
    initial = tray_state(None)
    icon = pystray.Icon("VOXESRouter", images[False], initial[1])

    def open_panel(*_: Any) -> None:
        webbrowser.open(url)

    def quit_tray(item_icon: Any, *_: Any) -> None:
        stop.set()
        item_icon.stop()

    icon.menu = pystray.Menu(
        pystray.MenuItem("Abrir painel do Router", open_panel, default=True),
        pystray.MenuItem(lambda _: icon.title, None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Fechar ícone", quit_tray),
    )

    def poll(item_icon: Any) -> None:
        item_icon.visible = True
        while not stop.is_set():
            active, text = tray_state(fetch_health(url))
            item_icon.icon = images[active]
            item_icon.title = text
            stop.wait(POLL_SECONDS)

    icon.run(setup=poll)


if __name__ == "__main__":
    run()
