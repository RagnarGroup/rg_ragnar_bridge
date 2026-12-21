"""Regla del repo: sin comentarios en el código, solo un encabezado de hasta 8 líneas.

Falla si un `.py` versionado tiene comentarios fuera del encabezado (salvo
directivas como `noqa` o `type: ignore`), un encabezado de más de 8 líneas o
docstrings de función o clase. Las tools MCP (decoradas con `herramienta`)
conservan su docstring: es la descripción que leen los agentes.
"""

import ast
import io
import re
import subprocess
import tokenize
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
DIRECTIVA = re.compile(r"noqa|type:\s*ignore|pragma|fmt:\s*(on|off|skip)|isort:|^#!|coding[:=]")
DECORADORES_CON_DOCSTRING = {"herramienta"}
MAXIMO_ENCABEZADO = 8


def _archivos():
    salida = subprocess.run(["git", "ls-files", "*.py"], cwd=RAIZ, capture_output=True, text=True)
    if salida.returncode == 0 and salida.stdout.strip():
        return [RAIZ / f for f in salida.stdout.split()]
    return [p for p in RAIZ.rglob("*.py") if ".venv" not in p.parts]


def _nombre_decorador(d):
    d = d.func if isinstance(d, ast.Call) else d
    return d.attr if isinstance(d, ast.Attribute) else getattr(d, "id", "")


def _problemas_de_texto(src, nombre):
    arbol = ast.parse(src)
    fin_encabezado = 0
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type not in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.ENCODING):
            fin_encabezado = tok.start[0] - 1
            break
    lineas_encabezado = set()
    primero = arbol.body[0] if arbol.body else None
    if isinstance(primero, ast.Expr) and isinstance(getattr(primero, "value", None), ast.Constant):
        fin_encabezado = primero.end_lineno
        lineas_encabezado.update(range(primero.lineno, primero.end_lineno + 1))
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type != tokenize.COMMENT or DIRECTIVA.search(tok.string):
            continue
        if tok.start[0] > fin_encabezado:
            yield f"{nombre}:{tok.start[0]} comentario"
        else:
            lineas_encabezado.add(tok.start[0])
    if len(lineas_encabezado) > MAXIMO_ENCABEZADO:
        yield f"{nombre}:1 encabezado de {len(lineas_encabezado)} líneas (máximo {MAXIMO_ENCABEZADO})"
    for nodo in ast.walk(arbol):
        if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and ast.get_docstring(nodo) is not None:
            if not {_nombre_decorador(d) for d in nodo.decorator_list} & DECORADORES_CON_DOCSTRING:
                yield f"{nombre}:{nodo.lineno} docstring de {nodo.name}"


def _problemas(ruta):
    return _problemas_de_texto(ruta.read_text(encoding="utf-8"), ruta.relative_to(RAIZ).as_posix())


def test_sin_comentarios_fuera_del_encabezado():
    problemas = [p for ruta in _archivos() for p in _problemas(ruta)]
    assert not problemas, "Comentarios fuera del encabezado (regla del repo):\n" + "\n".join(problemas[:50])


def _encabezado(lineas):
    return "".join(f"# linea {n}\n" for n in range(lineas)) + "import os\n"


def test_rechaza_un_encabezado_de_mas_de_ocho_lineas():
    assert list(_problemas_de_texto(_encabezado(9), "x.py")) == ["x.py:1 encabezado de 9 líneas (máximo 8)"]


def test_rechaza_un_docstring_de_modulo_de_mas_de_ocho_lineas():
    src = '"""Uno.\n\n' + "".join(f"linea {n}\n" for n in range(6)) + '"""\n\nimport os\n'
    assert list(_problemas_de_texto(src, "x.py")) == ["x.py:1 encabezado de 9 líneas (máximo 8)"]


def test_acepta_un_encabezado_de_ocho_lineas_y_directivas_aparte():
    src = "#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\n" + _encabezado(8)
    assert list(_problemas_de_texto(src, "x.py")) == []


def test_rechaza_un_comentario_fuera_del_encabezado():
    assert list(_problemas_de_texto("import os\n# suelto\n", "x.py")) == ["x.py:2 comentario"]
