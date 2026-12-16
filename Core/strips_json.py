"""
strips_json.py (v1.15, modo STRIPS)
JSON de un trabajo del modo STRIPS (estadio x campaña): todos los strips del estadio en un solo archivo, con la
misma estructura que el JSON de los System Files (bloque "archie", "fps", "config", "archivos_fuente", y por strip
"dimensiones_globales" + "zonas" con sus "elementos" como los lee render_rapido / After Effects).

Sirve para:
  - Importarlo en ARCHIE (📂 / soltarlo en la ventana): modo STRIPS, estadio, campaña, ELEMENTS, casillas del
    trabajo, strips marcados y el layout de cada strip tal cual (borrados, duplicados, congelados, reemplazos).
  - Importarlo en After Effects (ArchieToAE_v8.jsx): una comp por strip y su OUTPUT_<código>.

Estructura:
  {"archie": {"version", "mode": "STRIPS", "stadium", "campaign", "saved_at", "files": {...},
              "config": {"no_logos_entre_anims", "logo_under_encima"}},
   "proyecto": "STRIPS", "fps", "config": {...}, "archivos_fuente": {...},
   "strips": [{"id", "code", "display", "label", "group", "width", "height", "duration", "fps", "codec",
               "codec_desc", "ext", "state", "file", "tile", "gap", "fit",
               "layout": {"items": [...], "bg_frozen", "custom", "bg_small"},   <- lo que restaura ARCHIE
               "dimensiones_globales", "zonas": {"STRIP": {...}}, "config", "bg_frozen", "bg_small",
               "duracion_forzada"}]}

v1.19 · BG SMALL: archivos "background_small" (opcional). Por strip, "bg_small" = si ese strip usa el BG SMALL como
fondo (su "archivos_fuente"."background" ya es el BG SMALL); layout."bg_small" = lo guardado (null = automático).
v1.19b · "bg_fit" por strip: "comp" (BG SMALL escalado al ancho y alto del strip) o "tile" (mosaico al alto del strip).
"""
import copy
import json
import os
import time
from collections import Counter

import strips_motor as sm
from strips_loader import nombre_archivo

MODO = "STRIPS"
SUFIJO = "STRIPS_ARCHIEtoAE"


def es_doc_strips(doc):
    if not isinstance(doc, dict):
        return False
    archie = doc.get("archie") if isinstance(doc.get("archie"), dict) else {}
    return str(archie.get("mode", "")).upper() == MODO or str(doc.get("proyecto", "")).upper() == MODO


def nombre_json(stadium, campaign):
    """<Estadio>_<Campaña>_STRIPS_ARCHIEtoAE.json (como los archivos de los strips: <Estadio>_<strip>_<Campaña>)."""
    return f"{nombre_archivo(stadium)}_{nombre_archivo(campaign or 'NO-CAMPAIGN')}_{SUFIJO}.json"


def nombre_render(stadium, spec, campaign):
    """Mismo nombre que pone la cola a cada strip (strips_panel.a_cola)."""
    return f"{nombre_archivo(stadium)}_{spec['file_tag']}_{nombre_archivo(campaign or 'NO-CAMPAIGN')}{spec['ext']}"


def _archivos(archivos):
    a = archivos or {}
    anims = [x for x in (a.get("anim_zones") or []) if x]
    return {"background": a.get("background"), "static_logo": a.get("static_logo"),
            "center_board": a.get("center_board"), "anim_zones": anims, "anim_zone": anims[0] if anims else None,
            "background_small": a.get("background_small")}   # v1.19


def _tri(v):
    """v1.19: None (automático) / True / False."""
    return None if v is None else bool(v)


def documento(stadium, campaign, archivos, specs, layouts, medidas, sin_logos=False, logo_encima=False,
              logo_under=False, version=""):
    """specs: strips del estadio a exportar (en el orden del sheet); layouts: id -> {"items", "bg_frozen", "custom"}.
    logo_under: el logo del trabajo es LOGO UNDER. Los strips sin layout no van."""
    files = _archivos(archivos)
    strips = []
    for s in specs:
        lay = layouts.get(s["id"])
        if not lay:
            continue
        items = lay.get("items") or []
        under = bool(logo_under) or sm.es_under(items)
        datos = sm.datos_render(s, items, medidas, files, lay.get("bg_frozen", False), logo_under=under,
                                logo_encima=logo_encima, bg_small=lay.get("bg_small"))
        geo = sm.geometria(int(s["width"]), int(s["height"]), items, medidas)
        strips.append({
            "id": s["id"], "code": s.get("code") or "", "display": s["display"], "label": s.get("label", ""),
            "group": s.get("group", ""), "file_tag": s.get("file_tag", ""),
            "width": int(s["width"]), "height": int(s["height"]), "duration": s["duration"], "fps": s["fps"],
            "codec": s.get("codec"), "codec_desc": s.get("codec_desc", ""), "ext": s.get("ext", ""),
            "codec_sheet": s.get("codec_sheet") or s.get("codec"), "nota_codec": s.get("nota_codec", ""),
            "state": s.get("estado", ""), "file": nombre_render(stadium, s, campaign),
            "tile": bool(s.get("tile")),   # v1.18: se repite contigua por el estadio (columna Tile = Y)
            "gap": round(float(geo["gap"]), 3), "fit": bool(geo["fit"]),
            "layout": {"items": copy.deepcopy(items), "bg_frozen": bool(lay.get("bg_frozen", False)),
                       "custom": bool(lay.get("custom", False)),
                       "bg_small": _tri(lay.get("bg_small"))},   # v1.19: null = automático
            "dimensiones_globales": datos["dimensiones_globales"], "zonas": datos["zonas"],
            "config": datos["config"], "bg_frozen": datos["bg_frozen"], "duracion_forzada": datos["duracion_forzada"],
            "bg_small": bool(datos.get("bg_small")),   # v1.19: este strip usa el BG SMALL como fondo
            "bg_fit": datos.get("bg_fit", "tile"),   # v1.19b: "comp" = fondo escalado al strip (FIT TO COMP), "tile" = mosaico
            # v1.16: versión de duración elegida para cada ELEMENT y su factor de tiempo (AE: stretch = 100 / factor)
            "archivos_fuente": datos["archivos_fuente"], "velocidad": datos.get("velocidad") or {},
            "remap": datos.get("remap"),
        })
    fps = Counter(st["fps"] for st in strips).most_common(1)[0][0] if strips else 25
    conf = {"logo_under": bool(logo_under), "logo_under_encima": bool(logo_under and logo_encima),
            "no_logos_entre_anims": bool(sin_logos)}
    return {
        "archie": {"version": version, "mode": MODO, "stadium": stadium, "campaign": campaign or "",
                   "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"), "files": files,
                   "config": {"no_logos_entre_anims": bool(sin_logos), "logo_under_encima": bool(logo_encima)}},
        "proyecto": MODO,
        "fps": fps,
        "config": conf,
        "archivos_fuente": files,
        "strips": strips,
    }


def escribir(doc, carpeta):
    os.makedirs(carpeta, exist_ok=True)
    path = os.path.join(carpeta, nombre_json(doc["archie"]["stadium"], doc["archie"]["campaign"]))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
    return path


def restaurar(doc, specs_estadio):
    """Lo que hay que poner en el trabajo al importar el JSON.
    -> {"stadium", "campaign", "files", "sin_logos", "logo_encima", "layouts": {id: layout}, "seleccion": set(ids),
        "no_encontrados": [displays del JSON que ya no están en el sheet]}"""
    if not es_doc_strips(doc):
        raise ValueError("This JSON is not an Archie STRIPS export.")
    archie = doc.get("archie") or {}
    por_id = {s["id"]: s for s in specs_estadio}
    por_display = {s["display"]: s for s in specs_estadio}
    layouts, seleccion, faltan = {}, set(), []
    for st in doc.get("strips") or []:
        spec = por_id.get(st.get("id")) or por_display.get(st.get("display"))
        if spec is None:
            faltan.append(st.get("display") or st.get("id") or "?")
            continue
        lay = st.get("layout") or {}
        layouts[spec["id"]] = {"items": copy.deepcopy(lay.get("items") or []),
                               "bg_frozen": bool(lay.get("bg_frozen", st.get("bg_frozen", False))),
                               "custom": bool(lay.get("custom", True)),
                               "bg_small": _tri(lay.get("bg_small"))}   # v1.19
        seleccion.add(spec["id"])
    cfg = archie.get("config") or {}
    top = doc.get("config") or {}
    return {
        "stadium": archie.get("stadium"), "campaign": archie.get("campaign") or "",
        "files": copy.deepcopy(archie.get("files") or doc.get("archivos_fuente") or {}),
        "sin_logos": bool(cfg.get("no_logos_entre_anims", top.get("no_logos_entre_anims", False))),
        "logo_encima": bool(cfg.get("logo_under_encima", top.get("logo_under_encima", False))),
        "layouts": layouts, "seleccion": seleccion, "no_encontrados": faltan,
    }
