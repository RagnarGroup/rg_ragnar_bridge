import sys

import pytest

from ragnar_bridge import cli, entornos
from ragnar_bridge.api import ErrorApi


class ClienteFalso:
    def __init__(self, entidades, resueltos):
        self.entidades = entidades
        self.resueltos = resueltos
        self.pedidos = []

    def get(self, ruta, params=None):
        self.pedidos.append((ruta, params))
        if ruta == "/vault/entidades":
            return [e for e in self.entidades if params["q"].lower() in e["nombre"].lower()]
        entorno_id = int(ruta.split("/")[3])
        if entorno_id not in self.resueltos:
            raise ErrorApi(f"GET {ruta}: 404 no existe", 404)
        return {"entidad_id": entorno_id, "nombre": "x", "variables": self.resueltos[entorno_id]}


def _cliente():
    return ClienteFalso(
        entidades=[
            {"id": 7, "nombre": "back prod", "empresa_id": 1},
            {"id": 8, "nombre": "back prod local", "empresa_id": 1},
            {"id": 9, "nombre": "dup", "empresa_id": 1},
            {"id": 10, "nombre": "DUP", "empresa_id": 2},
        ],
        resueltos={
            7: [{"nombre": "DB_URL", "valor": "postgres://u:p@h/db"}, {"nombre": "DEBUG", "valor": "0"}],
            8: [{"nombre": "DEBUG", "valor": "1"}],
        },
    )


def test_busca_por_id_o_nombre_exacto():
    cliente = _cliente()
    assert entornos.buscar_entorno(cliente, "42") == 42
    assert entornos.buscar_entorno(cliente, "Back Prod") == 7
    assert cliente.pedidos[-1] == ("/vault/entidades", {"tipo": "entorno", "q": "Back Prod"})
    with pytest.raises(ErrorApi, match="No hay un entorno"):
        entornos.buscar_entorno(cliente, "otro")
    with pytest.raises(ErrorApi, match="9 \\(empresa 1\\), 10 \\(empresa 2\\)"):
        entornos.buscar_entorno(cliente, "dup")


def test_resolver_varios_el_ultimo_pisa():
    variables = entornos.resolver(_cliente(), ["back prod", "8"])
    assert variables == [("DB_URL", "postgres://u:p@h/db"), ("DEBUG", "1")]


def test_dotenv_escapa_lo_que_no_es_simple():
    texto = entornos.a_dotenv([
        ("A", "simple-1.0"),
        ("B", 'con "comillas" y $HOME'),
        ("C", "dos\nlineas"),
        ("D", ""),
    ])
    assert texto == 'A=simple-1.0\nB="con \\"comillas\\" y \\$HOME"\nC="dos\\nlineas"\nD=\n'


def test_ejecutar_pasa_las_variables_al_comando(capfd):
    codigo = entornos.ejecutar(
        [("RAGNAR_PRUEBA", "hola mundo")],
        [sys.executable, "-c", "import os,sys; print(os.environ['RAGNAR_PRUEBA']); sys.exit(3)"],
        reemplazar=False,
    )
    assert codigo == 3
    assert capfd.readouterr().out.strip() == "hola mundo"
    with pytest.raises(ValueError, match="Falta el comando"):
        entornos.ejecutar([], [], reemplazar=False)
    with pytest.raises(ValueError, match="No pude correr"):
        entornos.ejecutar([], ["no-existe-este-comando-ragnar"], reemplazar=False)


def test_cli_env_y_exec(monkeypatch, capsys):
    cliente = _cliente()
    monkeypatch.setenv("RAGNAR_AGENT_TOKEN", "ragagt_x")
    monkeypatch.setattr(cli, "ClienteRagnar", lambda base, token, agente: cliente)
    llamados = []
    monkeypatch.setattr(entornos, "ejecutar", lambda variables, comando: llamados.append((variables, comando)) or 5)

    monkeypatch.setattr(sys, "argv", ["ragnar-bridge", "env", "back prod"])
    with pytest.raises(SystemExit) as salida:
        cli.main()
    assert salida.value.code == 0
    assert capsys.readouterr().out == "DB_URL=postgres://u:p@h/db\nDEBUG=0\n"

    monkeypatch.setattr(sys, "argv", ["ragnar-bridge", "exec", "--entorno", "7", "--", "npm", "run", "dev"])
    with pytest.raises(SystemExit) as salida:
        cli.main()
    assert salida.value.code == 5
    assert llamados == [([("DB_URL", "postgres://u:p@h/db"), ("DEBUG", "0")], ["npm", "run", "dev"])]

    monkeypatch.setattr(sys, "argv", ["ragnar-bridge", "env", "otro"])
    with pytest.raises(SystemExit) as salida:
        cli.main()
    assert salida.value.code == 1
    assert "No hay un entorno" in capsys.readouterr().err
