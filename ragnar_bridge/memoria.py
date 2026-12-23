"""Archivos JSON pequeños que el bridge deja en su carpeta de estado para recordar
datos entre reinicios. Uno ausente o dañado se lee como vacio."""

import json
import logging
import os
from pathlib import Path

log = logging.getLogger("ragnar_bridge")


def leer(ruta: Path) -> dict:
    try:
        datos = json.loads(ruta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return datos if isinstance(datos, dict) else {}


def guardar(ruta: Path, datos: dict) -> None:
    tmp = ruta.with_name(ruta.name + f".tmp-{os.getpid()}")
    try:
        ruta.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(datos, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, ruta)
    except OSError:
        log.warning("No se pudo guardar %s.", ruta, exc_info=True)
