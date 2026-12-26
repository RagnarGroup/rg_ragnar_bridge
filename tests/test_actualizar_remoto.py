"""Frame `update`: el bridge espera los turnos, se instala, se reinicia y avisa cómo
quedó; si la versión nueva no conecta, vuelve sola a la anterior."""

import asyncio
import sys
import time
import uuid

import pytest

import ragnar_bridge.actualizar as modulo
import ragnar_bridge.presencia as presencia
import ragnar_bridge.remoto as remoto
from helpers import FAKE, TOKEN, run
from ragnar_bridge import __version__, memoria
from ragnar_bridge.bridge import ErrorFatal, ejecutar
from ragnar_bridge.config import Config
from ragnar_bridge.presencia import Presencia

NUEVA = "99.0.0"
COMMIT = "abc1234def"


@pytest.fixture
def disco(monkeypatch):
    monkeypatch.setattr(presencia, "REVISAR_CADA", 0.02)
    monkeypatch.setattr(modulo, "CADA", 0.02)
    monkeypatch.setattr(remoto, "CADA", 0.02)
    monkeypatch.setattr(modulo, "ESPERA_CONEXION", 0.5)
    estado = {"version": __version__, "instalado": [], "falla": False}

    def instalar(origen, repetir=False):
        estado["instalado"].append(origen)
        if estado["falla"]:
            return False
        estado["version"] = __version__ if COMMIT in origen else NUEVA
        return True

    monkeypatch.setattr(modulo, "ultima_version", lambda: NUEVA)
    monkeypatch.setattr(modulo, "commit_instalado", lambda: COMMIT)
    monkeypatch.setattr(modulo, "version_en_disco", lambda: estado["version"])
    monkeypatch.setattr(modulo, "instalar", instalar)
    return estado


@pytest.fixture
async def levantar(tmp_path, ragnar):
    (tmp_path / "work").mkdir()
    tareas = []

    def _levantar(url=None, token=TOKEN):
        cfg = Config(
            url=url or ragnar.url,
            token=token,
            agents=["claude"],
            claude_cmd=[sys.executable, FAKE],
            workdir=str(tmp_path / "work"),
            config_dir=str(tmp_path / "claude"),
        )
        ragnar.conectado.clear()
        tarea = asyncio.create_task(ejecutar(cfg, tmp_path, presencia=Presencia(tmp_path / "config.json")))
        tareas.append(tarea)
        return tarea

    yield _levantar
    for tarea in tareas:
        tarea.cancel()
    await asyncio.gather(*tareas, return_exceptions=True)


async def _conectado(ragnar):
    await asyncio.wait_for(ragnar.conectado.wait(), 10)


async def _estado(ragnar, *esperados):
    vistos = []
    fin = time.monotonic() + 10
    while time.monotonic() < fin:
        msg = await asyncio.wait_for(ragnar.recibidos.get(), 10)
        if msg["type"] != "update_state":
            continue
        vistos.append(msg["estado"])
        if msg["estado"] in esperados:
            return msg, vistos
    raise AssertionError(vistos)


def _marca(tmp_path):
    return memoria.leer(tmp_path / "actualizando-config.json")


async def test_instala_se_reinicia_y_avisa_que_quedo_lista(tmp_path, ragnar, disco, levantar):
    primero = levantar()
    await _conectado(ragnar)
    await ragnar.enviar({"type": "update"})
    msg, vistos = await _estado(ragnar, "reiniciando")
    assert vistos[-2:] == ["instalando", "reiniciando"] and msg["version"] == NUEVA
    await asyncio.wait_for(asyncio.shield(primero), 10)
    assert disco["instalado"] == [modulo.ORIGEN]
    assert _marca(tmp_path)["commit"] == COMMIT

    segundo = levantar()
    msg, _ = await _estado(ragnar, "listo", "error")
    assert msg == {"type": "update_state", "estado": "listo", "version": __version__, "mensaje": None}
    assert _marca(tmp_path) == {} and not segundo.done()


async def test_espera_a_que_termine_el_turno(ragnar, disco, levantar):
    primero = levantar()
    await _conectado(ragnar)
    tid = str(uuid.uuid4())
    await ragnar.enviar(run(tid, prompt="SLEEP"))
    await asyncio.sleep(0.3)
    await ragnar.enviar({"type": "update"})
    msg, _ = await _estado(ragnar, "esperando")
    assert msg["mensaje"]
    await asyncio.sleep(0.3)
    assert disco["instalado"] == [] and not primero.done()

    await ragnar.enviar({"type": "cancel", "task_id": tid})
    await _estado(ragnar, "reiniciando")
    await asyncio.wait_for(asyncio.shield(primero), 10)


async def test_si_no_se_libera_no_cambia_nada(ragnar, disco, levantar, monkeypatch):
    monkeypatch.setattr(modulo, "ESPERA_TURNOS", 0.2)
    primero = levantar()
    await _conectado(ragnar)
    await ragnar.enviar(run(str(uuid.uuid4()), prompt="SLEEP"))
    await asyncio.sleep(0.3)
    await ragnar.enviar({"type": "update"})
    msg, _ = await _estado(ragnar, "error")
    assert "no se cambió nada" in msg["mensaje"]
    assert disco["instalado"] == [] and not primero.done()


async def test_si_la_descarga_falla_sigue_en_marcha_y_se_puede_repetir(tmp_path, ragnar, disco, levantar):
    primero = levantar()
    await _conectado(ragnar)
    disco["falla"] = True
    await ragnar.enviar({"type": "update"})
    msg, _ = await _estado(ragnar, "error")
    assert f"Sigue instalada la {__version__}" in msg["mensaje"]
    assert _marca(tmp_path) == {} and not primero.done()

    disco["falla"] = False
    await ragnar.enviar({"type": "update"})
    await _estado(ragnar, "reiniciando")


async def test_dos_pedidos_seguidos_instalan_una_vez(ragnar, disco, levantar):
    primero = levantar()
    await _conectado(ragnar)
    await ragnar.enviar({"type": "update"})
    await ragnar.enviar({"type": "update"})
    await _estado(ragnar, "reiniciando")
    await asyncio.wait_for(asyncio.shield(primero), 10)
    assert disco["instalado"] == [modulo.ORIGEN]


async def test_un_resultado_ya_avisado_no_se_repite_al_reconectar(ragnar, disco, levantar, monkeypatch):
    monkeypatch.setattr(modulo, "ultima_version", lambda: __version__)
    levantar()
    await _conectado(ragnar)
    await ragnar.enviar({"type": "update"})
    await _estado(ragnar, "listo")
    ragnar.conectado.clear()
    await ragnar._ws.close()
    await _conectado(ragnar)
    await asyncio.sleep(0.3)
    while not ragnar.recibidos.empty():
        assert ragnar.recibidos.get_nowait()["type"] != "update_state"


async def test_al_dia_no_instala(ragnar, disco, levantar, monkeypatch):
    monkeypatch.setattr(modulo, "ultima_version", lambda: __version__)
    primero = levantar()
    await _conectado(ragnar)
    await ragnar.enviar({"type": "update"})
    msg, _ = await _estado(ragnar, "listo", "error")
    assert msg["estado"] == "listo" and msg["version"] == __version__
    assert disco["instalado"] == [] and not primero.done()


async def test_si_la_nueva_no_conecta_vuelve_a_la_anterior(tmp_path, ragnar, disco, levantar):
    memoria.guardar(tmp_path / "actualizando-config.json", {"version": NUEVA, "commit": COMMIT})
    nueva = levantar(url="ws://127.0.0.1:9")
    await asyncio.wait_for(asyncio.shield(nueva), 10)
    assert disco["instalado"] == [f"{modulo.ORIGEN}@{COMMIT}"]

    levantar()
    msg, _ = await _estado(ragnar, "listo", "error")
    assert msg["estado"] == "error" and COMMIT[:7] in msg["mensaje"]
    assert _marca(tmp_path) == {}


async def test_si_ragnar_rechaza_a_la_nueva_vuelve_en_vez_de_quedar_apagada(tmp_path, disco, levantar):
    memoria.guardar(tmp_path / "actualizando-config.json", {"version": NUEVA, "commit": COMMIT})
    nueva = levantar(token="otro")
    await asyncio.wait_for(asyncio.shield(nueva), 10)
    assert disco["instalado"] == [f"{modulo.ORIGEN}@{COMMIT}"]

    with pytest.raises(ErrorFatal):
        await asyncio.wait_for(asyncio.shield(levantar(token="otro")), 10)
    assert len(disco["instalado"]) == 1


async def test_sin_red_para_volver_sigue_intentando_conectar(tmp_path, ragnar, disco, levantar):
    memoria.guardar(tmp_path / "actualizando-config.json", {"version": NUEVA, "commit": COMMIT})
    disco["falla"] = True
    nueva = levantar(url="ws://127.0.0.1:9")
    await asyncio.sleep(1.5)
    assert disco["instalado"] and not nueva.done()
    assert _marca(tmp_path)["commit"] == COMMIT
