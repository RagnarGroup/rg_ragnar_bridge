import base64
import os
import socket
import struct
import sys
import threading

import pytest

from ragnar_bridge import ssh_agente
from ragnar_bridge.api import ErrorApi

BLOB = b"\x00\x00\x00\x0bssh-ed25519" + b"\x00\x00\x00\x20" + b"k" * 32
PUBLICA = "ssh-ed25519 " + base64.b64encode(BLOB).decode() + " ana@pc"


class ClienteFalso:
    def __init__(self, estados=("firmada",)):
        self.estados = list(estados)
        self.posts = []
        self.gets = []

    def get(self, ruta, params=None):
        self.gets.append(ruta)
        if ruta == "/vault/ssh/claves":
            return [{"entidad_id": 7, "nombre": "github", "publica": PUBLICA, "huella": "SHA256:x"}]
        estado = self.estados.pop(0)
        return {"id": 99, "estado": estado, "firma": base64.b64encode(b"FIRMA").decode() if estado == "firmada" else None}

    def post(self, ruta, cuerpo):
        self.posts.append((ruta, cuerpo))
        return {"id": 99, "estado": "pendiente", "firma": None}


def _agente(cliente):
    tiempo = [0.0]

    def dormir(segundos):
        tiempo[0] += segundos

    return ssh_agente.Agente(cliente, "vps-1", reloj=lambda: tiempo[0], dormir=dormir)


def _pedido_firma(blob=BLOB, datos=b"hola", flags=2):
    return bytes([ssh_agente.PEDIR_FIRMA]) + ssh_agente._string(blob) + ssh_agente._string(datos) + struct.pack(">I", flags)


def test_lista_las_identidades_del_vault():
    respuesta = _agente(ClienteFalso()).procesar(bytes([ssh_agente.PEDIR_IDENTIDADES]))
    assert respuesta[0] == ssh_agente.IDENTIDADES
    assert struct.unpack(">I", respuesta[1:5])[0] == 1
    blob, i = ssh_agente._leer_string(respuesta, 5)
    nombre, _ = ssh_agente._leer_string(respuesta, i)
    assert (blob, nombre) == (BLOB, b"github")


def test_pide_la_firma_y_espera_la_aprobacion():
    cliente = ClienteFalso(estados=["pendiente", "pendiente", "firmada"])
    respuesta = _agente(cliente).procesar(_pedido_firma(), proceso="git push → ssh git@github.com")
    assert respuesta == bytes([ssh_agente.FIRMA]) + ssh_agente._string(b"FIRMA")
    ruta, cuerpo = cliente.posts[0]
    assert ruta == "/vault/ssh/firmas"
    assert cuerpo == {
        "entidad_id": 7,
        "datos": base64.b64encode(b"hola").decode(),
        "flags": 2,
        "maquina": "vps-1",
        "proceso": "git push → ssh git@github.com",
    }
    assert cliente.gets.count("/vault/ssh/firmas/99") == 3


@pytest.mark.parametrize("estados", [["rechazada"], ["vencida"], ["pendiente"] * 500])
def test_falla_si_no_se_aprueba(estados):
    respuesta = _agente(ClienteFalso(estados=estados)).procesar(_pedido_firma())
    assert respuesta == bytes([ssh_agente.FALLA])


def test_falla_con_clave_ajena_mensaje_raro_o_error_de_api():
    agente = _agente(ClienteFalso())
    assert agente.procesar(_pedido_firma(blob=b"otra")) == bytes([ssh_agente.FALLA])
    assert agente.procesar(bytes([27, 1, 2])) == bytes([ssh_agente.FALLA])
    assert agente.procesar(bytes([ssh_agente.PEDIR_FIRMA, 0, 0])) == bytes([ssh_agente.FALLA])

    class ClienteRoto(ClienteFalso):
        def get(self, ruta, params=None):
            raise ErrorApi("401", 401)

    assert _agente(ClienteRoto()).procesar(bytes([ssh_agente.PEDIR_IDENTIDADES])) == bytes([ssh_agente.FALLA])


def test_describe_el_proceso_y_su_padre_si_es_ssh():
    lineas = {10: "ssh git@github.com git-receive-pack", 5: "git push origin main", 20: "python app.py"}
    padres = {10: 5, 20: 1}
    assert (
        ssh_agente.describir_proceso(10, lineas.__getitem__, padres.get)
        == "git push origin main → ssh git@github.com git-receive-pack"
    )
    assert ssh_agente.describir_proceso(20, lineas.__getitem__, padres.get) == "python app.py"

    def no_existe(pid):
        raise OSError("sin /proc")

    assert ssh_agente.describir_proceso(30, no_existe, padres.get) is None


@pytest.mark.skipif(os.name == "nt" or not hasattr(socket, "AF_UNIX"), reason="socket Unix")
def test_socket_unix_de_punta_a_punta(tmp_path):
    ruta = tmp_path / "a.sock"
    servidor = ssh_agente.crear_servidor(_agente(ClienteFalso()), ruta)
    hilo = threading.Thread(target=servidor.serve_forever, daemon=True)
    hilo.start()
    try:
        assert oct(os.stat(ruta).st_mode & 0o777) == "0o600"
        with pytest.raises(ValueError, match="Ya hay un agente"):
            ssh_agente.crear_servidor(_agente(ClienteFalso()), ruta)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cliente:
            cliente.connect(str(ruta))
            cliente.sendall(ssh_agente._string(bytes([ssh_agente.PEDIR_IDENTIDADES])))
            largo = struct.unpack(">I", cliente.recv(4))[0]
            cuerpo = b""
            while len(cuerpo) < largo:
                cuerpo += cliente.recv(largo - len(cuerpo))
        assert cuerpo[0] == ssh_agente.IDENTIDADES
    finally:
        servidor.shutdown()
        servidor.server_close()


@pytest.mark.skipif(os.name != "nt", reason="named pipe de Windows")
def test_named_pipe_no_admite_dos_agentes():
    import uuid

    nombre = r"\\.\pipe\ragnar-prueba-" + uuid.uuid4().hex[:8]
    servidor = ssh_agente.crear_servidor(_agente(ClienteFalso()), nombre)
    hilo = threading.Thread(target=servidor.serve_forever, daemon=True)
    hilo.start()
    try:
        with pytest.raises(ValueError, match="Ya hay un agente"):
            ssh_agente.crear_servidor(_agente(ClienteFalso()), nombre)
        with open(nombre, "r+b", buffering=0) as pipe:
            pipe.write(ssh_agente._string(bytes([ssh_agente.PEDIR_IDENTIDADES])))
            largo = struct.unpack(">I", pipe.read(4))[0]
            assert pipe.read(largo)[0] == ssh_agente.IDENTIDADES
    finally:
        servidor.shutdown()
        servidor.server_close()


def test_cli_crea_el_canal_antes_de_pedir_las_claves(monkeypatch, capsys):
    from ragnar_bridge import cli

    orden = []

    class Servidor:
        def serve_forever(self):
            orden.append("servir")

        def server_close(self):
            orden.append("cerrar")

    def crear(agente, ruta):
        orden.append("canal")
        return Servidor()

    claves_ok = [True]

    def claves(self):
        orden.append("claves")
        if not claves_ok[0]:
            raise ErrorApi("401 token invalido", 401)
        return {}

    monkeypatch.setenv("RAGNAR_AGENT_TOKEN", "ragagt_x")
    monkeypatch.setattr(ssh_agente, "crear_servidor", crear)
    monkeypatch.setattr(ssh_agente.Agente, "claves", claves)
    monkeypatch.setattr(sys, "argv", ["ragnar-bridge", "ssh-agent", "--socket", "agente.sock"])
    with pytest.raises(SystemExit) as salida:
        cli.main()
    assert salida.value.code == 0
    assert orden == ["canal", "claves", "servir", "cerrar"]

    orden.clear()
    claves_ok[0] = False
    with pytest.raises(SystemExit) as salida:
        cli.main()
    assert salida.value.code == 1
    assert orden == ["canal", "claves", "cerrar"]
    assert "401 token invalido" in capsys.readouterr().err
