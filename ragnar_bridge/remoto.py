"""Actualizacion pedida desde la app (frame `update`). El bridge en marcha espera sus
turnos, instala la version nueva, deja una marca con el commit anterior y se reinicia.
Al arrancar con esa marca comprueba que conecta; si no, reinstala el anterior y se
vuelve a reiniciar. Avisa cada paso con `update_state {estado, version, mensaje}`:
esperando, instalando, reiniciando, listo o error."""

import asyncio
import logging
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional

from . import __version__, actualizar, memoria
from .actualizar import ErrorActualizar
from .presencia import en_marcha, pedir_reinicio

log = logging.getLogger("ragnar_bridge")

CADA = 0.5
FINALES = ("listo", "error")

Avisar = Callable[[dict], Awaitable[None]]


class ActualizacionRemota:
    def __init__(self, config: Path, avisar: Avisar, conectado: Callable[[], bool], en_curso: Callable[[], int]):
        self.carpeta = config.parent
        self.nombre = config.stem
        self.marca = config.with_name(f"actualizando-{config.stem}.json")
        self.avisar = avisar
        self.conectado = conectado
        self.en_curso = en_curso
        self._tarea: Optional[asyncio.Task] = None
        self._estado: Optional[dict] = None
        self._avisado = False

    async def _cambiar(self, estado: str, version: Optional[str] = None, mensaje: Optional[str] = None) -> None:
        self._estado = {"type": "update_state", "estado": estado, "version": version, "mensaje": mensaje}
        log.info("Actualización: %s %s %s", estado, version or "", mensaje or "")
        await self.repetir()

    async def al_conectar(self) -> None:
        if self._estado and not (self._avisado and self._estado["estado"] in FINALES):
            await self.repetir()

    async def repetir(self) -> None:
        self._avisado = False
        try:
            conectado = self.conectado()
            await self.avisar(self._estado)
            self._avisado = conectado
        except Exception:
            log.debug("No se pudo avisar el estado de la actualización.", exc_info=True)

    async def pedir(self) -> None:
        if self._tarea is not None and not self._tarea.done():
            if self._estado:
                await self.repetir()
            return
        self._tarea = asyncio.create_task(self._actualizar())

    async def cerrar(self) -> None:
        if self._tarea is not None:
            self._tarea.cancel()
            await asyncio.gather(self._tarea, return_exceptions=True)

    async def _actualizar(self) -> None:
        version = None
        try:
            version = await asyncio.to_thread(actualizar.ultima_version)
            if version == __version__:
                await self._cambiar("listo", version)
                return
            ocupados = self.en_curso()
            if ocupados:
                await self._cambiar("esperando", version, f"Espera a que termine lo que está en curso ({ocupados}).")
                await self._esperar_libre()
            await asyncio.to_thread(actualizar.esperar_libres, self.carpeta, en_marcha(self.carpeta), actualizar.ESPERA_TURNOS)
            await self._cambiar("instalando", version)
            nueva, commit = await asyncio.to_thread(actualizar.instalar_nueva, version)
            memoria.guardar(self.marca, {"version": nueva, "commit": commit})
            await self._cambiar("reiniciando", nueva)
            for nombre in {self.nombre, *en_marcha(self.carpeta)}:
                pedir_reinicio(self.carpeta, nombre)
        except ErrorActualizar as error:
            await self._cambiar("error", version, str(error))
        except Exception as error:
            log.exception("La actualización se rompió.")
            await self._cambiar("error", version, f"La actualización falló ({type(error).__name__}).")

    async def _esperar_libre(self) -> None:
        limite = time.monotonic() + actualizar.ESPERA_TURNOS
        while self.en_curso():
            if time.monotonic() > limite:
                raise ErrorActualizar(actualizar.sigue_ocupado(self.en_curso()))
            await asyncio.sleep(CADA)

    async def comprobar_arranque(self) -> None:
        marca = memoria.leer(self.marca)
        if not marca:
            return
        while not await self._conecta():
            if not marca.get("error") and await self.volver():
                pedir_reinicio(self.carpeta, self.nombre)
                return
        self._olvidar()
        if marca.get("error"):
            await self._cambiar("error", marca.get("version"), str(marca["error"]))
        else:
            await self._cambiar("listo", __version__)

    async def _conecta(self) -> bool:
        limite = time.monotonic() + actualizar.ESPERA_CONEXION
        while time.monotonic() < limite:
            if self.conectado():
                return True
            await asyncio.sleep(CADA)
        return False

    async def volver(self) -> bool:
        marca = memoria.leer(self.marca)
        commit = marca.get("commit")
        if not commit or marca.get("error"):
            return False
        log.warning("La %s no conectó: reinstalo la anterior (%s).", marca.get("version"), commit[:7])
        if not await asyncio.to_thread(actualizar.instalar, f"{actualizar.ORIGEN}@{commit}"):
            return False
        aviso = f"La {marca.get('version')} no pudo conectarse. Quedó instalada la anterior ({commit[:7]})."
        memoria.guardar(self.marca, {"version": marca.get("version"), "error": aviso})
        return True

    def _olvidar(self) -> None:
        try:
            self.marca.unlink()
        except OSError:
            pass
