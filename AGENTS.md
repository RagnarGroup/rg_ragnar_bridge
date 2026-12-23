# AGENTS.md — ragnar-bridge

Guía para agentes que trabajan en este repo. El uso y la instalación están en `README.md`.

## Pruebas

`pytest` (con el extra `dev`) es el gate del repo: corre las guardias de abajo junto con el resto de las pruebas.

El CI (`.github/workflows/ci.yml`) la corre en cada PR y en cada push a `main`, en Linux (Python 3.9 y 3.12) y Windows; se mergea en verde. Este repo es público: sus jobs usan runners de GitHub y nunca `self-hosted`, porque el PR de un fork ejecutaría código en el VPS.

## Flujos de la app (diagramas)

Los flujos de Ragnar viven en Mermaid en la parte «6. Flujos» del libro `ragnar-group` (documentación viva), uno por sección, con la línea **Código:** de las rutas `repo:ruta` que cubren.

- **Al terminar un cambio**: `ver_flujos(repo="rg_ragnar_bridge", archivos=<git diff --name-only origin/main...HEAD>)` del MCP `tickets`. Si el cambio altera lo que dibujan (pasos, llamadas, estados, quién habla con quién), se actualizan con `guardar_flujo` en el mismo trabajo; si no, no se tocan.
- Un proceso nuevo sin flujo se dibuja con `guardar_flujo`; uno retirado se borra con `eliminar_flujo`. Qué Mermaid acepta lo valida `guardar_flujo`.

## Comentarios en el código

- Sin comentarios ni docstrings: los nombres dicen el qué; el porqué y la historia van al commit, al ticket o a la documentación viva.
- Excepciones: un encabezado opcional por archivo (qué hace, en presente, sin historia ni ids de tickets; se actualiza si cambia lo que hace el archivo), las directivas de herramientas y los docstrings de las tools MCP (decoradas con `herramienta`), que son la descripción que leen los agentes.
- El detalle mecánico (dónde va el encabezado, máximo de 8 líneas, qué directivas se admiten) lo fija `tests/test_sin_comentarios.py`. Si falla, se borra o se acorta el comentario; la guardia no se relaja.
