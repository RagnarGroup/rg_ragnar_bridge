import base64
import os
import sys
from pathlib import Path

import pytest

from ragnar_bridge import cli, secretos
from ragnar_bridge.api import ErrorApi

TOKEN_GITHUB = "gh" + "p_" + "a1B2c3D4" * 5
TOKEN_ANTHROPIC = "sk-" + "ant-" + "api03-" + "Xy9" * 10
TOKEN_AWS = "AK" + "IA" + "ABCDEFGH12345678"


def _clave_openssh(cifrado: bytes) -> str:
    datos = b"openssh-key-v1\x00" + len(cifrado).to_bytes(4, "big") + cifrado + b"\x00" * 40
    cuerpo = base64.b64encode(datos).decode()
    lineas = [cuerpo[i:i + 70] for i in range(0, len(cuerpo), 70)]
    return "-----BEGIN OPENSSH PRIVATE KEY-----\n" + "\n".join(lineas) + "\n-----END OPENSSH PRIVATE KEY-----\n"


@pytest.fixture
def arbol(tmp_path):
    proyecto = tmp_path / "proyecto"
    proyecto.mkdir()
    (proyecto / ".env").write_text(
        "# comentario\nexport DB_PASSWORD='s3creta'\nAPI_KEY=\"abc123456789\"\nDEBUG=1\nVACIO=\nTOKEN=changeme\n",
        encoding="utf-8",
    )
    (proyecto / ".env.example").write_text("DB_PASSWORD=poner-aca\n", encoding="utf-8")
    otro = tmp_path / "otro"
    otro.mkdir()
    (otro / ".env").write_text("DEBUG=1\nPORT=8000\n", encoding="utf-8")
    (proyecto / "config.yml").write_text(
        f"nombre: x\n\ntoken: {TOKEN_GITHUB}\nrepetido: {TOKEN_GITHUB}\nclaude: {TOKEN_ANTHROPIC}\naws: {TOKEN_AWS}\n",
        encoding="utf-8",
    )
    (proyecto / "binario.bin").write_bytes(b"\x00\x01" + TOKEN_GITHUB.encode())
    (proyecto / "grande.txt").write_text("x" * (secretos.TOPE_ARCHIVO + 1) + TOKEN_GITHUB, encoding="utf-8")
    modulos = proyecto / "node_modules" / "pkg"
    modulos.mkdir(parents=True)
    (modulos / ".env").write_text("SECRET_KEY=no-deberia-verse\n", encoding="utf-8")
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "id_ed25519").write_text(_clave_openssh(b"none"), encoding="utf-8")
    (ssh / "id_ed25519.pub").write_text("ssh-ed25519 AAAAC3Nz ana@pc\n", encoding="utf-8")
    (ssh / "id_cifrada").write_text(_clave_openssh(b"aes256-ctr"), encoding="utf-8")
    if os.name != "nt":
        os.chmod(ssh / "id_ed25519", 0o644)
        os.chmod(ssh / "id_cifrada", 0o600)
    return tmp_path


def test_encuentra_env_claves_y_tokens_sin_mostrar_valores(arbol):
    hallazgos, revisados = secretos.buscar([arbol])
    assert revisados >= 8
    por_ruta = {(h.tipo, h.ruta.relative_to(arbol).as_posix(), h.servicio) for h in hallazgos}
    assert por_ruta == {
        ("env", "proyecto/.env", None),
        ("clave_ssh", ".ssh/id_ed25519", None),
        ("clave_ssh", ".ssh/id_cifrada", None),
        ("token", "proyecto/config.yml", "GitHub"),
        ("token", "proyecto/config.yml", "Anthropic"),
        ("token", "proyecto/config.yml", "AWS"),
    }
    env = next(h for h in hallazgos if h.tipo == "env")
    assert env.detalle == "5 variables, 2 con pinta de secreto: DB_PASSWORD, API_KEY"
    assert ("DB_PASSWORD", "s3creta") in env.variables
    sin = next(h for h in hallazgos if h.ruta.name == "id_ed25519")
    assert sin.detalle.startswith("OPENSSH, sin passphrase")
    assert sin.publica == "ssh-ed25519 AAAAC3Nz ana@pc"
    if os.name != "nt":
        assert sin.detalle.endswith("permisos 644")
    con = next(h for h in hallazgos if h.ruta.name == "id_cifrada")
    assert con.detalle == "OPENSSH, con passphrase"
    github = next(h for h in hallazgos if h.servicio == "GitHub")
    assert github.linea == 3 and github.valor == TOKEN_GITHUB
    for hallazgo in hallazgos:
        texto = hallazgo.describir(arbol)
        for secreto in (TOKEN_GITHUB, TOKEN_ANTHROPIC, TOKEN_AWS, "s3creta", "abc123456789"):
            assert secreto not in texto
    assert github.describir(arbol).startswith("[token GitHub] ~" + os.sep + os.path.join("proyecto", "config.yml") + ":3 — ghp_…")


def test_carpetas_ocultas_y_tope(arbol):
    herramienta = arbol / ".herramienta" / "logs"
    herramienta.mkdir(parents=True)
    (herramienta / "log.txt").write_text(f"token={TOKEN_GITHUB}\n", encoding="utf-8")
    (arbol / "proyecto" / "package-lock.json").write_text(f'"{TOKEN_GITHUB}"', encoding="utf-8")
    por_defecto, _ = secretos.buscar([arbol])
    assert not any(".herramienta" in str(h.ruta) or "package-lock" in str(h.ruta) for h in por_defecto)
    todas, _ = secretos.buscar([arbol], ocultas=True)
    assert any(".herramienta" in str(h.ruta) for h in todas)
    _, revisados = secretos.buscar([arbol], tope=3)
    assert revisados == 3


def test_leer_env_y_nombres_de_ejemplo():
    assert secretos.leer_env("export A='1 2'\nB=\"x\" \nC=v # nota\n#D=4\nE.F=5\n") == [
        ("A", "1 2"), ("B", "x"), ("C", "v"), ("E.F", "5"),
    ]
    assert secretos.es_env(".env") and secretos.es_env(".env.production")
    assert not secretos.es_env(".env.example") and not secretos.es_env("env") and not secretos.es_env(".envrc")


def test_cuerpos_para_el_vault(arbol):
    hallazgos, _ = secretos.buscar([arbol])
    por_tipo = {}
    for hallazgo in hallazgos:
        por_tipo.setdefault(hallazgo.tipo, hallazgo)
    env = secretos.cuerpo_para_vault(por_tipo["env"], 3)
    assert env["empresa_id"] == 3 and env["visibilidad"] == "privado" and env["carpeta"] == "Importado"
    assert env["nombre"] == "proyecto/.env" and env["datos"]["tipo"] == "entorno"
    assert {"nombre": "DB_PASSWORD", "valor": "s3creta"} in env["datos"]["variables"]
    clave = secretos.cuerpo_para_vault(por_tipo["clave_ssh"], 3)
    assert clave["datos"]["tipo"] == "clave_ssh"
    assert clave["datos"]["privada"].startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    assert clave["datos"]["privada"].endswith("-----END OPENSSH PRIVATE KEY-----\n")
    token = secretos.cuerpo_para_vault(por_tipo["token"], 3)
    assert token["datos"]["tipo"] == "token" and token["datos"]["token"] == por_tipo["token"].valor


class ClienteFalso:
    def __init__(self, fallar_en=None):
        self.posts = []
        self.fallar_en = fallar_en

    def get(self, ruta, params=None):
        return [{"id": 3, "nombre": "USO PERSONAL", "slug": "uso-personal"}]

    def post(self, ruta, cuerpo):
        self.posts.append(cuerpo)
        if self.fallar_en and self.fallar_en in cuerpo["nombre"]:
            raise ErrorApi(f"POST {ruta}: 422 " + str(cuerpo), 422)
        return {"id": 100 + len(self.posts), "tipo": cuerpo["datos"]["tipo"]}


def _correr(monkeypatch, argv, cliente):
    monkeypatch.setenv("RAGNAR_AGENT_TOKEN", "ragagt_x")
    monkeypatch.setattr(cli, "ClienteRagnar", lambda base, token, agente: cliente)
    monkeypatch.setattr(sys, "argv", ["ragnar-bridge", "secretos", *argv])
    with pytest.raises(SystemExit) as salida:
        cli.main()
    return salida.value.code


def test_cli_lista_e_importa_sin_filtrar_valores(arbol, monkeypatch, capsys):
    assert _correr(monkeypatch, [str(arbol)], ClienteFalso()) == 0
    salida = capsys.readouterr()
    assert "6 hallazgos" in salida.out and "--importar --empresa" in salida.out
    assert TOKEN_GITHUB not in salida.out + salida.err

    cliente = ClienteFalso(fallar_en="id_cifrada")
    assert _correr(monkeypatch, [str(arbol), "--importar", "--si", "--empresa", "uso-personal"], cliente) == 0
    salida = capsys.readouterr()
    assert len(cliente.posts) == 6 and {p["empresa_id"] for p in cliente.posts} == {3}
    assert "5 importados" in salida.out
    assert "HTTP 422" in salida.err
    for secreto in (TOKEN_GITHUB, TOKEN_ANTHROPIC, "s3creta", "OPENSSH PRIVATE KEY"):
        assert secreto not in salida.out + salida.err

    assert _correr(monkeypatch, [str(arbol), "--importar", "--si"], ClienteFalso()) == 2
    assert _correr(monkeypatch, [str(arbol), "--importar", "--si", "--empresa", "nada"], ClienteFalso()) == 1
    assert "uso-personal" in capsys.readouterr().err


def test_cli_sin_hallazgos(tmp_path, monkeypatch, capsys):
    (tmp_path / "a.txt").write_text("nada por aca\n", encoding="utf-8")
    assert _correr(monkeypatch, [str(tmp_path), "--importar"], ClienteFalso()) == 0
    assert "0 hallazgos en 1 archivos revisados." in capsys.readouterr().out


def test_las_claves_de_firebase_no_cuentan(tmp_path):
    clave = "AI" + "za" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q"
    (tmp_path / "google-services.json").write_text(f'{{"current_key": "{clave}"}}\n', encoding="utf-8")
    (tmp_path / "otro.py").write_text(f'CLAVE = "{clave}"\n', encoding="utf-8")
    hallazgos, _ = secretos.buscar([tmp_path])
    assert [(h.ruta.name, h.servicio) for h in hallazgos] == [("otro.py", "Google")]
