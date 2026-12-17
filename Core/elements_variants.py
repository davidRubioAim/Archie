"""
elements_variants.py (v0.87)
Búsqueda "inteligente" de ELEMENTS para el worker: subcarpetas y versiones de campaña (C1, C2, C3...).

nas_campaigns.inspeccionar solo mira los .mov sueltos en <CÓDIGO>\\Output\\Elements. Aquí además:
  - Se entra en las subcarpetas de Elements (hasta MAX_DEPTH niveles), p.ej. Elements\\SO_Just_Eat_C1\\.
    Se ignoran la carpeta Archie (arquitecturas guardadas) y las que empiezan por . _ $ # o se llaman OLD/Archive.
  - Cada archivo se asigna a una VERSIÓN:
        1. un token Cn en el nombre        JETX-UEFA-260501_C1_LOGO_FIXED.mov       -> C1
        2. si no, un Cn en la subcarpeta   Elements\\SO_Just_Eat_C2\\LOGO.mov        -> C2
        3. si no, el nombre de la subcarpeta                                        -> SO_Just_Eat
        4. si está suelto en Elements                                              -> "" (común)
  - Los archivos comunes ("") completan lo que falte en cada versión (p.ej. un BG compartido por C1 y C2).
    Si solo hay comunes, hay una única versión "" (el caso de siempre).
  - Cada versión se clasifica igual que en Archie: ANIM (todas), LOGO / BG / CB (uno; si hay varios -> revisar).
  - v0.97 (idiomas=True, lo usa la pestaña CAMPAIGNS): un idioma en el nombre (..._ANIM_SPANISH, ..._ANIM_INGLES)
    separa variantes dentro de cada versión ("C1 SPANISH", "C1 ENGLISH"); los archivos sin idioma de esa versión
    (LOGO, BG...) completan cada idioma. Sinónimos agrupados: INGLES = ENGLISH = ENG, ESPANOL = SPANISH = ESP...

Resultado:
  {"status": no_nas | not_found | found, "path": carpeta Elements,
   "variants": [{"key": "C1", "status": ready|incomplete|review, "files", "missing", "ambiguous", "dir"}]}
"""
import os
import re

from auto_import import detectar_tipo, EXTENSIONES_ELEMENTS, _tokens
from duraciones import representantes, carpeta_duracion  # v1.16 · v1.21: carpetas de duración
from nas_campaigns import REQUIRED, UNICOS, ST_NO_NAS, ST_NOT_FOUND, ST_INCOMPLETE, ST_REVIEW, ST_READY, _isdir_timeout

ST_FOUND = "found"
MAX_DEPTH = 3
IGNORAR = {"ARCHIE", "OLD", "ARCHIVE", "BACKUP", "TEMP", "TMP"}
VERSION_RE = re.compile(r"(?:^|[^A-Z0-9])C(\d{1,2})(?![0-9A-Z])")
# v0.97: palabra del nombre -> idioma. Sin EN / ES / DE: en castellano son preposiciones ("FONDO_EN_MOVIMIENTO").
IDIOMAS = {
    "SPANISH": "SPANISH", "ESPANOL": "SPANISH", "CASTELLANO": "SPANISH", "ESP": "SPANISH", "SPA": "SPANISH",
    "ENGLISH": "ENGLISH", "INGLES": "ENGLISH", "ENG": "ENGLISH", "UK": "ENGLISH",
    "FRENCH": "FRENCH", "FRANCES": "FRENCH", "FRA": "FRENCH", "FR": "FRENCH",
    "PORTUGUESE": "PORTUGUESE", "PORTUGUES": "PORTUGUESE", "POR": "PORTUGUESE", "PT": "PORTUGUESE",
    "ITALIAN": "ITALIAN", "ITALIANO": "ITALIAN", "ITA": "ITALIAN",
    "GERMAN": "GERMAN", "ALEMAN": "GERMAN", "DEU": "GERMAN", "GER": "GERMAN",
    "CATALAN": "CATALAN", "CATALA": "CATALAN", "CAT": "CATALAN",
    "BASQUE": "BASQUE", "EUSKERA": "BASQUE", "GALICIAN": "GALICIAN", "GALLEGO": "GALICIAN",
    "ARABIC": "ARABIC", "ARABE": "ARABIC", "DUTCH": "DUTCH", "NEERLANDES": "DUTCH",
}


def idioma_de(nombre):
    for t in _tokens(nombre):
        if t in IDIOMAS:
            return IDIOMAS[t]
    return None


def _version_de(texto):
    m = VERSION_RE.search(texto.upper())
    return f"C{int(m.group(1))}" if m else None


def _orden(key):
    m = re.fullmatch(r"C(\d+)", key or "")
    return (0, int(m.group(1)), "") if m else (1, 0, key or "")


def _listar(ed):
    """[(ruta, carpeta relativa)] de los .mov de Elements y sus subcarpetas."""
    out = []

    def rec(path, rel, depth):
        try:
            entradas = list(os.scandir(path))
        except OSError:
            return
        for e in entradas:
            if e.name.startswith((".", "_", "$", "#")):
                continue
            if e.is_dir():
                if depth < MAX_DEPTH and e.name.strip().upper() not in IGNORAR:
                    rec(e.path, os.path.join(rel, e.name) if rel else e.name, depth + 1)
            elif e.name.lower().endswith(EXTENSIONES_ELEMENTS):
                out.append((e.path, rel))
    rec(ed, "", 1)
    return out


def _clasificar(paths):
    por_tipo = {"anim_zone": [], "static_logo": [], "background": [], "center_board": [], "background_small": []}
    for p in sorted(paths, key=lambda x: os.path.basename(x).lower()):
        t = detectar_tipo(p)
        if t in por_tipo:
            por_tipo[t].append(p)
    # v1.16: versiones de duración del mismo ELEMENT (10 / 15 / 20 / 30 s) = uno solo (no 4 ANIMs, no LOGO ambiguo)
    return {t: representantes(lst) for t, lst in por_tipo.items()}


def _variante(key, por_tipo, carpeta):
    anims = por_tipo["anim_zone"]
    files = {"anim_zones": anims or [None], "anim_zone": anims[0] if anims else None,
             "static_logo": None, "background": None, "center_board": None, "background_small": None}
    ambiguous = []
    for t in UNICOS:   # v1.19: + BG SMALL (opcional: si falta, la campaña no pasa a incomplete)
        if len(por_tipo[t]) == 1:
            files[t] = por_tipo[t][0]
        elif len(por_tipo[t]) > 1:
            ambiguous.append(t)
    missing = [t for t in REQUIRED if not por_tipo[t]]
    status = ST_INCOMPLETE if missing else (ST_REVIEW if ambiguous else ST_READY)
    return {"key": key, "status": status, "files": files, "missing": missing, "ambiguous": ambiguous,
            "dir": carpeta}


def inspeccionar_variantes(nas, code, idiomas=False):
    base = nas.inspeccionar(code)          # resuelve la carpeta (reescanea el índice si hace falta) y el NAS
    res = {"status": base["status"], "path": base.get("path") or "", "variants": []}
    if base["status"] == ST_NO_NAS:
        return res
    ed = nas.elements_dir(code) if nas.carpeta(code) else None
    if not ed or not _isdir_timeout(ed):
        res["status"] = ST_NOT_FOUND
        return res
    res["path"] = ed

    grupos, carpetas = {}, {}          # (versión, idioma) -> rutas · versión -> carpeta
    for path, rel in _listar(ed):
        if detectar_tipo(path) is None:
            continue
        # v1.21: las carpetas que son solo una duración (Elements\\10, Elements\\15s...) no son versiones de
        # campaña: sus archivos son versiones de duración del mismo ELEMENT (las agrupa duraciones).
        partes = [x for x in rel.split(os.sep) if x and carpeta_duracion(x) is None] if rel else []
        rel_v = os.sep.join(partes)
        ver = _version_de(os.path.basename(path)) or (_version_de(rel_v) if rel_v else None) or \
            (partes[0] if partes else "")
        lang = idioma_de(os.path.basename(path)) if idiomas else None
        grupos.setdefault((ver, lang), []).append(path)
        carpetas.setdefault(ver, os.path.join(ed, rel_v) if rel_v else ed)
    if not grupos:
        res["status"] = ST_NOT_FOUND
        return res

    def completar(propios, *fuentes):
        """Lo que la variante no tiene lo ponen los archivos comunes (de su versión y después los sueltos)."""
        for fuente in fuentes:
            for t, lst in _clasificar(fuente).items():
                if not propios[t]:
                    propios[t] = list(lst)
        return propios

    versiones = sorted({v for v, _ in grupos if v}, key=_orden) or [""]
    for ver in versiones:
        langs = sorted({l for (v, l) in grupos if l and v in (ver, "")})
        for lang in langs or [None]:
            propios = _clasificar(grupos.get((ver, lang), []) + (grupos.get(("", lang), []) if ver and lang else []))
            comunes_ver = grupos.get((ver, None), []) if lang else []
            comunes = grupos.get(("", None), []) if ver else []
            completar(propios, comunes_ver, comunes)
            key = " ".join(x for x in (ver, lang) if x)
            res["variants"].append(_variante(key, propios, carpetas.get(ver, ed)))
    res["status"] = ST_FOUND
    return res
