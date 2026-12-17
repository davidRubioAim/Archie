"""
manifests.py (v1.20)
Casos CUSTOM: estadios cuyo System File no sigue el estándar de la hoja (Canvas Width - Canvas Mask, filas apiladas).

En la hoja (MASTER ATLAS) se marcan con la palabra CUSTOM en CANVAS MASK y/o OFFSET X / OFFSET Y. De la hoja se
respetan Canvas Width / Canvas Height (y Goal Position, Duration, FPS, Mapping...). Cómo se pinta el strip en el
System File y las zonas del perímetro salen de un MANIFEST JSON, el mismo que usa la otra tool de render
(job manifest: flow_blocks, inputs con crop / pad, cabinet_height...). Así se reutiliza el trabajo.

Carpeta: Config/manifests/ (la de la versión y la local; la local gana si un archivo se llama igual).
  <id>.json              manifest tal cual sale de la otra tool (no se edita para Archie)
  _estadios.json         qué manifest usa cada fila CUSTOM de la hoja (+ extras solo de Archie):
      {
        "TSG Hoffenheim": {"manifest": "hoffenheim-test-2"},
        "FC Luzern - TV OFF (VIP)": {"manifest": "luzern-tv-off",
                                     "pads_negros": false,                 # opcional (por defecto false)
                                     "zonas_negras_extra": [[0, 120]]}     # opcional, px del strip
      }
      Un valor de texto vale como atajo: "TSG Hoffenheim": "hoffenheim-test-2".
  También vale escribir el id en la celda de la hoja: "CUSTOM: hoffenheim-test-2".

Del manifest se usa:
  inputs (en orden)   -> el strip: Width = suma de los width; cada input es un tramo del perímetro.
                         inputs con "active": false -> zonas negras (no se pinta contenido).
                         pad (left/right) -> zonas negras solo con "pads_negros": true en _estadios.json: en la otra
                         tool el pad es relleno del vídeo de entrada (p. ej. el TL de 17088 en un TL de 18240), no
                         LED apagado, y el motor de Archie no esquiva zonas negras interiores.
                         4 inputs = GL | TL | TL | GL · 5 = GL | TL | CB | TL | GL · 3 = GL | TL | GL
                         -> Goal Line Size (y Center Board Width con 5). Con otro número se queda lo de la hoja.
  flow_blocks         -> tramos del System File: el strip corre fila a fila (alto = cabinet_height) dentro de
                         cada bloque, hasta max_rows, y sigue en el siguiente bloque.
  cabinet_height      -> alto del strip (Height / Cabinet Height).
  canvas_mask         -> px que no se usan al final de cada fila de un bloque (como Canvas Mask en la hoja).
  offset [x, y]       -> desplaza todos los tramos en el lienzo.
  canvas_width/height -> solo se comprueban: manda la hoja.
crop / file / preset / webhook... son de la otra tool y Archie no los usa.

El resultado es el mismo "Edge Case" de siempre (edge_cases.py): {tramos, zonas_negras, goal_position, ...}, así que
app, cola, CAMPAIGNS, worker, renders y JSON de AE no cambian.
"""
import json
import os
import re

MANIFEST_DIR = "manifests"
INDICE = "_estadios.json"
CUSTOM_RE = re.compile(r"\bCUSTOM\b\s*(?:[:=\-]\s*([\w.\-]+))?", re.IGNORECASE)


# ---------------------------------------------------------------- hoja

def custom_de_celdas(*celdas):
    """(es_custom, id_manifest | None) de las celdas Canvas Mask / Offset X / Offset Y."""
    es, mid = False, None
    for c in celdas:
        m = CUSTOM_RE.search(str(c or ""))
        if m:
            es = True
            mid = mid or m.group(1)
    return es, mid


# ---------------------------------------------------------------- carga

def _int(v, defecto=0):
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return defecto


def _leer(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def cargar_manifests(dirs, log=print):
    """-> (manifests {id: doc}, indice {nombre_estadio: {manifest, ...}}). Carpetas en orden: las últimas ganan."""
    manifests, indice = {}, {}
    for base in dirs:
        carpeta = os.path.join(base, MANIFEST_DIR)
        if not os.path.isdir(carpeta):
            continue
        for nombre in sorted(os.listdir(carpeta)):
            path = os.path.join(carpeta, nombre)
            if not nombre.lower().endswith(".json") or nombre.startswith("."):
                continue
            try:
                doc = _leer(path)
            except Exception as e:
                log(f"  [MANIFEST] {path} no se pudo leer ({e}); se ignora.")
                continue
            if nombre == INDICE:
                for est, v in (doc or {}).items():
                    if est.startswith("_"):
                        continue
                    indice[est] = {"manifest": v} if isinstance(v, str) else dict(v or {})
                continue
            if nombre.startswith("_"):
                continue
            mid = os.path.splitext(nombre)[0]
            doc["_archivo"] = path
            manifests[mid] = doc
            if doc.get("id") and doc["id"] != mid:
                manifests.setdefault(str(doc["id"]), doc)   # se encuentra por nombre de archivo o por id
    return manifests, indice


def nombres_indice(dirs):
    """Estadios que aparecen en _estadios.json (sin leer los manifests)."""
    out = set()
    for base in dirs:
        try:
            out.update(k for k in _leer(os.path.join(base, MANIFEST_DIR, INDICE)) if not k.startswith("_"))
        except (OSError, ValueError, AttributeError):
            pass
    return out


# ---------------------------------------------------------------- geometría

def strip_de_inputs(manifest):
    """inputs -> ([{"id", "x0", "w", "active"}], zonas_pad [[a, b]], zonas_inactivas [[a, b]])."""
    segs, pads, inactivas = [], [], []
    x = 0
    for zid, inp in (manifest.get("inputs") or {}).items():
        w = _int((inp or {}).get("width"))
        if w <= 0:
            raise ValueError(f"input {zid} sin width")
        activo = (inp or {}).get("active", True) is not False
        segs.append({"id": zid, "x0": x, "w": w, "active": activo})
        pad = (inp or {}).get("pad") or {}
        izq, der = _int(pad.get("left")), _int(pad.get("right"))
        if izq > 0:
            pads.append([x, x + min(izq, w)])
        if der > 0:
            pads.append([x + w - min(der, w), x + w])
        if not activo:
            inactivas.append([x, x + w])
        x += w
    if not segs:
        raise ValueError("el manifest no tiene inputs")
    return segs, pads, inactivas


def zonas_perimetro(segs):
    """(Goal Line Size, Center Board Width) según el número de inputs, o (None, None) si no encaja."""
    w = [s["w"] for s in segs]
    if len(w) == 3:          # GL | TL | GL
        return w[0], 0
    if len(w) == 4:          # GL | TL izq | TL der | GL
        return w[0], 0
    if len(w) == 5:          # GL | TL | CB | TL | GL
        return w[0], w[2]
    return None, None


def tramos_flow(manifest, w_total, cab_h):
    """flow_blocks -> [[x_ini, x_fin, x_lienzo, y_lienzo], ...]. ValueError si el strip no cabe en los bloques."""
    mask = max(0, _int(manifest.get("canvas_mask")))
    off = manifest.get("offset") or [0, 0]
    ox, oy = _int(off[0] if len(off) > 0 else 0), _int(off[1] if len(off) > 1 else 0)
    tramos, s = [], 0
    for i, b in enumerate(manifest.get("flow_blocks") or [], start=1):
        ancho = _int(b.get("width")) - mask
        filas = _int(b.get("max_rows"), 1)
        if ancho <= 0 or filas <= 0:
            raise ValueError(f"flow_block {i} sin ancho útil o sin filas")
        for r in range(filas):
            if s >= w_total:
                break
            e = min(w_total, s + ancho)
            tramos.append([s, e, _int(b.get("x")) + ox, _int(b.get("y")) + r * cab_h + oy])
            s = e
    if not tramos:
        raise ValueError("el manifest no tiene flow_blocks")
    if s < w_total:
        raise ValueError(f"los flow_blocks solo dan para {s} px de {w_total}")
    return tramos


def _unir(zonas):
    out = []
    for a, b in sorted([int(a), int(b)] for a, b in zonas if int(b) > int(a)):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


# ---------------------------------------------------------------- perfil

def aplicar_manifest(nombre, perfil, manifest, extra=None, log=print):
    """Perfil de la hoja + manifest -> perfil con "Edge Case". Devuelve el perfil nuevo (ValueError si no vale)."""
    extra = extra or {}
    mid = str(manifest.get("id") or os.path.splitext(os.path.basename(manifest.get("_archivo", "")))[0])
    avisos = []
    segs, pads, inactivas = strip_de_inputs(manifest)
    w_total = segs[-1]["x0"] + segs[-1]["w"]
    cab_h = _int(manifest.get("cabinet_height")) or _int(perfil.get("Cabinet Height")) or _int(perfil.get("Height"))
    if cab_h <= 0:
        raise ValueError("sin cabinet_height")

    p = dict(perfil)
    for clave, valor in (("Width", w_total), ("Cabinet Height", cab_h)):
        if _int(p.get(clave)) not in (0, valor):
            avisos.append(f"{clave} de la hoja {p.get(clave)} -> {valor} del manifest")
        p[clave] = valor
    p["Height"] = cab_h if not p.get("Amplify") else p.get("Height") or cab_h

    gl, cb = zonas_perimetro(segs)
    if gl is not None:
        for clave, valor in (("Goal Line Size", gl), ("Center Board Width", cb)):
            if _int(p.get(clave)) != valor:
                avisos.append(f"{clave} de la hoja {p.get(clave)} -> {valor} del manifest")
            p[clave] = valor
        if len(segs) >= 4 and segs[-1]["w"] != gl:
            avisos.append(f"Goal Lines distintas en el manifest ({gl} / {segs[-1]['w']}); se usa {gl}")

    sys_w, sys_h = _int(p.get("Canvas Width")), _int(p.get("Canvas Height"))
    for clave, mk in (("Canvas Width", "canvas_width"), ("Canvas Height", "canvas_height")):
        if manifest.get(mk) not in (None, "") and _int(manifest.get(mk)) != _int(p.get(clave)):
            avisos.append(f"{mk} del manifest {manifest.get(mk)} distinto de la hoja {p.get(clave)}; manda la hoja")

    tramos = tramos_flow(manifest, w_total, cab_h)
    for t in tramos:
        if t[2] + (t[1] - t[0]) > sys_w or t[3] + cab_h > sys_h:
            avisos.append(f"tramo {t} se sale del lienzo {sys_w}x{sys_h}, se recorta")
            break

    negras = list(inactivas)
    if extra.get("pads_negros", False):
        negras += pads
    for z in extra.get("zonas_negras_extra") or []:
        a, b = sorted(_int(v) for v in z[:2])
        negras.append([max(0, a), min(w_total, b)])
    negras = _unir(negras)

    gp = extra.get("goal_position", p.get("Goal Position"))
    gp = _int(gp) if gp not in (None, "", 0, "0") else None

    p["Canvas Mask"] = 0
    p["Offset X"] = 0
    p["Offset Y"] = 0
    p.pop("Mega Strip", None)   # el reparto lo dan los tramos
    p["Manifest"] = mid
    p["Edge Case"] = {
        "nombre": nombre,
        "origen": "manifest",
        "manifest": mid,
        "zonas_negras": negras,
        "tramos": tramos,
        "goal_position": gp,
        "inputs": [{k: s[k] for k in ("id", "x0", "w", "active")} for s in segs],
    }
    for a in avisos:
        log(f"  [MANIFEST] {nombre} ({mid}): {a}")
    return p


def resolver_custom(stadiums, custom, dirs, log=print):
    """Aplica el manifest a cada fila CUSTOM de la hoja. custom = {nombre: id_de_la_celda | None}.
    -> (stadiums, {nombre: motivo} de los CUSTOM que no se han podido resolver)."""
    if not custom:
        return stadiums, {}
    manifests, indice = cargar_manifests(dirs, log)
    out, sin_manifest, usados = dict(stadiums), {}, []
    for nombre, mid_celda in custom.items():
        if nombre not in out:
            continue
        extra = indice.get(nombre) or {}
        mid = mid_celda or extra.get("manifest")
        doc = manifests.get(str(mid)) if mid else None
        if doc is None:
            sin_manifest[nombre] = (f"falta Config/{MANIFEST_DIR}/{mid}.json" if mid
                                    else f"sin entrada en Config/{MANIFEST_DIR}/{INDICE}")
            continue
        try:
            out[nombre] = aplicar_manifest(nombre, out[nombre], doc, extra, log)
            usados.append(f"{nombre} <- {mid}")
        except (ValueError, TypeError, KeyError, IndexError) as e:
            sin_manifest[nombre] = f"manifest {mid} no válido: {e}"
    if usados:
        log("  [MANIFEST] System File desde manifest: " + ", ".join(usados))
    return out, sin_manifest
