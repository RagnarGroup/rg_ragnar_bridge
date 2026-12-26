"""Actualiza el bridge de esta maquina: espera a que no haya turnos, instala la
ultima version, le pide que se reinicie y comprueba que volvio conectado. Si la
version nueva no carga o no conecta, deja instalada la anterior."""

import json
import re
import subprocess
import sys
import time
from importlib import metadata
from pathlib import Path
from typing import Dict, Optional, Tuple
from urllib.request import urlopen

from . import __version__
from .presencia import en_marcha, pedir_reinicio, retirar_pedido

ORIGEN = "git+https://github.com/RagnarGroup/rg_ragnar_bridge"
URL_VERSION = "https://raw.githubusercontent.com/RagnarGroup/rg_ragnar_bridge/main/pyproject.toml"

PAQUETES = Path(__file__).resolve().parents[1]

ESPERA_TURNOS = 30 * 60.0
ESPERA_CONEXION = 120.0
CADA = 1.0
LECTURAS_AUSENTE = 3


class ErrorActualizar(Exception):
    pass


def ultima_version() -> str:
    try:
        with urlopen(URL_VERSION, timeout=20) as respuesta:
            texto = respuesta.read().decode("utf-8")
    except (OSError, ValueError) as e:
        raise ErrorActualizar(f"no pude consultar la última versión: {e}")
    hallada = re.search(r'^version = "([^"]+)"', texto, re.M)
    if not hallada:
        raise ErrorActualizar("no pude leer la última versión publicada.")
    return hallada.group(1)


def commit_instalado() -> Optional[str]:
    try:
        instalado = next(iter(metadata.distributions(name="ragnar-bridge", path=[str(PAQUETES)])))
        origen = json.loads(instalado.read_text("direct_url.json") or "{}")
    except (StopIteration, ValueError):
        return None
    return (origen.get("vcs_info") or {}).get("commit_id")


def instalar(origen: str, repetir: bool = False) -> bool:
    modo = ["--force-reinstall", "--no-deps"] if repetir else ["--upgrade"]
    comando = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *modo, origen]
    return subprocess.run(comando, stdin=subprocess.DEVNULL).returncode == 0


def version_en_disco() -> Optional[str]:
    comprobar = "import ragnar_bridge.cli; print(ragnar_bridge.__version__)"
    salida = subprocess.run([sys.executable, "-I", "-c", comprobar], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return salida.stdout.strip() if salida.returncode == 0 else None


def _describir(nombre: str, estado: dict) -> str:
    conexion = "conectado" if estado.get("conectado") else "sin conexión"
    return f"  {nombre}: {estado.get('version')}, {conexion}, {estado.get('en_curso')} en curso"


def sigue_ocupado(en_curso: int) -> str:
    return f"sigue habiendo {en_curso} en curso; no se cambió nada. Vuelve a intentarlo más tarde."


def esperar_libres(carpeta: Path, nombres: Dict[str, dict], espera: float) -> None:
    limite = time.monotonic() + espera
    avisado = False
    while True:
        vivos = en_marcha(carpeta)
        en_curso = sum(vivos[n]["en_curso"] for n in nombres if n in vivos)
        if en_curso == 0:
            return
        if time.monotonic() > limite:
            raise ErrorActualizar(sigue_ocupado(en_curso))
        if not avisado:
            print(f"Esperando a que termine lo que está en curso ({en_curso})…", flush=True)
            avisado = True
        time.sleep(CADA)


def _reiniciar(carpeta: Path, nombre: str, anterior: dict, version: str, espera: float) -> bool:
    pedir_reinicio(carpeta, nombre)
    limite = time.monotonic() + espera
    salio = False
    ausente = 0
    while time.monotonic() < limite:
        estado = en_marcha(carpeta).get(nombre)
        ausente = 0 if estado else ausente + 1
        if ausente >= LECTURAS_AUSENTE or (estado and estado["arranque"] != anterior["arranque"]):
            if not salio:
                salio = True
                limite = time.monotonic() + ESPERA_CONEXION
            if estado and estado["version"] == version and estado["conectado"]:
                return True
        time.sleep(CADA)
    retirar_pedido(carpeta, nombre)
    if not salio:
        raise ErrorActualizar(f"{nombre} no se reinició porque siguió ocupado. La {version} queda instalada: vuelve a correr el comando.")
    return False


def _volver(commit: Optional[str]) -> str:
    if version_en_disco() == __version__:
        return f"Sigue instalada la {__version__}."
    if not commit:
        return "No sé qué versión había antes: reinstala el bridge a mano."
    if not instalar(f"{ORIGEN}@{commit}"):
        return f"Tampoco pude reinstalar la anterior ({commit[:7]}): reinstala el bridge a mano."
    return f"Quedó instalada la anterior ({commit[:7]})."


def instalar_nueva(ultima: str) -> Tuple[str, Optional[str]]:
    commit = commit_instalado()
    nueva = version_en_disco() if instalar(ORIGEN, repetir=__version__ == ultima) else None
    if nueva is None:
        raise ErrorActualizar(f"la versión nueva no se instaló bien; el bridge en marcha no se tocó. {_volver(commit)}")
    return nueva, commit


def actualizar(carpeta: Path, comprobar: bool = False, forzar: bool = False, espera: float = ESPERA_TURNOS) -> int:
    ultima = ultima_version()
    vivos = en_marcha(carpeta)
    print(f"Instalada: {__version__}. Última: {ultima}.")
    for nombre, estado in vivos.items():
        print(_describir(nombre, estado))
    al_dia = __version__ == ultima and all(e["version"] == ultima for e in vivos.values())
    if comprobar:
        print("Al día." if al_dia else "Atrasado: corre `ragnar-bridge actualizar`.")
        return 0 if al_dia else 1
    if al_dia and not forzar:
        print("Ya está al día.")
        return 0

    esperar_libres(carpeta, vivos, espera)
    commit: Optional[str] = None
    nueva = __version__
    instalo = __version__ != ultima or forzar
    if instalo:
        print(f"Instalando la {ultima}…", flush=True)
        nueva, commit = instalar_nueva(ultima)

    if not vivos:
        print(
            f"Instalada la {nueva}, pero no hay un bridge en marcha que sepa reiniciarse solo "
            "(está detenido o es anterior a la 0.31.0). Inícialo o reinícialo una vez a mano, sin turnos en curso.",
            file=sys.stderr,
        )
        return 1

    fallidos = []
    for nombre, estado in vivos.items():
        print(f"Reiniciando {nombre}…", flush=True)
        if _reiniciar(carpeta, nombre, estado, nueva, espera):
            print(f"  {nombre}: conectado con la {nueva}.")
        else:
            fallidos.append(nombre)
    if not fallidos:
        return 0
    aviso = f"{', '.join(fallidos)} no volvió a conectarse con la {nueva}."
    if not instalo:
        raise ErrorActualizar(f"{aviso} Revisa el log del servicio.")
    aviso = f"{aviso} {_volver(commit)}"
    for nombre in en_marcha(carpeta):
        pedir_reinicio(carpeta, nombre)
    raise ErrorActualizar(f"{aviso} Revisa el log del servicio.")
