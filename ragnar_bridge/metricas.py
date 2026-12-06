"""Metricas de este servidor para Recursos de Ragnar (frame `stats`): el mismo crudo de
/proc, df y ps que Ragnar lee por SSH en sus otros nodos, separado por `@@@`. Solo Linux."""

import asyncio
import sys

COMANDO = (
    "cat /proc/stat; echo '@@@'; "
    "cat /proc/meminfo; echo '@@@'; "
    "cat /proc/loadavg; echo '@@@'; "
    "cat /proc/uptime; echo '@@@'; "
    "df -kP /; echo '@@@'; "
    "ps -eo pid,comm,pcpu,pmem --sort=-pcpu 2>/dev/null | head -n 7; echo '@@@'; "
    "timeout 2 tegrastats --interval 1000 2>/dev/null | head -n 1"
)

TIEMPO_LIMITE = 8.0
TOPE = 64 * 1024


async def leer(plataforma: str = sys.platform) -> dict:
    if not plataforma.startswith("linux"):
        return {"ok": False, "error": "Recursos solo mide servidores Linux.", "code": "unsupported"}
    proceso = await asyncio.create_subprocess_exec(
        "/bin/sh",
        "-c",
        COMANDO,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        salida, _ = await asyncio.wait_for(proceso.communicate(), TIEMPO_LIMITE)
    except asyncio.TimeoutError:
        proceso.kill()
        await proceso.wait()
        return {"ok": False, "error": "Leer las métricas tardó demasiado.", "code": "timeout"}
    return {"ok": True, "raw": salida[:TOPE].decode(errors="replace")}
