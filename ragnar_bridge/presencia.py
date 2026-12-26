"""Estado que el bridge en marcha deja en su carpeta (version, conexion, turnos) y
pedido de reinicio que lee de ahi. Sale cuando no queda nada en curso y quien lo
supervisa (systemd o la tarea de Windows) lo vuelve a levantar con el codigo nuevo."""

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Callable, Dict

from . import __version__, memoria

REVISAR_CADA = 1.0
LATIDO = 10.0
VIGENCIA = 40.0

_ESTADO = "estado-"
_PEDIDO = "reiniciar-"


class Presencia:
    def __init__(self, config: Path):
        self.config = config
        self.ruta = config.with_name(f"{_ESTADO}{config.stem}.json")
        self.pedido = config.with_name(f"{_PEDIDO}{config.stem}")
        self._arranque = f"{os.getpid()}-{time.time_ns()}"
        self._anotado: dict = {}

    def _anotar(self, conectado: bool, en_curso: int) -> None:
        estado = {
            "arranque": self._arranque,
            "version": __version__,
            "conectado": conectado,
            "en_curso": en_curso,
        }
        ahora = time.time()
        if estado == {k: self._anotado.get(k) for k in estado} and ahora - self._anotado["latido"] < LATIDO:
            return
        nuevo = {**estado, "latido": ahora}
        if _escribir(self.ruta, nuevo):
            self._anotado = nuevo

    async def hasta_reinicio(self, conectado: Callable[[], bool], en_curso: Callable[[], int]) -> None:
        _borrar(self.pedido)
        while True:
            cuantos = en_curso()
            self._anotar(conectado(), cuantos)
            if cuantos == 0 and self.pedido.exists():
                return
            await asyncio.sleep(REVISAR_CADA)

    def olvidar(self) -> None:
        _borrar(self.ruta)
        _borrar(self.pedido)


def _escribir(ruta: Path, estado: dict) -> bool:
    tmp = ruta.with_name(ruta.name + ".tmp")
    try:
        ruta.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(estado), encoding="utf-8")
        os.replace(tmp, ruta)
    except OSError:
        return False
    return True


def _borrar(ruta: Path) -> None:
    try:
        ruta.unlink()
    except OSError:
        pass


def en_marcha(carpeta: Path) -> Dict[str, dict]:
    vivos = {}
    for ruta in sorted(carpeta.glob(f"{_ESTADO}*.json")):
        estado = memoria.leer(ruta)
        latido = estado.get("latido")
        if isinstance(latido, (int, float)) and abs(time.time() - latido) < VIGENCIA:
            vivos[ruta.stem[len(_ESTADO):]] = estado
    return vivos


def pedir_reinicio(carpeta: Path, nombre: str) -> None:
    (carpeta / f"{_PEDIDO}{nombre}").touch()


def retirar_pedido(carpeta: Path, nombre: str) -> None:
    _borrar(carpeta / f"{_PEDIDO}{nombre}")
