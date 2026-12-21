"""Agente SSH con las claves del Vault de Ragnar: sirve el protocolo de ssh-agent
(listar identidades y firmar) en un socket Unix o, en Windows, en un named pipe.
Las claves publicas vienen de la API; cada firma la hace el servidor de Ragnar
despues de que el usuario la aprueba en la app, asi la clave privada nunca llega a
esta maquina. Informa el proceso que pide la firma (por ejemplo `git push` -> `ssh`).
"""

import base64
import logging
import os
import socket
import socketserver
import struct
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from .api import ClienteRagnar, ErrorApi
from .mcp_proxy import ppid_de_status

log = logging.getLogger("ragnar_bridge")

FALLA = 5
PEDIR_IDENTIDADES = 11
IDENTIDADES = 12
PEDIR_FIRMA = 13
FIRMA = 14
TOPE_MENSAJE = 256 * 1024
VIGENCIA_CLAVES = 30.0
ESPERA_APROBACION = 130.0
PAUSA_SONDEO = 1.0
_CLIENTES_SSH = ("ssh", "ssh-keygen", "scp", "sftp")


def _string(datos: bytes) -> bytes:
    return struct.pack(">I", len(datos)) + datos


def _leer_string(datos: bytes, i: int) -> Tuple[bytes, int]:
    if len(datos) < i + 4:
        raise ValueError("mensaje corto")
    largo = struct.unpack(">I", datos[i:i + 4])[0]
    fin = i + 4 + largo
    if len(datos) < fin:
        raise ValueError("mensaje corto")
    return datos[i + 4:fin], fin


PIPE_POR_DEFECTO = r"\\.\pipe\ragnar-ssh-agent"


def ruta_por_defecto():
    if os.name == "nt":
        return PIPE_POR_DEFECTO
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and os.path.isdir(runtime):
        return Path(runtime) / "ragnar-ssh-agent.sock"
    return Path.home() / ".ssh" / "ragnar-agent.sock"


class Agente:
    def __init__(
        self,
        cliente: ClienteRagnar,
        maquina: str,
        reloj: Callable[[], float] = time.monotonic,
        dormir: Callable[[float], None] = time.sleep,
    ):
        self.cliente = cliente
        self.maquina = maquina
        self._reloj = reloj
        self._dormir = dormir
        self._claves: Dict[bytes, Tuple[int, str]] = {}
        self._cargadas_at: Optional[float] = None
        self._lock = threading.Lock()

    def claves(self) -> Dict[bytes, Tuple[int, str]]:
        with self._lock:
            vencidas = self._cargadas_at is None or self._reloj() - self._cargadas_at >= VIGENCIA_CLAVES
            if vencidas:
                nuevas: Dict[bytes, Tuple[int, str]] = {}
                for clave in self.cliente.get("/vault/ssh/claves") or []:
                    partes = clave["publica"].split()
                    if len(partes) < 2:
                        continue
                    try:
                        blob = base64.b64decode(partes[1], validate=True)
                    except ValueError:
                        continue
                    nuevas[blob] = (clave["entidad_id"], clave["nombre"])
                self._claves = nuevas
                self._cargadas_at = self._reloj()
            return dict(self._claves)

    def procesar(self, mensaje: bytes, proceso: Optional[str] = None) -> bytes:
        if not mensaje:
            return bytes([FALLA])
        try:
            if mensaje[0] == PEDIR_IDENTIDADES:
                return self._identidades()
            if mensaje[0] == PEDIR_FIRMA:
                return self._firmar(mensaje[1:], proceso)
        except (ErrorApi, ValueError, KeyError, TypeError) as e:
            log.warning("Agente SSH: %s", e)
        return bytes([FALLA])

    def _identidades(self) -> bytes:
        claves = self.claves()
        cuerpo = struct.pack(">I", len(claves)) + b"".join(
            _string(blob) + _string(nombre.encode("utf-8")) for blob, (_, nombre) in claves.items()
        )
        return bytes([IDENTIDADES]) + cuerpo

    def _firmar(self, cuerpo: bytes, proceso: Optional[str]) -> bytes:
        blob, i = _leer_string(cuerpo, 0)
        datos, i = _leer_string(cuerpo, i)
        flags = struct.unpack(">I", cuerpo[i:i + 4])[0] if len(cuerpo) >= i + 4 else 0
        clave = self.claves().get(blob)
        if clave is None:
            return bytes([FALLA])
        entidad_id, nombre = clave
        respuesta = self.cliente.post(
            "/vault/ssh/firmas",
            {
                "entidad_id": entidad_id,
                "datos": base64.b64encode(datos).decode(),
                "flags": flags,
                "maquina": self.maquina,
                "proceso": proceso,
            },
        )
        if respuesta["estado"] == "pendiente":
            log.info("Firma con «%s» pedida: apruébala en la app de Ragnar.", nombre)
        inicio = self._reloj()
        while respuesta["estado"] in ("pendiente", "aprobada") and self._reloj() - inicio < ESPERA_APROBACION:
            self._dormir(PAUSA_SONDEO)
            respuesta = self.cliente.get(f"/vault/ssh/firmas/{respuesta['id']}")
        if respuesta["estado"] != "firmada" or not respuesta.get("firma"):
            log.info("Firma con «%s»: %s.", nombre, respuesta["estado"])
            return bytes([FALLA])
        return bytes([FIRMA]) + _string(base64.b64decode(respuesta["firma"]))


def _leer_cmdline(pid: int) -> str:
    crudo = Path(f"/proc/{pid}/cmdline").read_bytes()
    return crudo.replace(b"\0", b" ").decode("utf-8", "replace").strip()


def _ppid(pid: int) -> Optional[int]:
    return ppid_de_status(Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace"))


def _es_cliente_ssh(linea: str) -> bool:
    programa = os.path.basename(linea.split()[0].replace("\\", "/")).lower()
    if programa.endswith(".exe"):
        programa = programa[:-4]
    return programa in _CLIENTES_SSH


def describir_proceso(
    pid: int,
    leer: Callable[[int], str] = _leer_cmdline,
    padre: Callable[[int], Optional[int]] = _ppid,
) -> Optional[str]:
    try:
        propio = leer(pid)
    except (OSError, KeyError):
        return None
    if not propio:
        return None
    if _es_cliente_ssh(propio):
        try:
            ppid = padre(pid)
            anterior = leer(ppid) if ppid and ppid > 1 else ""
        except (OSError, KeyError):
            anterior = ""
        if anterior:
            return f"{anterior} → {propio}"[:300]
    return propio[:300]


def proceso_del_cliente(conexion: socket.socket) -> Optional[str]:
    try:
        credencial = conexion.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except (AttributeError, OSError):
        return None
    return describir_proceso(struct.unpack("3i", credencial)[0])


def atender(recibir: Callable[[int], Optional[bytes]], enviar: Callable[[bytes], None], agente: Agente, proceso: Optional[str]) -> None:
    while True:
        try:
            cabecera = recibir(4)
            if cabecera is None:
                return
            largo = struct.unpack(">I", cabecera)[0]
            if largo > TOPE_MENSAJE:
                return
            mensaje = recibir(largo)
            if mensaje is None:
                return
            enviar(_string(agente.procesar(mensaje, proceso)))
        except OSError:
            return


def _recibir_socket(conexion: socket.socket, cuanto: int) -> Optional[bytes]:
    partes = b""
    while len(partes) < cuanto:
        trozo = conexion.recv(cuanto - len(partes))
        if not trozo:
            return None
        partes += trozo
    return partes


class _Manejador(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        conexion = self.request
        atender(
            lambda cuanto: _recibir_socket(conexion, cuanto),
            conexion.sendall,
            self.server.agente,
            proceso_del_cliente(conexion),
        )


def _en_uso(ruta: Path) -> bool:
    prueba = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        prueba.connect(str(ruta))
        return True
    except OSError:
        return False
    finally:
        prueba.close()


def _crear_servidor_unix(agente: Agente, ruta: Path):
    class _Servidor(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

        def server_close(self) -> None:
            super().server_close()
            try:
                ruta.unlink()
            except OSError:
                pass

    ruta.parent.mkdir(parents=True, exist_ok=True)
    if ruta.exists():
        if _en_uso(ruta):
            raise ValueError(f"Ya hay un agente escuchando en {ruta}.")
        ruta.unlink()
    anterior = os.umask(0o177)
    try:
        servidor = _Servidor(str(ruta), _Manejador)
    finally:
        os.umask(anterior)
    os.chmod(ruta, 0o600)
    servidor.agente = agente
    return servidor


def crear_servidor(agente: Agente, ruta):
    if os.name == "nt":
        from .ssh_agente_windows import ServidorPipe

        return ServidorPipe(agente, str(ruta))
    if not hasattr(socketserver, "UnixStreamServer"):
        raise ValueError("Esta plataforma no tiene sockets Unix.")
    return _crear_servidor_unix(agente, Path(ruta))


def servir(agente: Agente, ruta) -> None:
    servidor = crear_servidor(agente, ruta)
    try:
        servidor.serve_forever()
    finally:
        servidor.server_close()
