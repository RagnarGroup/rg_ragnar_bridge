"""Varias cuentas de Claude Code: eleccion por cuota libre, cuentas agotadas o sin
login, copia del transcript a la cuenta que sigue y cambio automatico de cuenta a
mitad de turno cuando una toca su limite."""

import asyncio
import json
import os
import sys
import time
import uuid

import pytest

from ragnar_bridge import cuentas as modulo
from ragnar_bridge.agents.claude import PROMPT_CONTINUAR, ClaudeAdaptador, TraductorClaude
from ragnar_bridge.bridge import ejecutar
from ragnar_bridge.config import Config, ConfigError, cargar
from ragnar_bridge.cuentas import Cuentas
from ragnar_bridge.protocolo import RunInvalido, validar_run
from helpers import FAKE, TOKEN, run as _run


def _cuota(cinco, semana=0):
    return {
        "plan": "max",
        "bloques": [
            {"grupo": None, "ventana": "5h", "usado": cinco, "resetea": None},
            {"grupo": None, "ventana": "semana", "usado": semana, "resetea": None},
            {"grupo": "Opus", "ventana": "semana", "usado": 100, "resetea": None},
        ],
    }


def test_auto_descubre_los_perfiles_con_login_en_orden_natural(tmp_path):
    for nombre in (".claude-acc10", ".claude-acc2", ".claude-sin", ".claude"):
        (tmp_path / nombre).mkdir()
    for nombre in (".claude-acc10", ".claude-acc2", ".claude"):
        (tmp_path / nombre / ".credentials.json").write_text("{}")
    assert modulo.resolver("auto", "~/.claude", tmp_path) == [
        str(tmp_path / ".claude-acc2"),
        str(tmp_path / ".claude-acc10"),
    ]


def test_sin_cuentas_queda_la_carpeta_de_siempre(tmp_path):
    assert modulo.resolver(None, str(tmp_path / "c")) == [str(tmp_path / "c")]
    assert modulo.resolver("auto", str(tmp_path / "c"), tmp_path / "vacio") == [str(tmp_path / "c")]


def test_la_config_valida_claude_cuentas(tmp_path):
    ruta = tmp_path / "config.json"
    ruta.write_text(json.dumps({"url": "ws://x", "token": "t", "claude_cuentas": "todas"}))
    with pytest.raises(ConfigError):
        cargar(ruta)
    ruta.write_text(json.dumps({"url": "ws://x", "token": "t", "claude_cuentas": ["~/.claude-acc2"]}))
    assert cargar(ruta).claude_cuentas == ["~/.claude-acc2"]


def test_elige_la_de_mas_cuota_libre_mirando_5h_y_semana():
    cuentas = Cuentas(["a", "b", "c"])
    cuentas.anotar_cuota("a", _cuota(80))
    cuentas.anotar_cuota("b", _cuota(10, 95))
    cuentas.anotar_cuota("c", _cuota(30, 40))
    assert cuentas.elegir() == "c"
    assert cuentas.activa == "c"


def test_saltea_las_agotadas_y_las_sin_login():
    cuentas = Cuentas(["a", "b", "c"])
    cuentas.anotar_cuota("a", _cuota(0))
    cuentas.anotar_cuota("b", _cuota(5))
    cuentas.anotar_cuota("c", _cuota(90))
    cuentas.marcar_agotada("a", time.time() + 3600)
    cuentas.anotar_rechazo("b", True)
    assert cuentas.elegir() == "c"
    cuentas.anotar_rechazo("b", False)
    assert cuentas.elegir() == "b"


def test_si_todas_estan_agotadas_elige_la_que_se_libera_antes():
    cuentas = Cuentas(["a", "b"])
    ahora = time.time()
    cuentas.marcar_agotada("a", ahora + 7200)
    cuentas.marcar_agotada("b", ahora + 600)
    assert cuentas.disponibles() == []
    assert cuentas.elegir() == "b"


def test_una_agotada_vuelve_al_pasar_su_reinicio():
    cuentas = Cuentas(["a"])
    cuentas.marcar_agotada("a", 1000.0, ahora=500.0)
    assert cuentas.disponibles(ahora=900.0) == []
    assert cuentas.disponibles(ahora=1001.0) == ["a"]


def test_la_cuenta_pedida_gana_aunque_tenga_menos_cuota_libre():
    cuentas = Cuentas(["/h/.claude-acc2", "/h/.claude-acc3"])
    cuentas.anotar_cuota("/h/.claude-acc2", _cuota(90))
    cuentas.anotar_cuota("/h/.claude-acc3", _cuota(0))
    cuentas.anotar_email("/h/.claude-acc2", "ana@x.com")
    for pedida in ("ana@x.com", "ana", "acc2"):
        assert cuentas.elegir(pedida=pedida) == "/h/.claude-acc2"
    assert cuentas.elegir() == "/h/.claude-acc3"


def test_si_la_cuenta_pedida_no_sirve_elige_la_de_mas_cuota():
    cuentas = Cuentas(["/h/.claude-acc2", "/h/.claude-acc3"])
    cuentas.marcar_agotada("/h/.claude-acc2", time.time() + 3600)
    assert cuentas.elegir(pedida="acc2") == "/h/.claude-acc3"
    assert cuentas.elegir(pedida="no-existe") == "/h/.claude-acc3"


def test_el_run_valida_la_cuenta():
    tid = str(uuid.uuid4())
    assert validar_run(_run(tid)).cuenta is None
    assert validar_run(_run(tid, cuenta="")).cuenta is None
    assert validar_run(_run(tid, cuenta="ana@x.com")).cuenta == "ana@x.com"
    for mala in (7, "x" * 121):
        with pytest.raises(RunInvalido):
            validar_run(_run(tid, cuenta=mala))


def test_el_resumen_dice_cual_esta_activa_y_hasta_cuando_esta_agotada():
    cuentas = Cuentas(["/h/.claude-acc2", "/h/.claude-acc3"])
    cuentas.anotar_cuota("/h/.claude-acc2", _cuota(100))
    cuentas.marcar_agotada("/h/.claude-acc2", 4102444800.0)
    cuentas.anotar_email("/h/.claude-acc3", "b@x.com")
    cuentas.elegir()
    resumen = cuentas.resumen()
    assert [c["etiqueta"] for c in resumen] == ["acc2", "b"]
    assert resumen[0]["agotada_hasta"] == "2100-01-01T00:00:00Z"
    assert resumen[0]["quota"] == _cuota(100)
    assert resumen[1]["activa"] is True and resumen[1]["email"] == "b@x.com"


def test_cada_cuenta_se_llama_como_su_correo():
    cuentas = Cuentas(["/h/.claude", "/h/.claude-acc3", "/h/.claude-acc4"])
    cuentas.anotar_email("/h/.claude", "desarrollo@x.com")
    cuentas.anotar_email("/h/.claude-acc3", "edurand@x.com")
    assert [c["etiqueta"] for c in cuentas.resumen()] == ["desarrollo", "edurand", "acc4"]


def test_si_dos_cuentas_se_llamarian_igual_queda_el_nombre_de_la_carpeta():
    cuentas = Cuentas(["/h/.claude-acc2", "/h/.claude-acc3", "/h/.claude-ana"])
    cuentas.anotar_email("/h/.claude-acc2", "gus@x.com")
    cuentas.anotar_email("/h/.claude-acc3", "gus@y.com")
    assert [c["etiqueta"] for c in cuentas.resumen()] == ["acc2", "acc3", "ana"]
    cuentas.anotar_email("/h/.claude-acc3", "ana@y.com")
    assert [c["etiqueta"] for c in cuentas.resumen()] == ["gus", "acc3", "ana"]


def test_traer_sesion_copia_la_version_mas_nueva_y_su_carpeta(tmp_path):
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    cwd = "C:\\repo\\x"
    vieja = modulo.transcript(b, cwd, "s1")
    nueva = modulo.transcript(a, cwd, "s1")
    for ruta, texto in ((vieja, "viejo"), (nueva, "nuevo")):
        ruta.parent.mkdir(parents=True)
        ruta.write_text(texto)
    os.utime(vieja, (1000, 1000))
    (nueva.with_suffix("") / "subagents").mkdir(parents=True)
    (nueva.with_suffix("") / "subagents" / "x.jsonl").write_text("sub")

    assert modulo.traer_sesion([a, b], b, cwd, "s1") is True
    assert vieja.read_text() == "nuevo"
    assert (vieja.with_suffix("") / "subagents" / "x.jsonl").read_text() == "sub"
    assert modulo.traer_sesion([a, b], b, cwd, "s1") is False


def test_el_traductor_corta_al_limite_y_retiene_lo_que_sigue():
    cuentas = Cuentas(["a", "b"])
    traductor = TraductorClaude(cuentas, "a")
    info = {"status": "rejected", "resetsAt": 4102444800}
    assert traductor.evento({"type": "rate_limit_event", "rate_limit_info": info})
    assert traductor.evento({"type": "assistant", "error": "rate_limit"}) == []
    assert traductor.evento({"type": "result", "is_error": True}) == []
    assert traductor.corte == "limite"
    assert cuentas.agotada_hasta("a") == 4102444800
    assert [e["type"] for e in traductor.retenidos()] == ["assistant", "result"]
    assert cuentas.disponibles() == ["b"]


def test_el_traductor_reconoce_el_limite_por_el_texto_del_result():
    cuentas = Cuentas(["a"])
    traductor = TraductorClaude(cuentas, "a")
    assert traductor.evento({"type": "result", "is_error": True, "result": "You've hit your weekly limit"}) == []
    assert traductor.corte == "limite"


def test_el_login_vencido_marca_la_cuenta_sin_login():
    cuentas = Cuentas(["a", "b"])
    traductor = TraductorClaude(cuentas, "a")
    traductor.evento({"type": "assistant", "error": "authentication_failed"})
    assert traductor.corte == "login"
    assert cuentas.con_login("a") is False
    assert cuentas.agotada_hasta("a") is None


def test_un_turno_normal_no_se_corta():
    traductor = TraductorClaude(Cuentas(["a"]), "a")
    eventos = [{"type": "assistant", "message": {}}, {"type": "result", "is_error": False}]
    assert [traductor.evento(e) for e in eventos] == [[e] for e in eventos]
    assert traductor.corte is None


def test_con_una_sola_cuenta_no_hay_reintento(tmp_path):
    adaptador = ClaudeAdaptador(Config(url="ws://x", token="t", config_dir=str(tmp_path / "c")), tmp_path)
    traductor = TraductorClaude(adaptador.cuentas, adaptador.cuentas.dirs[0])
    traductor.evento({"type": "assistant", "error": "rate_limit"})
    assert adaptador.reintento(object(), traductor) is None
    assert adaptador.cuentas_reportadas() is None


def _cfg_cuentas(tmp_path, ragnar, nombres):
    dirs = [tmp_path / n for n in nombres]
    for d in dirs:
        d.mkdir()
    (tmp_path / "work").mkdir()
    return Config(
        url=ragnar.url,
        token=TOKEN,
        agents=["claude"],
        claude_cmd=[sys.executable, FAKE],
        workdir=str(tmp_path / "work"),
        claude_cuentas=[str(d) for d in dirs],
        claude_espera_conectores=0,
    ), dirs


@pytest.fixture
async def dos_cuentas(tmp_path, ragnar, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_TRANSCRIPT", "1")
    cfg, dirs = _cfg_cuentas(tmp_path, ragnar, [".claude-acc2", ".claude-acc3"])
    (dirs[0] / "agotada").write_text("")
    tarea = asyncio.create_task(ejecutar(cfg, tmp_path))
    await asyncio.wait_for(ragnar.conectado.wait(), 10)
    yield dirs
    tarea.cancel()
    await asyncio.gather(tarea, return_exceptions=True)


async def _hasta_done_con_avisos(ragnar, tid):
    eventos, avisos = [], []
    while True:
        msg = await asyncio.wait_for(ragnar.recibidos.get(), 15)
        if msg.get("type") == "agents":
            avisos.append(msg)
        elif msg.get("task_id") == tid and msg["type"] == "event":
            eventos.append(msg["raw"])
        elif msg.get("task_id") == tid:
            return eventos, msg, avisos


async def _esperar_sondeo_inicial(ragnar):
    while (await asyncio.wait_for(ragnar.recibidos.get(), 15)).get("type") != "agents":
        pass


async def test_al_tocar_el_limite_el_turno_sigue_en_otra_cuenta(dos_cuentas, ragnar):
    acc2, acc3 = dos_cuentas
    await _esperar_sondeo_inicial(ragnar)
    tid = str(uuid.uuid4())
    await ragnar.enviar(_run(tid, prompt="hola", fallback="hola con contexto"))
    eventos, fin, avisos = await _hasta_done_con_avisos(ragnar, tid)

    inicios = [e for e in eventos if e["type"] == "system"]
    assert [e["config_dir"] for e in inicios] == [str(acc2), str(acc3)]
    segundo = inicios[1]["argv"]
    assert "--resume" in segundo and segundo[-1] == PROMPT_CONTINUAR
    assert not any(e.get("error") for e in eventos if e["type"] == "assistant")
    assert [e["is_error"] for e in eventos if e["type"] == "result"] == [False]
    assert fin["exit_code"] == 0

    transcript = modulo.transcript(str(acc3), str(acc3.parent / "work"), tid)
    lineas = [json.loads(x) for x in transcript.read_text().splitlines()]
    assert [x["cuenta"] for x in lineas] == [".claude-acc2", ".claude-acc3"]

    cuentas = avisos[-1]["agents"][0]["cuentas"]
    assert [(c["etiqueta"], c["activa"], bool(c["agotada_hasta"])) for c in cuentas] == [
        ("acc2", False, True),
        ("acc3", True, False),
    ]


async def test_el_turno_siguiente_arranca_directo_en_la_cuenta_libre(dos_cuentas, ragnar):
    acc2, acc3 = dos_cuentas
    for _ in range(2):
        tid = str(uuid.uuid4())
        await ragnar.enviar(_run(tid))
        eventos, _ = await ragnar.hasta_done(tid)
    assert [e["config_dir"] for e in eventos if e["type"] == "system"] == [str(acc3)]


async def test_el_turno_corre_en_la_cuenta_pedida(tmp_path, ragnar):
    cfg, dirs = _cfg_cuentas(tmp_path, ragnar, [".claude-acc2", ".claude-acc3"])
    tarea = asyncio.create_task(ejecutar(cfg, tmp_path))
    try:
        await asyncio.wait_for(ragnar.conectado.wait(), 10)
        usadas = []
        for pedida in ("acc3", "acc2"):
            tid = str(uuid.uuid4())
            await ragnar.enviar(_run(tid, cuenta=pedida))
            eventos, _ = await ragnar.hasta_done(tid)
            usadas += [e["config_dir"] for e in eventos if e["type"] == "system"]
    finally:
        tarea.cancel()
        await asyncio.gather(tarea, return_exceptions=True)
    assert usadas == [str(dirs[1]), str(dirs[0])]


async def test_si_la_cuenta_pedida_toca_el_limite_el_turno_sigue_en_otra(dos_cuentas, ragnar):
    acc2, acc3 = dos_cuentas
    tid = str(uuid.uuid4())
    await ragnar.enviar(_run(tid, cuenta="acc2"))
    eventos, fin = await ragnar.hasta_done(tid)
    assert [e["config_dir"] for e in eventos if e["type"] == "system"] == [str(acc2), str(acc3)]
    assert fin["exit_code"] == 0


async def test_si_todas_tocan_el_limite_la_app_ve_el_error(tmp_path, ragnar, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_TRANSCRIPT", "1")
    cfg, dirs = _cfg_cuentas(tmp_path, ragnar, [".claude-acc2", ".claude-acc3"])
    for d in dirs:
        (d / "agotada").write_text("")
    tarea = asyncio.create_task(ejecutar(cfg, tmp_path))
    try:
        await asyncio.wait_for(ragnar.conectado.wait(), 10)
        tid = str(uuid.uuid4())
        await ragnar.enviar(_run(tid))
        eventos, fin = await ragnar.hasta_done(tid)
    finally:
        tarea.cancel()
        await asyncio.gather(tarea, return_exceptions=True)
    assert len([e for e in eventos if e["type"] == "system"]) == 2
    assert [e.get("error") for e in eventos if e["type"] == "assistant"] == ["rate_limit"]
    assert [e["is_error"] for e in eventos if e["type"] == "result"] == [True]
    assert fin["exit_code"] == 1
