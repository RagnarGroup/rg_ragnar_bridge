"""Frame `stats`: el bridge devuelve el crudo de /proc que Recursos ya sabe leer, y en una
plataforma que no es Linux responde que no se puede medir."""

import sys

import pytest

from ragnar_bridge import metricas
from ragnar_bridge.bridge import Bridge
from ragnar_bridge.config import Config


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="lee /proc")
async def test_en_linux_devuelve_las_secciones_que_lee_recursos():
    resultado = await metricas.leer()

    assert resultado["ok"] is True
    secciones = resultado["raw"].split("@@@")
    assert len(secciones) == 7
    assert secciones[0].lstrip().startswith("cpu")
    assert "MemTotal" in secciones[1]


@pytest.mark.parametrize("plataforma", ["win32", "darwin"])
async def test_fuera_de_linux_no_se_mide(plataforma):
    assert await metricas.leer(plataforma) == {
        "ok": False,
        "error": "Recursos solo mide servidores Linux.",
        "code": "unsupported",
    }


async def test_el_bridge_responde_el_frame_stats_con_su_request_id(tmp_path, monkeypatch):
    async def leer_falso():
        return {"ok": True, "raw": "cpu  1 2 3 4"}

    monkeypatch.setattr(metricas, "leer", leer_falso)
    bridge = Bridge(Config(url="ws://x", token="t", workdir=str(tmp_path)), tmp_path / "estado")
    enviados = []

    async def enviar(mensaje):
        enviados.append(mensaje)

    bridge.enviar = enviar
    await bridge._metricas({"type": "stats", "request_id": "r1"})

    assert enviados == [{"type": "stats_result", "request_id": "r1", "result": {"ok": True, "raw": "cpu  1 2 3 4"}}]
