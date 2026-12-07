"""Adaptador de Claude Code: arma su comando, detecta si una sesion sigue viva,
concede permisos por conversacion, declara el MCP de tickets (un solo archivo sin
secretos: el token de cada turno va en el entorno de `claude`), espera
a que lleguen los conectores de claude.ai (en -p se cargan en segundo plano y un
turno corto arrancaria sin ellos) y lee
la cuota (con el token OAuth del CLI, que renueva el propio CLI si vencio, y sin
consultar a Anthropic mas de una vez cada 30 s ni durante un 429)."""

import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from ..config import Config
from ..protocolo import Turno, regla_concedible
from ..tickets import token_de_tickets, url_mcp_tickets  # noqa: F401  (se re-exportan)
from .base import Adaptador, Comando, RecetaLogin, bloque_de_cuota, patron

_URL_USO = "https://api.anthropic.com/api/oauth/usage"
_VENTANAS_USO = (("five_hour", None, "5h"), ("seven_day", None, "semana"), ("seven_day_opus", "Opus", "semana"), ("seven_day_sonnet", "Sonnet", "semana"))

_MIN_ENTRE_CONSULTAS = 30
_ESPERA_TRAS_429 = 900
_MARGEN_VENCIMIENTO = 60
_estado_cuota: dict = {}

_PATRON_NO_ALFANUMERICO = re.compile(r"[^a-zA-Z0-9]")

log = logging.getLogger("ragnar_bridge")


def hay_sesion(cfg: Config, session_id: str, cwd: Optional[str] = None) -> bool:
    carpeta = _PATRON_NO_ALFANUMERICO.sub("-", cwd or cfg.workdir_abs)
    return (Path(cfg.config_dir_abs) / "projects" / carpeta / f"{session_id}.jsonl").is_file()


def limpiar_lock_sesion(cfg: Config, session_id: str) -> None:
    shutil.rmtree(Path(cfg.config_dir_abs) / "session-env" / session_id, ignore_errors=True)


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


class ClaudeAdaptador(Adaptador):
    nombre = "claude"

    @property
    def cmd(self) -> List[str]:
        return self.cfg.claude_cmd

    def sesion_iniciada(self) -> Optional[bool]:
        try:
            salida = subprocess.run(
                [*self.cmd, "auth", "status"],
                capture_output=True,
                text=True,
                timeout=20,
                env=_entorno(self.cfg),
            )
            return bool(json.loads(salida.stdout).get("loggedIn"))
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
            return None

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
        estado = _estado_cuota.setdefault(self.cfg.config_dir_abs, {"ultima": None, "proxima": 0.0})
        ahora = time.time()
        if ahora < estado["proxima"]:
            return estado["ultima"]
        estado["proxima"] = ahora + _MIN_ENTRE_CONSULTAS
        credenciales = self._credenciales()
        if credenciales is None:
            return estado["ultima"]
        vence = credenciales.get("expiresAt")
        if isinstance(vence, (int, float)) and vence / 1000 < ahora + _MARGEN_VENCIMIENTO:
            self._renovar_token()
            credenciales = self._credenciales() or credenciales
        token = credenciales.get("accessToken")
        if not token:
            return estado["ultima"]
        try:
            pedido = urllib.request.Request(
                _URL_USO,
                headers={
                    "Authorization": f"Bearer {token}",
                    "anthropic-beta": "oauth-2025-04-20",
                    "User-Agent": "ragnar-bridge",
                },
            )
            with urllib.request.urlopen(pedido, timeout=20) as respuesta:
                datos = json.loads(respuesta.read().decode("utf-8"))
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
                log.info("Anthropic limito la consulta de cuota de Claude Code; se reintenta mas tarde.")
            else:
                log.debug("No se pudo leer la cuota de Claude Code.", exc_info=True)
            return estado["ultima"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            log.debug("No se pudo leer la cuota de Claude Code.", exc_info=True)
            return estado["ultima"]
        if bloques:
            estado["ultima"] = {"plan": str(plan)[:30] if plan else None, "bloques": bloques}
        return estado["ultima"]

    def _credenciales(self) -> Optional[dict]:
        try:
            datos = json.loads((Path(self.cfg.config_dir_abs) / ".credentials.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        oauth = datos.get("claudeAiOauth") if isinstance(datos, dict) else None
        return oauth if isinstance(oauth, dict) else None

    def _renovar_token(self) -> None:
        try:
            subprocess.run(
                [*self.cmd, "-p", "ok", "--model", "haiku", "--no-session-persistence"],
                capture_output=True,
                timeout=90,
                cwd=self.cfg.workdir_abs,
                env=_entorno(self.cfg),
            )
        except (OSError, subprocess.SubprocessError):
            log.debug("No se pudo renovar el token de Claude Code.", exc_info=True)

    def preparar(self, turno: Turno, username: str) -> Comando:
        cfg = self.cfg
        if turno.conceder and not conceder_permiso(self.estado_dir, turno.session_id, turno.conceder):
            log.warning(
                "No se concedio el permiso %r (regla demasiado amplia o archivo de permisos ilegible).",
                turno.conceder,
            )
        limpiar_lock_sesion(cfg, turno.session_id)
        token = token_de_tickets(cfg, turno)
        mcp = escribir_mcp_config(cfg, self.estado_dir) if token else None
        extra = entorno_de_tickets(username, token) if mcp else None
        ajustes = escribir_ajustes(self.estado_dir, turno.session_id, cfg.claude_espera_conectores)
        return construir_comando(cfg, turno, mcp, ajustes, extra)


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
) -> Comando:
    reanudar = hay_sesion(cfg, turno.session_id, turno.cwd)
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

    entorno = _entorno(cfg)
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


def _entorno(cfg: Config) -> dict:
    env = os.environ.copy()
    por_defecto = os.path.abspath(os.path.expanduser("~/.claude"))
    if cfg.config_dir_abs != por_defecto:
        env["CLAUDE_CONFIG_DIR"] = cfg.config_dir_abs
    return env
