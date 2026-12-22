"""Ícone da bandeja: verde com o Router ativo, vermelho parado, dica "VOXES PACS"."""

from pathlib import Path

import httpx

from app import tray

ROOT = Path(__file__).resolve().parents[1]


def health(**overrides):
    data = {
        "router": {"status": "ONLINE"},
        "orthanc": {"status": "ONLINE"},
        "dicom": {"status": "ONLINE"},
        "cloud": {"status": "ONLINE"},
    }
    data.update(overrides)
    return data


def test_active_when_api_scp_and_orthanc_are_up():
    assert tray.tray_state(health()) == (True, "VOXES PACS — Router ativo")


def test_inactive_when_service_does_not_answer():
    active, text = tray.tray_state(None)
    assert active is False
    assert text.startswith("VOXES PACS — Router parado")


def test_inactive_when_scp_or_orthanc_down():
    assert tray.tray_state(health(dicom={"status": "OFFLINE"}))[0] is False
    assert tray.tray_state(health(orthanc={"status": "OFFLINE"}))[0] is False


def test_active_with_notes_and_tooltip_limit():
    active, text = tray.tray_state(health(router={"status": "WARNING"}, cloud={"status": "DISCONNECTED"}))
    assert active is True
    assert "rotina reiniciando" in text and "VOXEL PACS desconectado" in text
    assert len(text) <= tray.TOOLTIP_LIMIT


def test_fetch_health_returns_none_when_service_is_down(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise httpx.ConnectError("recusado")

    monkeypatch.setattr(tray.httpx, "get", refuse)
    assert tray.fetch_health("http://127.0.0.1:1") is None


def test_tray_icons_exist_and_installer_starts_tray():
    images = tray.image_dir()
    for name in ("tray-active.ico", "tray-inactive.ico", "router.ico", "favicon-active.png", "favicon-inactive.png"):
        assert (images / name).is_file(), name
    installer = (ROOT / "installer" / "VOXEL_ROUTER_SETUP.iss").read_text(encoding="utf-8-sig")
    assert 'Source: "..\\dist\\VOXELTray\\*"' in installer
    assert "{commonstartup}" in installer
    assert "'/F /IM {#TrayExeName}'" in installer
    build = (ROOT / "scripts" / "build_windows.ps1").read_text(encoding="utf-8-sig")
    assert "--name VOXELTray" in build and "pystray._win32" in build


def test_browser_tab_uses_same_rule():
    script = (ROOT / "frontend" / "static" / "js" / "router.js").read_text(encoding="utf-8")
    assert "function trayState(health)" in script
    assert "favicon-active.png" in script and "favicon-inactive.png" in script
