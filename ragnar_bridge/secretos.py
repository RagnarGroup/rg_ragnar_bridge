"""Busca secretos en texto plano en esta maquina: archivos .env, claves SSH privadas
(marca las que no tienen passphrase o tienen permisos abiertos) y tokens con formato
conocido dentro de archivos de texto. Nunca muestra un valor completo: solo tipo,
ruta, linea y un prefijo. Puede pasar cada hallazgo al Vault como entorno, clave
SSH o token, sin tocar el archivo original.
"""

import base64
import binascii
import os
import re
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Tuple

TOPE_ARCHIVO = 512 * 1024
TOPE_ARCHIVOS = 100000

OCULTAS_PERMITIDAS = {".ssh", ".aws", ".docker", ".kube", ".config", ".github"}
EXTENSIONES_IGNORADAS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".svg", ".pdf", ".zip", ".gz", ".tgz",
    ".tar", ".7z", ".rar", ".jar", ".apk", ".aab", ".so", ".dll", ".exe", ".class", ".pyc", ".woff",
    ".woff2", ".ttf", ".otf", ".mp3", ".mp4", ".mov", ".wav", ".ogg", ".db", ".sqlite", ".map",
    ".lock", ".rgota", ".bin", ".iso", ".dmg", ".msi", ".psd",
}
ARCHIVOS_IGNORADOS = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "pubspec.lock", "Cargo.lock", "poetry.lock"}
MARCAS_TOKEN = ("gh", "github_pat_", "AKIA", "ASIA", "xox", "sk-", "AIza", "_live_", "ragagt_")
CONFIG_FIREBASE = {"google-services.json", "GoogleService-Info.plist", "firebase_options.dart", "firebase.json"}
HILOS = 8

CARPETAS_IGNORADAS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env", "__pycache__", ".tox",
    ".mypy_cache", ".pytest_cache", "build", "dist", ".dart_tool", ".gradle", ".pub-cache",
    "target", ".cache", ".npm", ".yarn", ".pnpm-store", "site-packages", ".m2", ".nuget",
    ".rustup", ".cargo", "AppData", "Library", ".local", ".vscode-server", ".cursor-server",
    ".android", ".idea", "Pods", ".next", ".nuxt", "coverage", ".terraform",
}
SUFIJOS_EJEMPLO = (".example", ".sample", ".template", ".dist", ".defaults", ".tpl")

PATRONES_TOKEN: List[Tuple[str, "re.Pattern[str]"]] = [
    ("GitHub", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})\b")),
    ("AWS", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Slack", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("Anthropic", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("OpenAI", re.compile(r"\bsk-(?:proj-)?(?!ant-)[A-Za-z0-9_-]{32,}")),
    ("Google", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Stripe", re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{20,}\b")),
    ("Ragnar", re.compile(r"\bragagt_[A-Za-z0-9_-]{20,}")),
]
NOMBRE_SECRETO = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|PASS$|PWD|API_?KEY|PRIVATE|CREDENTIAL|AUTH|DSN|DATABASE_URL|_KEY$",
    re.IGNORECASE,
)
NOMBRE_VARIABLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LINEA_ENV = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=\s*(.*)$")
_VALORES_VACIOS = {"", "changeme", "change-me", "xxx", "todo", "null", "none", "your-key-here"}
_INICIO_CLAVE = re.compile(r"-----BEGIN ((?:OPENSSH|RSA|EC|DSA|ENCRYPTED) )?PRIVATE KEY-----")
_FIN_CLAVE = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")


@dataclass
class Hallazgo:
    tipo: str
    ruta: Path
    detalle: str
    linea: Optional[int] = None
    servicio: Optional[str] = None
    valor: str = field(default="", repr=False)
    variables: List[Tuple[str, str]] = field(default_factory=list, repr=False)
    publica: str = field(default="", repr=False)

    def describir(self, raiz_personal: Optional[Path] = None) -> str:
        ruta = str(self.ruta)
        if raiz_personal is not None:
            try:
                ruta = "~" + os.sep + str(self.ruta.relative_to(raiz_personal))
            except ValueError:
                pass
        etiqueta = {"env": ".env", "clave_ssh": "clave SSH", "token": f"token {self.servicio}"}[self.tipo]
        donde = f"{ruta}:{self.linea}" if self.linea else ruta
        return f"[{etiqueta}] {donde} — {self.detalle}"


def es_env(nombre: str) -> bool:
    if nombre != ".env" and not nombre.startswith(".env."):
        return False
    return not nombre.lower().endswith(SUFIJOS_EJEMPLO)


def _sin_comillas(valor: str) -> str:
    valor = valor.strip()
    if len(valor) >= 2 and valor[0] == valor[-1] and valor[0] in "\"'":
        return valor[1:-1]
    if " #" in valor:
        valor = valor.split(" #", 1)[0].rstrip()
    return valor


def leer_env(texto: str) -> List[Tuple[str, str]]:
    variables: Dict[str, str] = {}
    for linea in texto.splitlines():
        if linea.lstrip().startswith("#"):
            continue
        encontrada = _LINEA_ENV.match(linea)
        if encontrada:
            variables[encontrada.group(1)] = _sin_comillas(encontrada.group(2))
    return list(variables.items())


def _parece_secreto(nombre: str, valor: str) -> bool:
    if valor.strip().lower() in _VALORES_VACIOS or valor.startswith(("${", "<")):
        return False
    return bool(NOMBRE_SECRETO.search(nombre))


def muestra(valor: str) -> str:
    return f"{valor[:4]}… ({len(valor)} caracteres)" if len(valor) > 8 else "…"


def _cifrado_openssh(texto: str) -> Optional[bool]:
    cuerpo = "".join(
        fila.strip() for fila in texto.splitlines() if fila.strip() and not fila.startswith("-----")
    )
    try:
        datos = base64.b64decode(cuerpo)
    except (binascii.Error, ValueError):
        return None
    prefijo = b"openssh-key-v1\x00"
    if not datos.startswith(prefijo) or len(datos) < len(prefijo) + 4:
        return None
    largo = int.from_bytes(datos[len(prefijo):len(prefijo) + 4], "big")
    cifrado = datos[len(prefijo) + 4:len(prefijo) + 4 + largo]
    return cifrado != b"none"


def describir_clave(texto: str, modo: Optional[int]) -> Optional[Tuple[str, str]]:
    inicio = _INICIO_CLAVE.search(texto)
    if not inicio:
        return None
    fin = _FIN_CLAVE.search(texto, inicio.start())
    bloque = (texto[inicio.start():fin.end()] if fin else texto[inicio.start():]).strip() + "\n"
    formato = (inicio.group(1) or "PKCS8 ").strip()
    if formato == "ENCRYPTED":
        cifrada: Optional[bool] = True
    elif formato == "OPENSSH":
        cifrada = _cifrado_openssh(bloque)
    else:
        cifrada = "Proc-Type: 4,ENCRYPTED" in bloque
    if cifrada is None:
        estado = "passphrase desconocida"
    else:
        estado = "con passphrase" if cifrada else "sin passphrase"
    partes = [formato, estado]
    if modo is not None and os.name != "nt" and modo & 0o077:
        partes.append(f"permisos {oct(modo & 0o777)[2:]}")
    return ", ".join(partes), bloque


def _es_texto(datos: bytes) -> bool:
    return b"\x00" not in datos[:4096]


def _carpeta_permitida(nombre: str, ocultas: bool) -> bool:
    if nombre in CARPETAS_IGNORADAS:
        return False
    return ocultas or not nombre.startswith(".") or nombre in OCULTAS_PERMITIDAS


def _archivo_permitido(nombre: str) -> bool:
    if nombre in ARCHIVOS_IGNORADOS or nombre.endswith(".min.js"):
        return False
    return os.path.splitext(nombre)[1].lower() not in EXTENSIONES_IGNORADAS


def recorrer(raices: Iterable[Path], tope: int = TOPE_ARCHIVOS, ocultas: bool = False) -> Iterator[Path]:
    vistos = 0
    for raiz in raices:
        if raiz.is_file():
            yield raiz
            continue
        for carpeta, subcarpetas, archivos in os.walk(raiz):
            cache_go = os.path.basename(carpeta) == "pkg"
            subcarpetas[:] = sorted(
                s for s in subcarpetas if _carpeta_permitida(s, ocultas) and not (cache_go and s == "mod")
            )
            for nombre in sorted(archivos):
                if not _archivo_permitido(nombre):
                    continue
                vistos += 1
                if vistos > tope:
                    return
                yield Path(carpeta) / nombre


def revisar_archivo(ruta: Path) -> List[Hallazgo]:
    try:
        info = ruta.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > TOPE_ARCHIVO or info.st_size == 0:
            return []
        datos = ruta.read_bytes()
    except OSError:
        return []
    if not _es_texto(datos):
        return []
    texto = datos.decode("utf-8", "replace")
    if es_env(ruta.name):
        variables = leer_env(texto)
        secretas = [n for n, v in variables if _parece_secreto(n, v)]
        if not secretas:
            return []
        nombres = ", ".join(secretas[:4]) + ("…" if len(secretas) > 4 else "")
        detalle = f"{len(variables)} variables, {len(secretas)} con pinta de secreto: {nombres}"
        return [Hallazgo("env", ruta, detalle, variables=variables)]
    clave = describir_clave(texto, info.st_mode)
    if clave is not None:
        detalle, bloque = clave
        publica_ruta = ruta.with_name(ruta.name + ".pub")
        publica = ""
        if publica_ruta.is_file():
            try:
                publica = publica_ruta.read_text(encoding="utf-8").strip()
            except OSError:
                publica = ""
        return [Hallazgo("clave_ssh", ruta, detalle, valor=bloque, publica=publica)]
    if not any(marca in texto for marca in MARCAS_TOKEN):
        return []
    hallazgos: List[Hallazgo] = []
    vistos = set()
    firebase = ruta.name in CONFIG_FIREBASE
    for numero, linea in enumerate(texto.splitlines(), start=1):
        for servicio, patron in PATRONES_TOKEN:
            if firebase and servicio == "Google":
                continue
            for encontrado in patron.finditer(linea):
                valor = encontrado.group(0)
                if valor in vistos:
                    continue
                vistos.add(valor)
                hallazgos.append(Hallazgo("token", ruta, muestra(valor), numero, servicio, valor))
    return hallazgos


def buscar(
    raices: Iterable[Path],
    al_revisar: Optional[Callable[[int], None]] = None,
    ocultas: bool = False,
    tope: int = TOPE_ARCHIVOS,
) -> Tuple[List[Hallazgo], int]:
    hallazgos: List[Hallazgo] = []
    revisados = 0
    with ThreadPoolExecutor(max_workers=HILOS) as hilos:
        for encontrados in hilos.map(revisar_archivo, recorrer(raices, tope, ocultas)):
            revisados += 1
            if al_revisar is not None and revisados % 5000 == 0:
                al_revisar(revisados)
            hallazgos.extend(encontrados)
    return hallazgos, revisados


def cuerpo_para_vault(hallazgo: Hallazgo, empresa_id: int) -> dict:
    base = {"empresa_id": empresa_id, "categoria": "infra", "carpeta": "Importado", "visibilidad": "privado"}
    lugar = f"{hallazgo.ruta.parent.name}/{hallazgo.ruta.name}"
    if hallazgo.tipo == "env":
        variables = [
            {"nombre": n, "valor": v} for n, v in hallazgo.variables if NOMBRE_VARIABLE.match(n)
        ]
        return {**base, "nombre": lugar[:150], "datos": {"tipo": "entorno", "variables": variables[:200]}}
    if hallazgo.tipo == "clave_ssh":
        datos = {"tipo": "clave_ssh", "privada": hallazgo.valor, "notas": f"Importada de {hallazgo.ruta}"}
        if hallazgo.publica:
            datos["publica"] = hallazgo.publica
        return {**base, "nombre": hallazgo.ruta.name[:150], "datos": datos}
    return {
        **base,
        "nombre": f"{hallazgo.servicio} ({lugar}:{hallazgo.linea})"[:150],
        "datos": {
            "tipo": "token",
            "servicio": hallazgo.servicio,
            "token": hallazgo.valor,
            "notas": f"Encontrado en {hallazgo.ruta}, línea {hallazgo.linea}",
        },
    }
