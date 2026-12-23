"""El bridge mide solo el consumo de cada cuenta de Claude una vez por media hora, sin
renovar tokens vencidos, sin insistir tras un fallo y sin repetir la medicion al
reiniciar; lo nuevo le llega a Ragnar en el sondeo de rutina."""

import asyncio
import io
import json
import time
import urllib.error

import pytest

from ragnar_bridge import bridge as modulo_bridge
from ragnar_bridge.agents import claude as modulo
from ragnar_bridge.agents.claude import ClaudeAdaptador
from ragnar_bridge.bridge import MEDIR_CADA, Bridge
from ragnar_bridge.config import Config
from test_cuota_bajo_demanda import _AgenteFalso, _WsFalso


@pytest.fixture(autouse=True)
def _cuota_limpia():
    modulo._estado_cuota.clear()
    yield
    modulo._estado_cuota.clear()


@pytest.fixture
def pedidos(monkeypatch):
    hechos = []

    def urlopen(pedido, timeout):
        hechos.append(pedido.full_url)
        if "profile" in pedido.full_url:
            return io.BytesIO(b'{"account": {"email": "a@x.com"}}')
        return io.BytesIO(json.dumps({"five_hour": {"utilization": 5.0 + len(hechos), "resets_at": None}}).encode())

    monkeypatch.setattr(modulo.urllib.request, "urlopen", urlopen)
    return hechos


def _adaptador(tmp_path, vence=None, cuentas=("a", "b")):
    for nombre in cuentas:
        carpeta = tmp_path / nombre
        carpeta.mkdir(exist_ok=True)
        oauth = {"accessToken": "t", "expiresAt": vence or (time.time() + 7200) * 1000}
        (carpeta / ".credentials.json").write_text(json.dumps({"claudeAiOauth": oauth}), encoding="utf-8")
    carpetas = [str(tmp_path / n) for n in cuentas]
    cfg = Config(url="ws://x", token="t", workdir=str(tmp_path), config_dir=carpetas[0], claude_cuentas=carpetas)
    return ClaudeAdaptador(cfg, tmp_path)


def _usos(pedidos):
    return [p for p in pedidos if "usage" in p]


def test_mide_cada_cuenta_una_vez_por_periodo(tmp_path, pedidos):
    adaptador = _adaptador(tmp_path)
    medida = adaptador.medir_consumo(MEDIR_CADA)
    assert medida["quota"]["bloques"][0]["ventana"] == "5h"
    assert medida["quota_at"].endswith("Z")
    assert len(_usos(pedidos)) == 2
    assert adaptador.medir_consumo(MEDIR_CADA) is None
    assert len(_usos(pedidos)) == 2


def test_un_reinicio_no_adelanta_la_medicion(tmp_path, pedidos):
    _adaptador(tmp_path).medir_consumo(MEDIR_CADA)
    modulo._estado_cuota.clear()
    assert _adaptador(tmp_path).medir_consumo(MEDIR_CADA) is None
    assert len(_usos(pedidos)) == 2


def test_vuelve_a_medir_cuando_pasa_el_periodo(tmp_path, pedidos):
    adaptador = _adaptador(tmp_path, cuentas=("a",))
    carpeta = adaptador.cuentas.dirs[0]
    adaptador.cuentas.anotar_cuota(carpeta, {"plan": None, "bloques": []}, ahora=time.time() - MEDIR_CADA - 1)
    assert adaptador.medir_consumo(MEDIR_CADA) is not None
    assert len(_usos(pedidos)) == 1


def test_no_renueva_ni_usa_un_token_vencido(tmp_path, pedidos, monkeypatch):
    adaptador = _adaptador(tmp_path, vence=(time.time() - 60) * 1000)
    monkeypatch.setattr(adaptador, "_renovar_token", lambda *_: pytest.fail("no se renueva"))
    assert adaptador.medir_consumo(MEDIR_CADA) is None
    assert pedidos == []


def test_un_fallo_no_se_reintenta_hasta_el_periodo_siguiente(tmp_path, monkeypatch):
    intentos = []

    def urlopen(pedido, timeout):
        intentos.append(pedido)
        raise urllib.error.URLError("sin red")

    monkeypatch.setattr(modulo.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(modulo, "_MIN_ENTRE_CONSULTAS", 0)
    adaptador = _adaptador(tmp_path, cuentas=("a",))
    assert adaptador.medir_consumo(MEDIR_CADA) is None
    assert adaptador.medir_consumo(MEDIR_CADA) is None
    assert len(intentos) == 1


async def test_el_sondeo_de_rutina_envia_la_medicion_nueva(tmp_path, monkeypatch):
    medida = {
        "quota": {"plan": "max", "bloques": [{"grupo": None, "ventana": "5h", "usado": 42, "resetea": None}]},
        "quota_at": "2026-12-22T12:00:00Z",
    }

    class _Medido(_AgenteFalso):
        def medir_consumo(self, cada):
            return medida

    agente = _Medido(None)
    bridge = Bridge(Config(url="ws://x", token="t", workdir=str(tmp_path), reprobar_cada=0), tmp_path)
    bridge.adaptadores = {"claude": agente}
    bridge._ws = _WsFalso()
    monkeypatch.setattr(modulo_bridge.log, "info", lambda *a: None)
    vigia = asyncio.create_task(bridge._vigilar_agentes())
    for _ in range(200):
        if bridge._ws.enviados:
            break
        await asyncio.sleep(0.01)
    vigia.cancel()
    informado = bridge._ws.enviados[-1]["agents"][0]
    assert informado["quota"] == medida["quota"]
    assert informado["quota_at"] == medida["quota_at"]
    assert agente.consultas == 0
    assert json.loads((tmp_path / "cuotas-agentes.json").read_text(encoding="utf-8"))["claude"] == medida
