"""Interfaz de un agente (CLI) del bridge: `Adaptador` arma el comando de cada turno,
como iniciar sesion desde la app (`RecetaLogin`) y como cerrarla (`receta_logout`), y
`Traductor` convierte su salida
al stream-json de Claude Code (`stream_event`/`assistant`/`user`/`result`), el unico
formato que Ragnar entiende. Un adaptador puede pedir que un turno cortado se repita
(`reintento`), y el traductor guarda lo que no mando para soltarlo si no se repite."""

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Pattern, Tuple

from ..config import Config
from ..protocolo import Turno

log = logging.getLogger("ragnar_bridge")


@dataclass
class Comando:
    argv: List[str]
    env: Dict[str, str]


@dataclass(frozen=True)
class RecetaLogin:
    argv: List[str]
    env: Dict[str, str]
    patron_url: Pattern
    pide_codigo: bool
    patron_codigo: Optional[Pattern] = None
    respuestas: Tuple[Tuple[str, str], ...] = ()
    sale_solo: bool = True


def patron(texto: str) -> Pattern:
    return re.compile(texto)


def ventana(minutos: int) -> str:
    if minutos == 10080:
        return "semana"
    if minutos % 60 == 0:
        return f"{minutos // 60}h"
    return f"{minutos}min"


def bloque_de_cuota(grupo: Optional[str], ventana_: str, usado: float, resetea: Optional[datetime]) -> dict:
    return {
        "grupo": grupo,
        "ventana": ventana_,
        "usado": max(0, min(100, round(usado))),
        "resetea": resetea.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if resetea else None,
    }


class Traductor:
    def evento(self, linea: dict) -> List[dict]:
        return [linea]

    def fin(self, codigo: Optional[int], stderr: str) -> List[dict]:
        return []

    def retenidos(self) -> List[dict]:
        return []


class Adaptador:
    nombre = ""

    def __init__(self, cfg: Config, estado_dir: Path):
        self.cfg = cfg
        self.estado_dir = estado_dir
        self._ultima_version: Optional[str] = None

    @property
    def cmd(self) -> List[str]:
        raise NotImplementedError

    def version(self) -> str:
        try:
            salida = subprocess.run(
                [*self.cmd, "--version"], capture_output=True, text=True, timeout=20
            )
            version = (salida.stdout or salida.stderr).strip()[:80]
            motivo = "no contesto nada"
        except (OSError, subprocess.SubprocessError) as error:
            version, motivo = "", f"{type(error).__name__}: {error}"
        if version:
            self._ultima_version = version
            return version
        log.warning("No se pudo leer la version de %s (%s).", self.nombre, motivo)
        return self._ultima_version or "no encontrado"

    def encontrado(self) -> bool:
        return shutil.which(self.cmd[0]) is not None

    def sesion_iniciada(self) -> Optional[bool]:
        return None

    def cuota(self, version: str) -> Optional[dict]:
        return None

    def medir_consumo(self, cada: float) -> Optional[dict]:
        return None

    def cuentas_reportadas(self) -> Optional[List[dict]]:
        return None

    def receta_login(self) -> Optional[RecetaLogin]:
        return None

    def receta_logout(self) -> Optional[Comando]:
        return None

    def preparar(self, turno: Turno, username: str) -> Comando:
        raise NotImplementedError

    def traductor(self, turno: Turno) -> Traductor:
        return Traductor()

    def reintento(self, turno: Turno, traductor: Traductor) -> Optional[Turno]:
        return None
