"""Entornos del Vault de Ragnar en la terminal: busca un entorno por id o nombre,
baja sus variables ya resueltas y las imprime como `.env` o se las pasa a un
comando sin escribirlas a disco."""

import os
import re
import subprocess
from typing import Dict, Iterable, List, Sequence, Tuple

from .api import ClienteRagnar, ErrorApi

Variables = List[Tuple[str, str]]

_VALOR_SIMPLE = re.compile(r"^[A-Za-z0-9_./:@+,=-]*$")


def buscar_entorno(cliente: ClienteRagnar, referencia: str) -> int:
    referencia = referencia.strip()
    if referencia.isdigit():
        return int(referencia)
    candidatos = cliente.get("/vault/entidades", {"tipo": "entorno", "q": referencia}) or []
    exactos = [c for c in candidatos if c["nombre"].lower() == referencia.lower()]
    if not exactos:
        raise ErrorApi(f"No hay un entorno del Vault llamado «{referencia}» que puedas ver.")
    if len(exactos) > 1:
        ids = ", ".join(f"{c['id']} (empresa {c['empresa_id']})" for c in exactos)
        raise ErrorApi(f"Hay varios entornos llamados «{referencia}»: {ids}. Usá el id.")
    return exactos[0]["id"]


def resolver(cliente: ClienteRagnar, referencias: Iterable[str]) -> Variables:
    juntas: Dict[str, str] = {}
    for referencia in referencias:
        entorno_id = buscar_entorno(cliente, referencia)
        resuelto = cliente.get(f"/vault/entidades/{entorno_id}/entorno")
        for variable in resuelto["variables"]:
            juntas.pop(variable["nombre"], None)
            juntas[variable["nombre"]] = variable["valor"]
    return list(juntas.items())


def _comillas(valor: str) -> str:
    if _VALOR_SIMPLE.match(valor):
        return valor
    escapado = (
        valor.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escapado}"'


def a_dotenv(variables: Variables) -> str:
    return "".join(f"{nombre}={_comillas(valor)}\n" for nombre, valor in variables)


def ejecutar(variables: Variables, comando: Sequence[str], reemplazar: bool = os.name == "posix") -> int:
    if not comando:
        raise ValueError("Falta el comando a correr: ragnar-bridge exec --entorno X -- comando args")
    entorno = dict(os.environ)
    entorno.update(variables)
    if reemplazar:
        try:
            os.execvpe(comando[0], list(comando), entorno)
        except OSError as error:
            raise ValueError(f"No pude correr {comando[0]}: {error}") from None
    try:
        return subprocess.call(list(comando), env=entorno)
    except OSError as error:
        raise ValueError(f"No pude correr {comando[0]}: {error}") from None
