"""La version de un CLI: si una consulta suelta falla, se informa la ultima conocida y
el motivo queda en el log."""

import logging
import subprocess
from types import SimpleNamespace

from ragnar_bridge.agents import base
from ragnar_bridge.agents.base import Adaptador


class _Cli(Adaptador):
    nombre = "claude"
    cmd = ["claude"]


def _respuestas(monkeypatch, *pasos):
    cola = list(pasos)

    def run(argv, **kw):
        paso = cola.pop(0)
        if isinstance(paso, Exception):
            raise paso
        return SimpleNamespace(stdout=paso, stderr="")

    monkeypatch.setattr(base.subprocess, "run", run)


def test_un_fallo_aislado_conserva_la_ultima_version_y_deja_el_motivo(monkeypatch, tmp_path, caplog):
    _respuestas(monkeypatch, "2.1.312 (Claude Code)", subprocess.TimeoutExpired("claude", 20), "2.1.313 (Claude Code)")
    cli = _Cli(None, tmp_path)
    assert cli.version() == "2.1.312 (Claude Code)"
    with caplog.at_level(logging.WARNING, logger="ragnar_bridge"):
        assert cli.version() == "2.1.312 (Claude Code)"
    assert "claude" in caplog.text and "TimeoutExpired" in caplog.text
    assert cli.version() == "2.1.313 (Claude Code)"


def test_una_salida_vacia_tambien_conserva_la_ultima_version(monkeypatch, tmp_path):
    _respuestas(monkeypatch, "2.1.312 (Claude Code)", "")
    cli = _Cli(None, tmp_path)
    cli.version()
    assert cli.version() == "2.1.312 (Claude Code)"


def test_sin_version_previa_se_informa_no_encontrado(monkeypatch, tmp_path):
    _respuestas(monkeypatch, OSError("no esta"))
    assert _Cli(None, tmp_path).version() == "no encontrado"
