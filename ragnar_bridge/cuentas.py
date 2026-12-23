"""Cuentas de Claude Code del bridge: cada una es un CLAUDE_CONFIG_DIR con su propio
login. Elige la pedida si esta disponible o la de mas cuota libre, recuerda en disco la ultima cuota y cuales estan
agotadas hasta su reinicio, y cuales perdieron el login, y copia el transcript de una
sesion a la cuenta que la va a continuar."""

import os
import re
import shutil
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from . import memoria

ESPERA_SIN_REINICIO = 15 * 60
CUOTA_DESCONOCIDA = 50

_PATRON_NO_ALFANUMERICO = re.compile(r"[^a-zA-Z0-9]")
_CARPETA_POR_DEFECTO = "~/.claude"


def descubrir(home: Optional[Path] = None) -> List[str]:
    home = home or Path.home()
    try:
        candidatas = [p for p in home.iterdir() if p.is_dir() and p.name.startswith(".claude-")]
    except OSError:
        return []
    con_login = [p for p in candidatas if (p / ".credentials.json").is_file()]
    return [str(p) for p in sorted(con_login, key=lambda p: _orden_natural(p.name))]


def _orden_natural(nombre: str) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", nombre)]


def resolver(pedidas, config_dir: str, home: Optional[Path] = None) -> List[str]:
    if pedidas == "auto":
        dirs = descubrir(home)
    elif isinstance(pedidas, list) and pedidas:
        dirs = [os.path.abspath(os.path.expanduser(d)) for d in pedidas]
    else:
        dirs = []
    unicas: List[str] = []
    for d in dirs:
        if d not in unicas:
            unicas.append(d)
    return unicas or [os.path.abspath(os.path.expanduser(config_dir))]


def etiqueta(config_dir: str) -> str:
    nombre = Path(config_dir).name
    if nombre == ".claude":
        return "principal"
    return nombre[len(".claude-"):] if nombre.startswith(".claude-") else nombre


def es_carpeta_por_defecto(config_dir: str) -> bool:
    return os.path.abspath(config_dir) == os.path.abspath(os.path.expanduser(_CARPETA_POR_DEFECTO))


def carpeta_de_proyecto(config_dir: str, cwd: str) -> Path:
    return Path(config_dir) / "projects" / _PATRON_NO_ALFANUMERICO.sub("-", cwd)


def transcript(config_dir: str, cwd: str, session_id: str) -> Path:
    return carpeta_de_proyecto(config_dir, cwd) / f"{session_id}.jsonl"


def traer_sesion(dirs: Iterable[str], destino: str, cwd: str, session_id: str) -> bool:
    copias = []
    for d in dirs:
        ruta = transcript(d, cwd, session_id)
        try:
            copias.append((ruta.stat().st_mtime, d, ruta))
        except OSError:
            continue
    if not copias:
        return False
    _, origen, ruta_origen = max(copias, key=lambda c: (c[0], c[1] == destino))
    if origen == destino:
        return False
    ruta_destino = transcript(destino, cwd, session_id)
    ruta_destino.parent.mkdir(parents=True, exist_ok=True)
    tmp = ruta_destino.with_name(ruta_destino.name + f".tmp-{os.getpid()}")
    shutil.copy2(ruta_origen, tmp)
    os.replace(tmp, ruta_destino)
    carpeta_origen = ruta_origen.with_suffix("")
    if carpeta_origen.is_dir():
        shutil.copytree(carpeta_origen, ruta_destino.with_suffix(""), dirs_exist_ok=True)
    return True


def libre(cuota: Optional[dict]) -> int:
    if not isinstance(cuota, dict):
        return CUOTA_DESCONOCIDA
    usados = [
        b.get("usado")
        for b in cuota.get("bloques") or []
        if isinstance(b, dict) and b.get("grupo") is None and isinstance(b.get("usado"), (int, float))
    ]
    if not usados:
        return CUOTA_DESCONOCIDA
    return max(0, 100 - int(max(usados)))


def instante(epoch: Optional[float]) -> Optional[str]:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch)) if epoch else None


def _es_epoch(valor) -> bool:
    return isinstance(valor, (int, float)) and not isinstance(valor, bool) and 0 < valor < 10**11


class Cuentas:
    def __init__(self, dirs: List[str], ruta: Optional[Path] = None):
        self.dirs = list(dirs)
        self._ruta = ruta
        self._lock = threading.Lock()
        self._agotada_hasta: Dict[str, float] = {}
        self._sin_login: Dict[str, bool] = {}
        self._rechazada: Dict[str, bool] = {}
        self._cuotas: Dict[str, Optional[dict]] = {}
        self._cuotas_at: Dict[str, float] = {}
        self._esperas: Dict[str, float] = {}
        self._emails: Dict[str, str] = {}
        self.activa: Optional[str] = None
        if ruta:
            self._recordar(memoria.leer(ruta))

    def _recordar(self, guardado: dict) -> None:
        for config_dir, datos in guardado.items():
            if not isinstance(datos, dict):
                continue
            if isinstance(datos.get("cuota"), dict) and _es_epoch(datos.get("cuota_at")):
                self._cuotas[config_dir] = datos["cuota"]
                self._cuotas_at[config_dir] = datos["cuota_at"]
            if isinstance(datos.get("email"), str):
                self._emails[config_dir] = datos["email"]
            if _es_epoch(datos.get("agotada_hasta")):
                self._agotada_hasta[config_dir] = datos["agotada_hasta"]
            if _es_epoch(datos.get("consultar_desde")):
                self._esperas[config_dir] = datos["consultar_desde"]

    def _guardar(self) -> None:
        if not self._ruta:
            return
        campos = {
            "cuota": self._cuotas,
            "cuota_at": self._cuotas_at,
            "email": self._emails,
            "agotada_hasta": self._agotada_hasta,
            "consultar_desde": self._esperas,
        }
        conocidas = sorted({d for valores in campos.values() for d in valores})
        memoria.guardar(
            self._ruta,
            {d: {campo: valores[d] for campo, valores in campos.items() if d in valores} for d in conocidas},
        )

    @property
    def varias(self) -> bool:
        return len(self.dirs) > 1

    def anotar_cuota(self, config_dir: str, cuota: Optional[dict], ahora: Optional[float] = None) -> None:
        if cuota is None:
            return
        with self._lock:
            self._cuotas[config_dir] = cuota
            self._cuotas_at[config_dir] = time.time() if ahora is None else ahora
            self._guardar()

    def anotar_espera(self, config_dir: str, hasta: float) -> None:
        with self._lock:
            self._esperas[config_dir] = hasta
            self._guardar()

    def espera_de(self, config_dir: str) -> float:
        return self._esperas.get(config_dir, 0.0)

    def anotar_email(self, config_dir: str, email: Optional[str]) -> None:
        if email:
            with self._lock:
                self._emails[config_dir] = email
                self._guardar()

    def anotar_login(self, config_dir: str, con_login: Optional[bool]) -> None:
        if con_login is None:
            return
        with self._lock:
            if con_login:
                self._sin_login.pop(config_dir, None)
            else:
                self._sin_login[config_dir] = True

    def anotar_rechazo(self, config_dir: str, rechazada: bool) -> None:
        with self._lock:
            if rechazada:
                self._rechazada[config_dir] = True
            else:
                self._rechazada.pop(config_dir, None)

    def con_login(self, config_dir: str) -> bool:
        return not self._sin_login.get(config_dir) and not self._rechazada.get(config_dir)

    def cuota_de(self, config_dir: Optional[str]) -> Optional[dict]:
        return self._cuotas.get(config_dir) if config_dir else None

    def medida_en(self, config_dir: str) -> Optional[float]:
        return self._cuotas_at.get(config_dir)

    def email_de(self, config_dir: str) -> Optional[str]:
        return self._emails.get(config_dir)

    def marcar_agotada(self, config_dir: str, hasta: Optional[float], ahora: Optional[float] = None) -> None:
        ahora = time.time() if ahora is None else ahora
        if not hasta or hasta <= ahora:
            hasta = ahora + ESPERA_SIN_REINICIO
        with self._lock:
            self._agotada_hasta[config_dir] = hasta
            self._guardar()

    def agotada_hasta(self, config_dir: str, ahora: Optional[float] = None) -> Optional[float]:
        ahora = time.time() if ahora is None else ahora
        hasta = self._agotada_hasta.get(config_dir)
        return hasta if hasta and hasta > ahora else None

    def disponibles(self, ahora: Optional[float] = None) -> List[str]:
        return [d for d in self.dirs if self.con_login(d) and self.agotada_hasta(d, ahora) is None]

    def mejor(self, ahora: Optional[float] = None) -> str:
        libres = self.disponibles(ahora)
        if libres:
            return max(libres, key=lambda d: (libre(self._cuotas.get(d)), -self.dirs.index(d)))
        con_login = [d for d in self.dirs if self.con_login(d)] or self.dirs
        return min(con_login, key=lambda d: self._agotada_hasta.get(d, 0.0))

    def buscar(self, pedida: Optional[str]) -> Optional[str]:
        if not pedida:
            return None
        nombres = self.nombres()
        for nombre_de in (self._emails.get, nombres.get, etiqueta):
            for d in self.dirs:
                if nombre_de(d) == pedida:
                    return d
        return None

    def elegir(self, ahora: Optional[float] = None, pedida: Optional[str] = None) -> str:
        preferida = self.buscar(pedida)
        self.activa = preferida if preferida in self.disponibles(ahora) else self.mejor(ahora)
        return self.activa

    def nombres(self) -> Dict[str, str]:
        por_correo = {d: (self._emails.get(d) or "").split("@")[0] or etiqueta(d) for d in self.dirs}
        ocupados = Counter(por_correo.values()) + Counter(etiqueta(d) for d in self.dirs if por_correo[d] != etiqueta(d))
        return {d: n if ocupados[n] == 1 else etiqueta(d) for d, n in por_correo.items()}

    def resumen(self, ahora: Optional[float] = None) -> List[dict]:
        ahora = time.time() if ahora is None else ahora
        nombres = self.nombres()
        salida = []
        for d in self.dirs:
            hasta = self.agotada_hasta(d, ahora)
            salida.append(
                {
                    "etiqueta": nombres[d],
                    "email": self._emails.get(d),
                    "login": self.con_login(d),
                    "activa": d == self.activa,
                    "agotada_hasta": instante(hasta),
                    "quota": self._cuotas.get(d),
                    "quota_at": instante(self._cuotas_at.get(d)),
                }
            )
        return salida
