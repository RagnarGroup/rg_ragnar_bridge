"""La ultima cuota conocida sobrevive a un reinicio del bridge: la de cada agente y la
de cada cuenta de Claude, con su hora, el email, el agotamiento y la espera de un 429."""

import io
import json
import time
import urllib.error

import pytest

from ragnar_bridge.agents import claude as modulo
from ragnar_bridge.agents.claude import ClaudeAdaptador
from ragnar_bridge.bridge import Bridge
from ragnar_bridge.config import Config
from ragnar_bridge.cuentas import Cuentas
from test_cuota_bajo_demanda import _AgenteFalso, _WsFalso

CUOTA = {"plan": "team", "bloques": [{"grupo": None, "ventana": "5h", "usado": 3, "resetea": None}]}


@pytest.fixture(autouse=True)
def _cuota_limpia():
    modulo._estado_cuota.clear()
    yield
    modulo._estado_cuota.clear()


def _bridge(tmp_path, agente):
    bridge = Bridge(Config(url="ws://x", token="t", workdir=str(tmp_path)), tmp_path)
    bridge.adaptadores = {"claude": agente}
    bridge._ws = _WsFalso()
    return bridge


async def test_un_bridge_nuevo_informa_la_ultima_cuota_sin_consultarla(tmp_path):
    primero = _bridge(tmp_path, _AgenteFalso(CUOTA))
    await primero._sondear_y_avisar()
    sellada = primero._ws.enviados[-1]["agents"][0]["quota_at"]

    agente = _AgenteFalso(None)
    segundo = _bridge(tmp_path, agente)
    await segundo._sondear_y_avisar(con_cuota=False)
    informado = segundo._ws.enviados[-1]["agents"][0]
    assert agente.consultas == 0
    assert informado["quota"] == CUOTA
    assert informado["quota_at"] == sellada


async def test_un_archivo_de_cuotas_ilegible_no_impide_arrancar(tmp_path):
    (tmp_path / "cuotas-agentes.json").write_text("{roto", encoding="utf-8")
    bridge = _bridge(tmp_path, _AgenteFalso(CUOTA))
    await bridge._sondear_y_avisar(con_cuota=False)
    assert bridge._ws.enviados[-1]["agents"][0].get("quota") is None


def test_las_cuentas_recuerdan_cuota_hora_email_y_agotamiento(tmp_path):
    ruta = tmp_path / "cuentas-claude.json"
    cuentas = Cuentas(["/h/.claude-acc2", "/h/.claude-acc3"], ruta)
    cuentas.anotar_cuota("/h/.claude-acc2", CUOTA, ahora=1792324800.0)
    cuentas.anotar_email("/h/.claude-acc2", "a@x.com")
    cuentas.marcar_agotada("/h/.claude-acc3", 4102444800.0)

    acc2, acc3 = Cuentas(["/h/.claude-acc2", "/h/.claude-acc3"], ruta).resumen()
    assert acc2["quota"] == CUOTA
    assert acc2["quota_at"] == "2026-10-18T12:00:00Z"
    assert acc2["email"] == "a@x.com"
    assert acc3["quota"] is None and acc3["quota_at"] is None
    assert acc3["agotada_hasta"] == "2100-01-01T00:00:00Z"


@pytest.mark.parametrize("contenido", ["{roto", "[]", '{"/h/a": 5}', '{"/h/a": {"cuota": 1, "agotada_hasta": "x"}}'])
def test_un_archivo_de_cuentas_danado_se_ignora(tmp_path, contenido):
    ruta = tmp_path / "cuentas-claude.json"
    ruta.write_text(contenido, encoding="utf-8")
    cuentas = Cuentas(["/h/a"], ruta)
    assert cuentas.resumen()[0]["quota"] is None
    assert cuentas.disponibles() == ["/h/a"]


def test_la_espera_de_un_429_sobrevive_al_reinicio(tmp_path, monkeypatch):
    carpeta = tmp_path / "claude"
    carpeta.mkdir()
    (carpeta / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}), encoding="utf-8")
    cfg = Config(url="ws://x", token="t", config_dir=str(carpeta))
    pedidos = []

    def urlopen(pedido, timeout):
        pedidos.append(pedido)
        raise urllib.error.HTTPError(pedido.full_url, 429, "Too Many", {"Retry-After": "1800"}, io.BytesIO(b""))

    monkeypatch.setattr(modulo.urllib.request, "urlopen", urlopen)
    antes = ClaudeAdaptador(cfg, tmp_path)
    antes.cuentas.anotar_cuota(cfg.config_dir_abs, CUOTA)
    antes.cuota("2.1.0")
    assert len(pedidos) == 1

    modulo._estado_cuota.clear()
    assert ClaudeAdaptador(cfg, tmp_path).cuota("2.1.0") == CUOTA
    assert len(pedidos) == 1


def test_el_archivo_no_guarda_el_token(tmp_path, monkeypatch):
    carpeta = tmp_path / "claude"
    carpeta.mkdir()
    (carpeta / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "secreto-1"}}), encoding="utf-8")
    cuerpo = json.dumps({"five_hour": {"utilization": 5.0, "resets_at": None}}).encode()
    monkeypatch.setattr(modulo.urllib.request, "urlopen", lambda p, timeout: io.BytesIO(cuerpo))
    adaptador = ClaudeAdaptador(Config(url="ws://x", token="t", config_dir=str(carpeta)), tmp_path)
    adaptador.cuota("2.1.0")
    guardado = (tmp_path / "cuentas-claude.json").read_text(encoding="utf-8")
    assert "secreto-1" not in guardado
    datos = json.loads(guardado)[adaptador.cfg.config_dir_abs]
    assert datos["cuota"]["bloques"][0]["usado"] == 5
    assert abs(datos["cuota_at"] - time.time()) < 60


async def test_la_cuota_avisada_al_cambiar_de_cuenta_no_la_pisa_el_sondeo_siguiente(tmp_path):
    bridge = _bridge(tmp_path, _AgenteFalso(CUOTA))
    await bridge._sondear_y_avisar()
    nueva = {"plan": "team", "bloques": [{"grupo": None, "ventana": "5h", "usado": 77, "resetea": None}]}
    cuentas = Cuentas(["/h/.claude-acc2", "/h/.claude-acc3"])
    cuentas.anotar_cuota("/h/.claude-acc3", nueva, ahora=1792324800.0)
    cuentas.activa = "/h/.claude-acc3"
    adaptador = _AgenteFalso(None)
    adaptador.nombre = "claude"
    adaptador.cuentas = cuentas
    adaptador.cuentas_reportadas = cuentas.resumen

    await bridge._avisar_cuentas(adaptador)
    await bridge._sondear_y_avisar(con_cuota=False)
    informado = bridge._ws.enviados[-1]["agents"][0]
    assert informado["quota"] == nueva
    assert informado["quota_at"] == "2026-10-18T12:00:00Z"
