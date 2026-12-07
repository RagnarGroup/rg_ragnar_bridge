import base64
import os
import shutil
import socket
import subprocess
import sys
import threading
import uuid

import pytest

from ragnar_bridge import ssh_agente

cryptography = pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ed25519  # noqa: E402
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat  # noqa: E402

_OPENSSH_WINDOWS = r"C:\Windows\System32\OpenSSH"


def _herramienta(nombre):
    if os.name == "nt":
        ruta = os.path.join(_OPENSSH_WINDOWS, nombre + ".exe")
        return ruta if os.path.isfile(ruta) else None
    return shutil.which(nombre)


class ClienteQueFirma:
    def __init__(self):
        self.clave = ed25519.Ed25519PrivateKey.generate()
        self.publica = self.clave.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
        self.firmas = []

    def get(self, ruta, params=None):
        return [{"entidad_id": 1, "nombre": "github", "publica": self.publica, "huella": ""}]

    def post(self, ruta, cuerpo):
        datos = base64.b64decode(cuerpo["datos"])
        self.firmas.append(cuerpo)
        blob = ssh_agente._string(b"ssh-ed25519") + ssh_agente._string(self.clave.sign(datos))
        return {"id": 1, "estado": "firmada", "firma": base64.b64encode(blob).decode()}


def _ruta(tmp_path):
    if os.name == "nt":
        return r"\\.\pipe\ragnar-prueba-" + uuid.uuid4().hex[:8]
    return str(tmp_path / "a.sock")


@pytest.mark.skipif(_herramienta("ssh-keygen") is None or _herramienta("ssh-add") is None, reason="sin OpenSSH")
@pytest.mark.skipif(os.name != "nt" and not hasattr(socket, "AF_UNIX"), reason="sin socket Unix")
def test_openssh_lista_y_firma_con_el_agente(tmp_path):
    cliente = ClienteQueFirma()
    ruta = _ruta(tmp_path)
    servidor = ssh_agente.crear_servidor(ssh_agente.Agente(cliente, "pc"), ruta)
    hilo = threading.Thread(target=servidor.serve_forever, daemon=True)
    hilo.start()
    entorno = {**os.environ, "SSH_AUTH_SOCK": ruta}
    try:
        listadas = subprocess.run(
            [_herramienta("ssh-add"), "-L"], env=entorno, capture_output=True, text=True, timeout=30
        )
        assert listadas.returncode == 0, listadas.stderr
        assert listadas.stdout.split()[:2] == cliente.publica.split()[:2]
        assert listadas.stdout.split()[2] == "github"

        publica = tmp_path / "clave.pub"
        publica.write_text(cliente.publica + "\n")
        mensaje = tmp_path / "mensaje.txt"
        mensaje.write_text("hola ragnar\n")
        firmado = subprocess.run(
            [_herramienta("ssh-keygen"), "-Y", "sign", "-n", "git", "-f", str(publica), str(mensaje)],
            env=entorno, capture_output=True, text=True, timeout=30,
        )
        assert firmado.returncode == 0, firmado.stderr
        with open(mensaje, "rb") as entrada:
            verificado = subprocess.run(
                [_herramienta("ssh-keygen"), "-Y", "check-novalidate", "-n", "git", "-s", str(mensaje) + ".sig"],
                stdin=entrada, capture_output=True, text=True, timeout=30,
            )
        assert verificado.returncode == 0, verificado.stdout + verificado.stderr
        assert len(cliente.firmas) == 1 and cliente.firmas[0]["maquina"] == "pc"
        if sys.platform.startswith("linux") or os.name == "nt":
            assert "ssh-keygen" in (cliente.firmas[0]["proceso"] or "")
    finally:
        servidor.shutdown()
        servidor.server_close()
