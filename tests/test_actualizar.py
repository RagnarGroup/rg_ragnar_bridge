"""`ragnar-bridge actualizar`: no corta un turno, comprueba que el bridge volvió
conectado con la versión nueva y deja la anterior si algo falla."""

import asyncio
import sys
import threading
import time
import uuid
import zipfile

import pytest

import ragnar_bridge.actualizar as modulo
import ragnar_bridge.presencia as presencia
from helpers import FAKE, TOKEN, run
from ragnar_bridge import __version__
from ragnar_bridge.actualizar import ErrorActualizar, actualizar
from ragnar_bridge.bridge import ejecutar
from ragnar_bridge.config import Config
from ragnar_bridge.presencia import Presencia, en_marcha, pedir_reinicio

NUEVA = "99.0.0"


@pytest.fixture(autouse=True)
def rapido(monkeypatch):
    monkeypatch.setattr(presencia, "REVISAR_CADA", 0.02)
    monkeypatch.setattr(modulo, "CADA", 0.02)
    monkeypatch.setattr(modulo, "ESPERA_CONEXION", 1.0)


@pytest.fixture
async def bridge(tmp_path, ragnar):
    (tmp_path / "work").mkdir()
    cfg = Config(
        url=ragnar.url,
        token=TOKEN,
        agents=["claude"],
        claude_cmd=[sys.executable, FAKE],
        workdir=str(tmp_path / "work"),
        config_dir=str(tmp_path / "claude"),
    )
    tarea = asyncio.create_task(ejecutar(cfg, tmp_path, presencia=Presencia(tmp_path / "config.json")))
    await asyncio.wait_for(ragnar.conectado.wait(), 10)
    yield tarea
    tarea.cancel()
    await asyncio.gather(tarea, return_exceptions=True)


async def _hasta(condicion, limite=10.0):
    fin = time.monotonic() + limite
    while not condicion():
        assert time.monotonic() < fin, "la condición no se cumplió"
        await asyncio.sleep(0.02)


async def test_en_marcha_anota_version_y_conexion_y_sale_al_pedirlo(tmp_path, bridge):
    await _hasta(lambda: en_marcha(tmp_path).get("config", {}).get("conectado"))
    estado = en_marcha(tmp_path)["config"]
    assert estado["version"] == __version__ and estado["en_curso"] == 0

    pedir_reinicio(tmp_path, "config")
    await asyncio.wait_for(asyncio.shield(bridge), 10)
    assert en_marcha(tmp_path) == {}
    assert not list(tmp_path.glob("reiniciar-*"))


async def test_el_reinicio_espera_a_que_termine_el_turno(tmp_path, bridge, ragnar):
    tid = str(uuid.uuid4())
    await ragnar.enviar(run(tid, prompt="SLEEP"))
    await _hasta(lambda: en_marcha(tmp_path).get("config", {}).get("en_curso") == 1)

    pedir_reinicio(tmp_path, "config")
    await asyncio.sleep(0.5)
    assert not bridge.done()

    await ragnar.enviar({"type": "cancel", "task_id": tid})
    await ragnar.hasta_done(tid, timeout=20)
    await asyncio.wait_for(asyncio.shield(bridge), 10)


async def test_un_pedido_viejo_no_reinicia_al_arrancar(tmp_path):
    pedir_reinicio(tmp_path, "config")
    vigia = asyncio.create_task(Presencia(tmp_path / "config.json").hasta_reinicio(lambda: True, lambda: 0))
    await asyncio.sleep(0.2)
    assert not vigia.done()
    vigia.cancel()
    await asyncio.gather(vigia, return_exceptions=True)


def test_una_escritura_fallida_se_reintenta(tmp_path, monkeypatch):
    actual = Presencia(tmp_path / "config.json")
    with monkeypatch.context() as m:
        m.setattr(presencia, "_escribir", lambda ruta, estado: False)
        actual._anotar(True, 1)
    assert en_marcha(tmp_path) == {}
    actual._anotar(True, 1)
    assert en_marcha(tmp_path)["config"]["en_curso"] == 1


def test_un_estado_sin_latido_reciente_no_cuenta_como_en_marcha(tmp_path, monkeypatch):
    Presencia(tmp_path / "config.json")._anotar(True, 0)
    assert "config" in en_marcha(tmp_path)
    ahora = time.time()
    monkeypatch.setattr(presencia.time, "time", lambda: ahora + presencia.VIGENCIA + 1)
    assert en_marcha(tmp_path) == {}


class Supervisor(threading.Thread):
    def __init__(self, config, disco, conecta=lambda version: True, en_curso=0):
        super().__init__(daemon=True)
        self.config, self.disco, self.conecta, self.en_curso = config, disco, conecta, en_curso
        self.arranques = []
        self.fin = threading.Event()

    def _arrancar(self):
        actual = Presencia(self.config)
        actual._arranque = str(len(self.arranques))
        self.arranques.append(self.disco["version"])
        return actual, self.disco["version"]

    def run(self):
        actual, version = self._arrancar()
        while not self.fin.is_set():
            presencia._escribir(
                actual.ruta,
                {
                    "arranque": actual._arranque,
                    "version": version,
                    "conectado": self.conecta(version),
                    "en_curso": self.en_curso,
                    "latido": time.time(),
                },
            )
            if self.en_curso == 0 and actual.pedido.exists():
                actual.olvidar()
                time.sleep(0.1)
                actual, version = self._arrancar()
            time.sleep(0.01)


@pytest.fixture
def maquina(tmp_path, monkeypatch):
    disco = {"version": __version__, "instalado": []}
    monkeypatch.setattr(modulo, "ultima_version", lambda: NUEVA)
    monkeypatch.setattr(modulo, "commit_instalado", lambda: "abc1234def")
    monkeypatch.setattr(modulo, "version_en_disco", lambda: disco["version"])

    def instalar(origen, repetir=False):
        disco["instalado"].append(origen)
        disco["version"] = __version__ if "@abc1234def" in origen else NUEVA
        return True

    monkeypatch.setattr(modulo, "instalar", instalar)
    disco["hilos"] = []

    def levantar(**kw):
        hilo = Supervisor(tmp_path / "config.json", disco, **kw)
        disco["hilos"].append(hilo)
        hilo.start()
        limite = time.monotonic() + 5
        while "config" not in en_marcha(tmp_path):
            assert time.monotonic() < limite
            time.sleep(0.01)
        return hilo

    disco["levantar"] = levantar
    yield disco
    for hilo in disco["hilos"]:
        hilo.fin.set()
        hilo.join(5)


def test_instala_reinicia_y_comprueba_la_conexion(tmp_path, maquina, capsys):
    bridge = maquina["levantar"]()
    assert actualizar(tmp_path) == 0
    assert maquina["instalado"] == [modulo.ORIGEN]
    assert bridge.arranques == [__version__, NUEVA]
    assert f"conectado con la {NUEVA}" in capsys.readouterr().out


def test_con_un_turno_en_curso_no_toca_nada(tmp_path, maquina):
    bridge = maquina["levantar"](en_curso=1)
    with pytest.raises(ErrorActualizar, match="no se cambió nada"):
        actualizar(tmp_path, espera=0.2)
    assert maquina["instalado"] == [] and bridge.arranques == [__version__]


def test_si_la_nueva_no_conecta_vuelve_a_la_anterior(tmp_path, maquina):
    bridge = maquina["levantar"](conecta=lambda version: version != NUEVA)
    with pytest.raises(ErrorActualizar, match="Quedó instalada la anterior"):
        actualizar(tmp_path)
    assert maquina["instalado"] == [modulo.ORIGEN, f"{modulo.ORIGEN}@abc1234def"]
    limite = time.monotonic() + 5
    while bridge.arranques != [__version__, NUEVA, __version__]:
        assert time.monotonic() < limite, bridge.arranques
        time.sleep(0.02)


def test_si_la_nueva_no_carga_el_bridge_sigue_en_la_anterior(tmp_path, maquina, monkeypatch):
    bridge = maquina["levantar"]()
    monkeypatch.setattr(modulo, "version_en_disco", lambda: None if maquina["version"] == NUEVA else __version__)
    with pytest.raises(ErrorActualizar, match="no se tocó.*Quedó instalada la anterior"):
        actualizar(tmp_path)
    assert maquina["version"] == __version__ and bridge.arranques == [__version__]


def test_si_la_descarga_falla_no_reinstala_nada(tmp_path, maquina, monkeypatch):
    bridge = maquina["levantar"]()
    monkeypatch.setattr(modulo, "instalar", lambda origen, repetir=False: False)
    with pytest.raises(ErrorActualizar, match=f"Sigue instalada la {__version__}"):
        actualizar(tmp_path)
    assert bridge.arranques == [__version__]


def test_sin_bridge_en_marcha_instala_y_avisa(tmp_path, maquina, capsys):
    assert actualizar(tmp_path) == 1
    assert maquina["instalado"] == [modulo.ORIGEN]
    assert "a mano" in capsys.readouterr().err


def test_leer_el_commit_no_deja_abierto_el_lanzador(tmp_path, monkeypatch):
    paquetes = tmp_path / "site-packages"
    datos = paquetes / "ragnar_bridge-1.0.0.dist-info"
    datos.mkdir(parents=True)
    (datos / "METADATA").write_text("Metadata-Version: 2.1\nName: ragnar-bridge\nVersion: 1.0.0\n")
    (datos / "direct_url.json").write_text('{"url": "x", "vcs_info": {"commit_id": "abc1234def"}}')
    lanzador = tmp_path / "ragnar-bridge.exe"
    with zipfile.ZipFile(lanzador, "w") as z:
        z.writestr("__main__.py", "")
    monkeypatch.setattr(modulo, "PAQUETES", paquetes)
    monkeypatch.setattr(sys, "path", [str(lanzador), *sys.path])
    assert modulo.commit_instalado() == "abc1234def"
    lanzador.rename(tmp_path / "movido.exe")


def test_comprobar_solo_informa(tmp_path, maquina, monkeypatch, capsys):
    maquina["levantar"]()
    assert actualizar(tmp_path, comprobar=True) == 1
    monkeypatch.setattr(modulo, "ultima_version", lambda: __version__)
    assert actualizar(tmp_path, comprobar=True) == 0
    assert actualizar(tmp_path) == 0
    assert maquina["instalado"] == []
    assert "Ya está al día" in capsys.readouterr().out


def test_el_codigo_nuevo_en_disco_con_el_bridge_viejo_solo_reinicia(tmp_path, maquina, monkeypatch):
    maquina["version"] = "0.0.1"
    bridge = maquina["levantar"]()
    maquina["version"] = __version__
    monkeypatch.setattr(modulo, "ultima_version", lambda: __version__)
    assert actualizar(tmp_path) == 0
    assert maquina["instalado"] == [] and bridge.arranques == ["0.0.1", __version__]
