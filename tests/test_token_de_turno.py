"""El MCP de tickets usa el token del usuario que escribio en ese turno, no el de la
config. El archivo de MCP no guarda ningun token: cada turno lo pasa en el entorno de
`claude`, y los archivos viejos con token se borran."""

import json
import uuid

from ragnar_bridge.agents.claude import MCP_CONFIG, ClaudeAdaptador, escribir_mcp_config, token_de_tickets
from ragnar_bridge.config import Config
from ragnar_bridge.protocolo import validar_run


def _run(**extra) -> dict:
    return {"session_id": str(uuid.uuid4()), "prompt": "hola", **extra}


def _cfg(**extra) -> Config:
    return Config(url="wss://panel.ejemplo.app/api/v1/bridge/ws", token="ragbrg_x", **extra)


def test_run_sin_el_campo_es_un_ragnar_viejo():
    turno = validar_run(_run())
    assert turno.token_de_turno is False
    assert token_de_tickets(_cfg(tickets_token="ragagt_config"), turno) == "ragagt_config"


def test_el_token_de_turno_gana_al_de_la_config():
    turno = validar_run(_run(tickets_token="ragagt_turno"))
    assert token_de_tickets(_cfg(tickets_token="ragagt_config"), turno) == "ragagt_turno"


def test_si_ragnar_no_pudo_emitirlo_el_turno_queda_sin_tickets():
    turno = validar_run(_run(tickets_token=None))
    assert turno.token_de_turno is True
    assert token_de_tickets(_cfg(tickets_token="ragagt_config"), turno) is None


def test_un_token_que_no_es_texto_se_rechaza():
    import pytest

    from ragnar_bridge.protocolo import RunInvalido

    with pytest.raises(RunInvalido):
        validar_run(_run(tickets_token=123))


def test_el_archivo_de_mcp_no_guarda_el_token_y_borra_los_viejos(tmp_path):
    viejo = tmp_path / "mcp-config-1b2c.json"
    viejo.write_text('{"headers": {"Authorization": "Bearer ragagt_viejo"}}', encoding="utf-8")
    (tmp_path / "mcp-config-1b2c.json.tmp-99").write_text("x", encoding="utf-8")
    (tmp_path / "claude-ajustes-1b2c.json").write_text("{}", encoding="utf-8")
    ruta = escribir_mcp_config(_cfg(), tmp_path)
    assert ruta == str(tmp_path / MCP_CONFIG)
    texto = open(ruta, encoding="utf-8").read()
    assert "ragagt" not in texto
    servidor = json.loads(texto)["mcpServers"]["tickets"]
    assert servidor["url"] == "https://panel.ejemplo.app/api/v1/mcp/"
    assert servidor["headers"] == {
        "Authorization": "Bearer ${RAGNAR_MCP_TICKETS_TOKEN}",
        "X-Agent-Name": "${RAGNAR_MCP_TICKETS_AGENTE}",
    }
    assert sorted(p.name for p in tmp_path.iterdir()) == ["claude-ajustes-1b2c.json", MCP_CONFIG]
    assert escribir_mcp_config(_cfg(), tmp_path) == ruta


def test_cada_turno_lleva_su_token_en_el_entorno(tmp_path, monkeypatch):
    monkeypatch.setenv("RAGNAR_MCP_TICKETS_TOKEN", "ragagt_heredado")
    cfg = _cfg(claude_espera_conectores=0)
    adaptador = ClaudeAdaptador(cfg, tmp_path)
    con_token = adaptador.preparar(validar_run(_run(tickets_token="ragagt_de_ana")), "ana")
    assert con_token.env["RAGNAR_MCP_TICKETS_TOKEN"] == "ragagt_de_ana"
    assert con_token.env["RAGNAR_MCP_TICKETS_AGENTE"] == "ana"
    assert "--mcp-config" in con_token.argv
    assert not any("ragagt" in parte for parte in con_token.argv)
    sin_token = adaptador.preparar(validar_run(_run(tickets_token=None)), "beto")
    assert "RAGNAR_MCP_TICKETS_TOKEN" not in sin_token.env
    assert "--mcp-config" not in sin_token.argv


def test_sin_url_de_tickets_no_se_escribe_ninguna_config(tmp_path):
    cfg = Config(url="wss://panel.ejemplo.app/otra/ruta", token="ragbrg_x")
    assert escribir_mcp_config(cfg, tmp_path) is None
    assert list(tmp_path.iterdir()) == []
