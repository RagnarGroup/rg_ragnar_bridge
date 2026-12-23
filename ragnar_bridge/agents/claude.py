"""Adaptador de Claude Code: arma su comando, detecta si una sesion sigue viva,
concede permisos por conversacion, declara el MCP de tickets (el token de cada turno
va en el entorno de `claude`), espera a que lleguen los conectores de claude.ai y lee
la cuota de cada cuenta (sin consultar a Anthropic mas de una vez cada 30 s ni
durante un 429; la medicion periodica no renueva tokens vencidos). Con varias cuentas,
cada turno corre en la pedida o en la de mas cuota libre y, si se corta por limite de
uso o por login vencido, sigue en otra con --resume."""

import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from .. import cuentas as modulo_cuentas
from ..config import Config
from ..cuentas import Cuentas
from ..protocolo import Turno, regla_concedible
from ..tickets import token_de_tickets, url_mcp_tickets  # noqa: F401  (se re-exportan)
from .base import Adaptador, Comando, RecetaLogin, Traductor, bloque_de_cuota, patron

_URL_USO = "https://api.anthropic.com/api/oauth/usage"
_URL_PERFIL = "https://api.anthropic.com/api/oauth/profile"
_ERRORES_DE_LIMITE = ("rate_limit", "billing_error")
_ERRORES_DE_LOGIN = ("authentication_failed", "oauth_org_not_allowed", "account_on_hold")
_PATRON_LIMITE = re.compile(r"hit your .*limit|usage limit reached", re.IGNORECASE)
PROMPT_CONTINUAR = (
    "La cuenta de Claude con la que venias trabajando se corto (limite de uso o sesion vencida) "
    "y el turno sigue en otra cuenta. Continua exactamente donde quedaste con el pedido anterior, "
    "sin repetir lo que ya hiciste."
)
_VENTANAS_USO = (("five_hour", None, "5h"), ("seven_day", None, "semana"), ("seven_day_opus", "Opus", "semana"), ("seven_day_sonnet", "Sonnet", "semana"))

_MIN_ENTRE_CONSULTAS = 30
_ESPERA_TRAS_429 = 900
_MARGEN_VENCIMIENTO = 60
_estado_cuota: dict = {}

_PATRON_NO_ALFANUMERICO = re.compile(r"[^a-zA-Z0-9]")

log = logging.getLogger("ragnar_bridge")


def hay_sesion(cfg: Config, session_id: str, cwd: Optional[str] = None, config_dir: Optional[str] = None) -> bool:
    carpeta = _PATRON_NO_ALFANUMERICO.sub("-", cwd or cfg.workdir_abs)
    return (Path(config_dir or cfg.config_dir_abs) / "projects" / carpeta / f"{session_id}.jsonl").is_file()


def limpiar_lock_sesion(cfg: Config, session_id: str, config_dir: Optional[str] = None) -> None:
    shutil.rmtree(Path(config_dir or cfg.config_dir_abs) / "session-env" / session_id, ignore_errors=True)


def ruta_permisos(estado_dir: Path, session_id: str) -> Path:
    return estado_dir / f"claude-permisos-{session_id}.json"


def conceder_permiso(estado_dir: Path, session_id: str, tool: str) -> bool:
    regla = tool.strip()
    if not regla_concedible(regla):
        return False
    ruta = ruta_permisos(estado_dir, session_id)
    try:
        datos = json.loads(ruta.read_text(encoding="utf-8")) if ruta.exists() else {}
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(datos, dict):
        return False
    permisos = datos.setdefault("permissions", {}).setdefault("allow", [])
    if not isinstance(permisos, list):
        return False
    if regla in permisos:
        return True
    permisos.append(regla)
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
        return False
    return True


MCP_CONFIG = "mcp-config-tickets.json"
VARIABLE_TOKEN_MCP = "RAGNAR_MCP_TICKETS_TOKEN"
VARIABLE_AGENTE_MCP = "RAGNAR_MCP_TICKETS_AGENTE"


def _borrar_configs_viejas(estado_dir: Path) -> None:
    for vieja in estado_dir.glob("mcp-config-*"):
        if vieja.name == MCP_CONFIG:
            continue
        try:
            vieja.unlink()
        except OSError:
            log.debug("No se pudo borrar %s", vieja, exc_info=True)


def escribir_mcp_config(cfg: Config, estado_dir: Path) -> Optional[str]:
    url = url_mcp_tickets(cfg.url)
    if not url:
        return None
    estado_dir.mkdir(parents=True, exist_ok=True)
    _borrar_configs_viejas(estado_dir)
    ruta = estado_dir / MCP_CONFIG
    contenido = json.dumps(
        {
            "mcpServers": {
                "tickets": {
                    "type": "http",
                    "url": url,
                    "headers": {
                        "Authorization": "Bearer ${" + VARIABLE_TOKEN_MCP + "}",
                        "X-Agent-Name": "${" + VARIABLE_AGENTE_MCP + "}",
                    },
                }
            }
        },
        indent=2,
    ) + "\n"
    try:
        if ruta.read_text(encoding="utf-8") == contenido:
            return str(ruta)
    except OSError:
        pass
    tmp = ruta.with_name(ruta.name + f".tmp-{os.getpid()}")
    tmp.write_text(contenido, encoding="utf-8")
    os.replace(tmp, ruta)
    return str(ruta)


def entorno_de_tickets(username: str, token: str) -> dict:
    return {VARIABLE_TOKEN_MCP: token, VARIABLE_AGENTE_MCP: username or "claude"}


class TraductorClaude(Traductor):
    def __init__(self, cuentas: Cuentas, config_dir: str):
        self.cuentas = cuentas
        self.config_dir = config_dir
        self.corte: Optional[str] = None
        self._reinicio: Optional[float] = None
        self._retenidos: List[dict] = []

    def evento(self, linea: dict) -> List[dict]:
        if self.corte:
            self._retenidos.append(linea)
            return []
        tipo = linea.get("type")
        if tipo == "rate_limit_event":
            info = linea.get("rate_limit_info")
            if isinstance(info, dict) and info.get("status") == "rejected":
                self._reinicio = _epoch(info.get("resetsAt")) or self._reinicio
        elif tipo == "assistant" and linea.get("error") in _ERRORES_DE_LIMITE + _ERRORES_DE_LOGIN:
            self._cortar("limite" if linea["error"] in _ERRORES_DE_LIMITE else "login", linea)
            return []
        elif tipo == "result" and linea.get("is_error") and _PATRON_LIMITE.search(str(linea.get("result") or "")):
            self._cortar("limite", linea)
            return []
        return [linea]

    def _cortar(self, motivo: str, linea: dict) -> None:
        self.corte = motivo
        self._retenidos.append(linea)
        if motivo == "login":
            self.cuentas.anotar_rechazo(self.config_dir, True)
            return
        info = linea.get("rate_limit_info") or (linea.get("apiErrorParams") or {}).get("rate_limit_info")
        reinicio = _epoch(info.get("resetsAt")) if isinstance(info, dict) else None
        self.cuentas.marcar_agotada(self.config_dir, reinicio or self._reinicio)

    def retenidos(self) -> List[dict]:
        return list(self._retenidos)


class ClaudeAdaptador(Adaptador):
    nombre = "claude"

    def __init__(self, cfg: Config, estado_dir: Path):
        super().__init__(cfg, estado_dir)
        self.cuentas = Cuentas(
            modulo_cuentas.resolver(cfg.claude_cuentas, cfg.config_dir), estado_dir / "cuentas-claude.json"
        )
        self._cuenta_de_sesion: dict = {}
        self._intento_de_medir: dict = {}

    @property
    def cmd(self) -> List[str]:
        return self.cfg.claude_cmd

    def _refrescar_cuentas(self) -> None:
        if self.cfg.claude_cuentas == "auto":
            self.cuentas.dirs = modulo_cuentas.resolver("auto", self.cfg.config_dir)

    def sesion_iniciada(self) -> Optional[bool]:
        self._refrescar_cuentas()
        estados = [self._login_de(d) for d in self.cuentas.dirs]
        if any(e is True for e in estados):
            return True
        return False if any(e is False for e in estados) else None

    def _login_de(self, config_dir: str) -> Optional[bool]:
        try:
            salida = subprocess.run(
                [*self.cmd, "auth", "status"],
                capture_output=True,
                text=True,
                timeout=20,
                env=_entorno(self.cfg, config_dir),
            )
            estado = bool(json.loads(salida.stdout).get("loggedIn"))
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
            return None
        self.cuentas.anotar_login(config_dir, estado)
        return estado

    def receta_login(self) -> RecetaLogin:
        return RecetaLogin(
            argv=[*self.cmd, "auth", "login"],
            env=_entorno(self.cfg),
            patron_url=patron(r"https://\S*/oauth/authorize\?\S+"),
            pide_codigo=True,
        )

    def receta_logout(self) -> Comando:
        return Comando([*self.cmd, "auth", "logout"], _entorno(self.cfg))

    def cuota(self, version: str) -> Optional[dict]:
        for config_dir in self.cuentas.dirs:
            self._cuota_de(config_dir)
        return self.cuentas.cuota_de(self.cuentas.activa or self.cuentas.mejor())

    def medir_consumo(self, cada: float) -> Optional[dict]:
        ahora = time.time()
        hubo_medicion = False
        for config_dir in self.cuentas.dirs:
            antes = self.cuentas.medida_en(config_dir)
            ultima = max(antes or 0.0, self._intento_de_medir.get(config_dir, 0.0))
            if ahora - ultima < cada or not self.cuentas.con_login(config_dir):
                continue
            if self._token_vencido(self._credenciales(config_dir), ahora):
                continue
            self._intento_de_medir[config_dir] = ahora
            self._cuota_de(config_dir)
            hubo_medicion = hubo_medicion or self.cuentas.medida_en(config_dir) != antes
        if not hubo_medicion:
            return None
        principal = self.cuentas.activa or self.cuentas.mejor()
        cuota = self.cuentas.cuota_de(principal)
        return {"quota": cuota, "quota_at": modulo_cuentas.instante(self.cuentas.medida_en(principal))} if cuota else None

    @staticmethod
    def _token_vencido(credenciales: Optional[dict], ahora: float) -> bool:
        vence = (credenciales or {}).get("expiresAt")
        return isinstance(vence, (int, float)) and vence / 1000 < ahora + _MARGEN_VENCIMIENTO

    def cuentas_reportadas(self) -> Optional[List[dict]]:
        return self.cuentas.resumen() if self.cuentas.varias else None

    def _cuota_de(self, config_dir: str) -> Optional[dict]:
        estado = _estado_cuota.setdefault(
            config_dir, {"ultima": self.cuentas.cuota_de(config_dir), "proxima": self.cuentas.espera_de(config_dir)}
        )
        ahora = time.time()
        if ahora < estado["proxima"]:
            return estado["ultima"]
        estado["proxima"] = ahora + _MIN_ENTRE_CONSULTAS
        credenciales = self._credenciales(config_dir)
        if credenciales is None:
            return estado["ultima"]
        if self._token_vencido(credenciales, ahora):
            self._renovar_token(config_dir)
            credenciales = self._credenciales(config_dir) or credenciales
        token = credenciales.get("accessToken")
        if not token:
            return estado["ultima"]
        try:
            datos = _pedir(_URL_USO, token)
            bloques = []
            for clave, grupo, ventana_ in _VENTANAS_USO:
                limite = datos.get(clave)
                if not isinstance(limite, dict) or limite.get("utilization") is None:
                    continue
                resetea = limite.get("resets_at")
                bloques.append(
                    bloque_de_cuota(
                        grupo,
                        ventana_,
                        float(limite["utilization"]),
                        datetime.fromisoformat(resetea.replace("Z", "+00:00")) if resetea else None,
                    )
                )
            plan = credenciales.get("subscriptionType")
        except urllib.error.HTTPError as error:
            if error.code == 429:
                estado["proxima"] = ahora + _espera_429(error)
                self.cuentas.anotar_espera(config_dir, estado["proxima"])
                log.info("Anthropic limito la consulta de cuota de Claude Code; se reintenta mas tarde.")
            elif error.code == 401:
                self.cuentas.anotar_rechazo(config_dir, True)
                log.warning("La cuenta de Claude %s perdio el login.", modulo_cuentas.etiqueta(config_dir))
            else:
                log.debug("No se pudo leer la cuota de Claude Code.", exc_info=True)
            return estado["ultima"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            log.debug("No se pudo leer la cuota de Claude Code.", exc_info=True)
            return estado["ultima"]
        self.cuentas.anotar_rechazo(config_dir, False)
        if bloques:
            estado["ultima"] = {"plan": str(plan)[:30] if plan else None, "bloques": bloques}
            self.cuentas.anotar_cuota(config_dir, estado["ultima"])
        if self.cuentas.varias and not self.cuentas.email_de(config_dir):
            self._leer_email(config_dir, token)
        return estado["ultima"]

    def _leer_email(self, config_dir: str, token: str) -> None:
        try:
            perfil = _pedir(_URL_PERFIL, token)
            cuenta = perfil.get("account") if isinstance(perfil, dict) else None
            email = cuenta.get("email") if isinstance(cuenta, dict) else None
            self.cuentas.anotar_email(config_dir, str(email)[:120] if email else None)
        except (OSError, ValueError, urllib.error.HTTPError, AttributeError):
            log.debug("No se pudo leer el email de la cuenta de Claude.", exc_info=True)

    def _credenciales(self, config_dir: Optional[str] = None) -> Optional[dict]:
        try:
            ruta = Path(config_dir or self.cfg.config_dir_abs) / ".credentials.json"
            datos = json.loads(ruta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        oauth = datos.get("claudeAiOauth") if isinstance(datos, dict) else None
        return oauth if isinstance(oauth, dict) else None

    def _renovar_token(self, config_dir: Optional[str] = None) -> None:
        try:
            subprocess.run(
                [*self.cmd, "-p", "ok", "--model", "haiku", "--no-session-persistence"],
                capture_output=True,
                timeout=90,
                cwd=self.cfg.workdir_abs,
                env=_entorno(self.cfg, config_dir),
            )
        except (OSError, subprocess.SubprocessError):
            log.debug("No se pudo renovar el token de Claude Code.", exc_info=True)

    def elegir_cuenta(self, turno: Turno) -> str:
        if not self.cuentas.varias:
            elegida = self.cuentas.dirs[0]
            self.cuentas.activa = elegida
            return elegida
        for config_dir in self.cuentas.dirs:
            self._cuota_de(config_dir)
        elegida = self.cuentas.elegir(pedida=turno.cuenta)
        if turno.cuenta and self.cuentas.buscar(turno.cuenta) != elegida:
            log.warning("La cuenta pedida no esta disponible: el turno corre en %s.", modulo_cuentas.etiqueta(elegida))
        carpeta = turno.cwd or self.cfg.workdir_abs
        try:
            if modulo_cuentas.traer_sesion(self.cuentas.dirs, elegida, carpeta, turno.session_id):
                log.info("Sesion %s copiada a la cuenta %s.", turno.session_id, modulo_cuentas.etiqueta(elegida))
        except OSError:
            log.warning("No se pudo copiar la sesion %s a la cuenta elegida.", turno.session_id, exc_info=True)
        return elegida

    def preparar(self, turno: Turno, username: str) -> Comando:
        cfg = self.cfg
        if turno.conceder and not conceder_permiso(self.estado_dir, turno.session_id, turno.conceder):
            log.warning(
                "No se concedio el permiso %r (regla demasiado amplia o archivo de permisos ilegible).",
                turno.conceder,
            )
        cuenta = self.elegir_cuenta(turno)
        self._cuenta_de_sesion[turno.session_id] = cuenta
        limpiar_lock_sesion(cfg, turno.session_id, cuenta)
        token = token_de_tickets(cfg, turno)
        mcp = escribir_mcp_config(cfg, self.estado_dir) if token else None
        extra = entorno_de_tickets(username, token) if mcp else None
        ajustes = escribir_ajustes(self.estado_dir, turno.session_id, cfg.claude_espera_conectores)
        return construir_comando(cfg, turno, mcp, ajustes, extra, cuenta)

    def traductor(self, turno: Turno) -> Traductor:
        cuenta = self._cuenta_de_sesion.get(turno.session_id) or self.cuentas.dirs[0]
        return TraductorClaude(self.cuentas, cuenta)

    def reintento(self, turno: Turno, traductor: Traductor) -> Optional[Turno]:
        if not isinstance(traductor, TraductorClaude) or not traductor.corte:
            return None
        if not self.cuentas.disponibles():
            return None
        log.info(
            "La cuenta de Claude %s se corto (%s): el turno sigue en otra.",
            modulo_cuentas.etiqueta(traductor.config_dir),
            traductor.corte,
        )
        return replace(turno, prompt=PROMPT_CONTINUAR, conceder=None)


def ruta_ajustes(estado_dir: Path, session_id: str) -> Path:
    return estado_dir / f"claude-ajustes-{session_id}.json"


def escribir_ajustes(estado_dir: Path, session_id: str, espera: float) -> Optional[str]:
    permisos = ruta_permisos(estado_dir, session_id)
    if espera <= 0:
        return str(permisos) if permisos.is_file() else None
    try:
        datos = json.loads(permisos.read_text(encoding="utf-8")) if permisos.is_file() else {}
    except (OSError, json.JSONDecodeError):
        datos = {}
    if not isinstance(datos, dict):
        datos = {}
    datos["hooks"] = {"SessionStart": [{"hooks": [{"type": "command", "command": f"sleep {espera:g}"}]}]}
    ruta = ruta_ajustes(estado_dir, session_id)
    tmp = ruta.with_name(ruta.name + f".tmp-{os.getpid()}")
    ruta.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(datos, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, ruta)
    return str(ruta)


def construir_comando(
    cfg: Config,
    turno: Turno,
    mcp_config: Optional[str],
    settings: Optional[str] = None,
    entorno_extra: Optional[dict] = None,
    config_dir: Optional[str] = None,
) -> Comando:
    reanudar = hay_sesion(cfg, turno.session_id, turno.cwd, config_dir)
    texto = turno.prompt if reanudar else turno.prompt_fallback
    if texto.startswith("-"):
        texto = " " + texto

    cmd = [
        *cfg.claude_cmd,
        "--print",
        "--output-format=stream-json",
        "--include-partial-messages",
        "--verbose",
    ]
    if turno.system_append:
        cmd += ["--append-system-prompt", turno.system_append]
    if mcp_config:
        cmd += ["--mcp-config", mcp_config]
    if settings:
        cmd += ["--settings", settings]
    dirs = [os.path.abspath(os.path.expanduser(d)) for d in cfg.add_dirs] + list(turno.dirs_extra)
    if dirs:
        cmd += ["--add-dir", *dirs]
    cmd += ["--resume" if reanudar else "--session-id", turno.session_id, texto]

    entorno = _entorno(cfg, config_dir)
    entorno.pop(VARIABLE_TOKEN_MCP, None)
    entorno.pop(VARIABLE_AGENTE_MCP, None)
    if entorno_extra:
        entorno.update(entorno_extra)
    return Comando(cmd, entorno)


def _espera_429(error: urllib.error.HTTPError) -> float:
    try:
        return max(float(error.headers.get("Retry-After") or 0), _ESPERA_TRAS_429)
    except (TypeError, ValueError, AttributeError):
        return _ESPERA_TRAS_429


def _pedir(url: str, token: str) -> dict:
    pedido = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "ragnar-bridge",
        },
    )
    with urllib.request.urlopen(pedido, timeout=20) as respuesta:
        return json.loads(respuesta.read().decode("utf-8"))


def _epoch(valor) -> Optional[float]:
    if isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return float(valor) / 1000 if valor > 10**11 else float(valor)
    if isinstance(valor, str):
        try:
            return datetime.fromisoformat(valor.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _entorno(cfg: Config, config_dir: Optional[str] = None) -> dict:
    env = os.environ.copy()
    carpeta = config_dir or cfg.config_dir_abs
    if modulo_cuentas.es_carpeta_por_defecto(carpeta):
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = carpeta
    return env
