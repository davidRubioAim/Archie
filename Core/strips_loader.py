"""
strips_loader.py (v1.12, modo STRIPS)
Carga los strips de la pestaña MASTER ATLAS (Strips) de la hoja máster (Atlas Venue Specs).

Columnas: A Club Name (celdas combinadas: una fila vacía hereda el estadio de la anterior), B Display,
E Duration (s), F FPS, G Width, H Height, I Codec, J Format, K Tile (v1.18). C/D (Preset) no se usan.

v1.18 · Tile (Y/N): "Y" = pantalla que se repite contigua por todo el estadio ([L+A]+[L+A]+...). Vacío o
cualquier otra cosa = N. El motor (strips_motor) la distribuye como unidad periódica.

Cada fila es un entregable distinto (también las "- N repetitions").
Estado de cada strip:
  - "missing": falta Duration / FPS / Width / Height / Codec / Format -> no se puede seleccionar
  - "too_tall": Height > 288 -> en rojo, no se puede seleccionar ni se renderiza
  - "ok": seleccionable (el amarillo "REVIEW" lo decide la distribución, no el sheet)

Codec / formato: "Any", "MP4 / MOV", "H.264 / H.265"... -> por defecto H.265 MP4 CBR 15 Mbps.
Si el sheet pide un codec concreto (Apple ProRes, ProRes 422LT, Animation, H.264...) se respeta.

Fuentes: Google Sheets (export CSV) -> Config/strips_cache.json (última descarga buena, modo offline).
Se puede cambiar la pestaña con STRIPS_SHEET_GID en Config/.env.
"""
import csv
import io
import json
import os
import re
import urllib.request

from log_utils import debug, log_error

SHEET_CSV_URL = "https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"
DEFAULT_SHEET_ID = "15hfgbbpTAd06OEmSR6Zpad3-xjgN_CiSuLtnS5-ExL0"   # AIM Sport - Atlas Venue Specs
DEFAULT_STRIPS_GID = "370083888"                                  # MASTER ATLAS (Strips)
CACHE_FILE = "strips_cache.json"
FETCH_TIMEOUT = 8

MAX_HEIGHT = 288          # strips más altos: rojo, no se renderizan

ST_OK, ST_MISSING, ST_TOO_TALL = "ok", "missing", "too_tall"

# Codec por defecto (cuando el sheet no pide uno concreto)
DEFAULT_CODEC = "H.265"
DEFAULT_EXT = ".mp4"
DEFAULT_BITRATE = "15000k"   # CBR, target 15 Mbps

_REPS = re.compile(r"\s*-\s*(\d+)\s*repetitions?\s*$", re.IGNORECASE)
_MULT = re.compile(r"\s*\((?:each|x\s*\d+)\)\s*$", re.IGNORECASE)
_CODE = re.compile(r"\(([A-Z0-9][A-Z0-9/ +.-]{0,9})\)\s*$")


# ---------------------------------------------------------------- utilidades
def _clean(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _norm(text):
    return _clean(text).lower()


def _num(value):
    """'17,408' / '17408' / '15' / '29.97' -> número | None"""
    s = _clean(value).replace(",", "")
    if not s or s == "-":
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return int(v) if v == int(v) else v


def nombre_archivo(text):
    """Texto apto para nombre de archivo / carpeta (Windows)."""
    s = re.sub(r'[<>:"/\\|?*()\[\]]+', "-", _clean(text))
    s = re.sub(r"[\s-]+", "-", s).strip("-. ")
    return s or "strip"


# ---------------------------------------------------------------- codec
H264_MAX_LADO = 16384   # libx264 / H.264: "invalid width x height" por encima (y GPU H.264 >4096)
NOTA_H265 = "H.264 max 16384 px -> H.265"


def ajustar_codec(s):
    """v1.15: un strip H.264 con un lado > 16384 px es imposible en H.264: se codifica en H.265 (MP4, CBR igual).
    Marca el strip con 'codec_sheet' (lo que pide el sheet) y 'nota_codec'. Devuelve True si lo cambió."""
    if s.get("codec") != "H.264" and s.get("codec_sheet") != "H.264":
        return False
    if max(int(s.get("width") or 0), int(s.get("height") or 0)) <= H264_MAX_LADO:
        return False
    if s.get("codec") == "H.264":
        s["codec_sheet"] = "H.264"
        s["codec"] = "H.265"
        s["nota_codec"] = NOTA_H265
        s["codec_desc"] = f"{(s.get('codec_desc') or 'H.264').replace('H.264', 'H.265')} ({NOTA_H265})"
    return True


def ajustar_codecs(estadios, log=None):
    """ajustar_codec en todos los strips (sheet o caché). Devuelve los avisos."""
    avisos = []
    for nombre, strips in (estadios or {}).items():
        for s in strips:
            if ajustar_codec(s):
                avisos.append(f"{nombre} - {s['display']} ({s['width']}x{s['height']}): {NOTA_H265}")
    for a in avisos:
        if log:
            log(f"  [STRIPS] {a}")
    return avisos


def resolver_codec(codec_txt, formato_txt):
    """(codec, ext, descripción) a partir de las columnas I / J del sheet.
    codec: "H.265" | "H.264" | "PRORES_HQ" | "PRORES_LT" | "PRORES_422" | "ANIMATION"."""
    c = _norm(codec_txt)
    f = _norm(formato_txt)
    pide_mov = "mov" in f and "mp4" not in f
    pide_mp4 = "mp4" in f and "mov" not in f

    if "animation" in c or "qtrle" in c:
        codec = "ANIMATION"
    elif "prores" in c:
        if "lt" in c:
            codec = "PRORES_LT"
        elif "hq" in c:
            codec = "PRORES_HQ"
        elif "422" in c:
            codec = "PRORES_422"
        else:
            codec = "PRORES_HQ"   # "Apple ProRes" sin más: 422 HQ
    elif ("265" in c or "hevc" in c) and "264" in c:
        codec = DEFAULT_CODEC      # "H.264 / H.265": se acepta cualquiera -> el de por defecto
    elif "265" in c or "hevc" in c:
        codec = "H.265"
    elif "264" in c:
        codec = "H.264"
    else:
        codec = DEFAULT_CODEC      # "Any" o algo que no se reconoce

    if codec in ("ANIMATION", "PRORES_LT", "PRORES_HQ", "PRORES_422"):
        ext = ".mov"               # ProRes / Animation solo van en MOV
    elif pide_mov:
        ext = ".mov"
    elif pide_mp4:
        ext = ".mp4"
    else:
        ext = DEFAULT_EXT
    desc = {"H.265": "H.265 CBR 15 Mbps", "H.264": "H.264 CBR 15 Mbps", "PRORES_HQ": "ProRes 422 HQ",
            "PRORES_LT": "ProRes 422 LT", "PRORES_422": "ProRes 422", "ANIMATION": "Animation"}[codec]
    return codec, ext, f"{desc} · {ext[1:].upper()}"


# ---------------------------------------------------------------- nombres
def codigo_display(display):
    """Identificativo corto del display para los rótulos y el nombre del archivo.
    'TGI - 1st/2nd Row Touch Line (TL)' -> 'TL' · 'Row 1 Touchline (C) - 2 repetitions' -> 'C' (las repeticiones
    van aparte). Sin código entre paréntesis -> None."""
    base = _MULT.sub("", _REPS.sub("", _clean(display)))
    m = _CODE.search(base)
    return m.group(1).strip() if m else None


def repeticiones(display):
    m = _REPS.search(_clean(display))
    return int(m.group(1)) if m else 1


def _base_display(display):
    return _MULT.sub("", _REPS.sub("", _clean(display))).strip()


def _prefijo(display):
    base = _base_display(display)
    return base.split(" - ", 1)[0].strip() if " - " in base else None


# ---------------------------------------------------------------- parseo
def _columnas(header):
    norm = [_norm(h) for h in header]

    def idx(*nombres, defecto=None):
        for n in nombres:
            if n in norm:
                return norm.index(n)
        for i, h in enumerate(norm):
            if any(h.startswith(n) for n in nombres):
                return i
        return defecto

    return {
        "club": idx("club name", "club", defecto=0),
        "display": idx("display", defecto=1),
        "duration": idx("duration (s)", "duration", defecto=4),
        "fps": idx("fps", defecto=5),
        "width": idx("width", defecto=6),
        "height": idx("height", defecto=7),
        "codec": idx("codec", defecto=8),
        "format": idx("format", defecto=9),
        "tile": idx("tile", "tileable", defecto=None),   # v1.18: sin columna -> N
    }


def es_tile(valor):
    """v1.18: 'y' / 'yes' / 'si' / 'true' / '1' -> True. Vacío o cualquier otra cosa -> False (N)."""
    return _norm(valor) in ("y", "yes", "s", "si", "sí", "true", "1", "x")


def parse_rows(rows):
    """Filas CSV -> {estadio: [strip, ...]} en el orden del sheet. Avisos en la segunda posición."""
    avisos = []
    h_idx = next((i for i, r in enumerate(rows[:15])
                  if any(_norm(c) == "display" for c in r) and any(_norm(c).startswith("club") for c in r)), None)
    if h_idx is None:
        raise ValueError("No se encuentra la cabecera (Club Name / Display) en la pestaña de strips")
    col = _columnas(rows[h_idx])

    def celda(r, k):
        i = col[k]
        return r[i] if i is not None and i < len(r) else ""

    estadios = {}
    actual = None
    for n, r in enumerate(rows[h_idx + 1:], start=h_idx + 2):
        club = _clean(celda(r, "club"))
        display = _clean(celda(r, "display"))
        if club:
            actual = club
        if not display or not actual:
            continue
        spec = {
            "duration": _num(celda(r, "duration")),
            "fps": _num(celda(r, "fps")),
            "width": _num(celda(r, "width")),
            "height": _num(celda(r, "height")),
            "codec_txt": _clean(celda(r, "codec")),
            "format_txt": _clean(celda(r, "format")),
        }
        faltan = [nombre for nombre, k in (("Duration", "duration"), ("FPS", "fps"), ("Width", "width"),
                                          ("Height", "height"), ("Codec", "codec_txt"), ("Format", "format_txt"))
                  if not spec[k]]
        if spec["width"] and spec["width"] < 2 or spec["height"] and spec["height"] < 2:
            faltan.append("Size")
        if faltan:
            estado = ST_MISSING
        elif spec["height"] > MAX_HEIGHT:
            estado = ST_TOO_TALL
        else:
            estado = ST_OK
        codec, ext, desc = resolver_codec(spec["codec_txt"], spec["format_txt"])
        estadios.setdefault(actual, []).append({
            "stadium": actual, "display": display, "row": n,
            "code": codigo_display(display), "reps": repeticiones(display), "prefix": _prefijo(display),
            **spec, "codec": codec, "ext": ext, "codec_desc": desc,
            "estado": estado, "faltan": faltan,
            "tile": es_tile(celda(r, "tile")),   # v1.18
        })
    for nombre, strips in estadios.items():
        _asignar_grupos(strips)
        _asignar_ids(nombre, strips)
    avisos += ajustar_codecs(estadios)
    return estadios, avisos


def _asignar_ids(estadio, strips):
    """id estable (estadio + display) y etiqueta única por estadio para rótulos / nombres de archivo.
    Sin código entre paréntesis la etiqueta es el display (sin el prefijo del grupo)."""
    usados = {}
    for s in strips:
        s["id"] = f"{estadio}::{s['display']}"
        base = _base_display(s["display"])
        if s.get("group") and base.startswith(s["group"] + " - "):
            base = base[len(s["group"]) + 3:]
        etiqueta = s["code"] or base
        if s["reps"] > 1:
            etiqueta = f"{etiqueta} x{s['reps']}"
        clave = etiqueta.lower()
        usados[clave] = usados.get(clave, 0) + 1
        if usados[clave] > 1:
            etiqueta = f"{etiqueta} ({usados[clave]})"
        s["label"] = etiqueta
        completo = s["code"] or _base_display(s["display"])   # el archivo lleva también el grupo
        if s["reps"] > 1:
            completo = f"{completo} x{s['reps']}"
        if usados[clave] > 1:
            completo = f"{completo} {usados[clave]}"
        s["file_tag"] = nombre_archivo(completo)


def _asignar_grupos(strips):
    """Grupo del panel de checkboxes: el prefijo "Proveedor - ..." si se repite en el estadio (TGI, Tecnovision,
    Live Domination...). El resto va sin grupo ("")."""
    cuenta = {}
    for s in strips:
        if s["prefix"]:
            base = _base_display(s["display"])
            cuenta.setdefault(s["prefix"], set()).add(base)
    for s in strips:
        p = s["prefix"]
        s["group"] = p if p and len(cuenta.get(p, ())) >= 2 else ""


# ---------------------------------------------------------------- carga
def fetch_rows(sheet_id, gid):
    url = SHEET_CSV_URL.format(sheet_id=sheet_id, gid=gid)
    with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT) as resp:
        raw = resp.read().decode("utf-8-sig")
    return list(csv.reader(io.StringIO(raw)))


def cargar_strips(config_dir, log=print):
    """{estadio: [strips]}, fuente ("sheets" | "cache" | "none")."""
    sheet_id = os.getenv("STADIUM_SHEET_ID") or DEFAULT_SHEET_ID
    gid = os.getenv("STRIPS_SHEET_GID") or DEFAULT_STRIPS_GID
    cache = os.path.join(config_dir, CACHE_FILE)
    try:
        estadios, avisos = parse_rows(fetch_rows(sheet_id, gid))
        if not estadios:
            raise ValueError("la pestaña de strips no tiene filas")
        try:
            os.makedirs(config_dir, exist_ok=True)
            with open(cache, "w", encoding="utf-8") as f:
                json.dump(estadios, f, ensure_ascii=False, indent=1)
        except Exception as e:
            log_error(f"Strips: no se pudo guardar la caché: {e}")
        n = sum(len(v) for v in estadios.values())
        log(f"  [STRIPS] {len(estadios)} estadios, {n} strips (Google Sheets)")
        for a in avisos:
            if NOTA_H265 in a:
                log(f"  [STRIPS] {a}")
        return estadios, "sheets"
    except Exception as e:
        log_error(f"Strips: no se pudo leer el sheet ({e}); se usa la caché")
    try:
        with open(cache, "r", encoding="utf-8") as f:
            estadios = json.load(f)
        log(f"  [STRIPS] {len(estadios)} estadios (caché offline)")
        ajustar_codecs(estadios, log)   # v1.15: cachés guardadas antes del ajuste H.264 -> H.265
        return estadios, "cache"
    except Exception as e:
        log_error(f"Strips: sin caché ({e})")
    return {}, "none"


def seleccionables(strips):
    return [s for s in strips if s["estado"] == ST_OK]


if __name__ == "__main__":   # prueba: python Core\strips_loader.py
    data, fuente = cargar_strips(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "Config"))
    for est, lista in data.items():
        print(f"\n{est}")
        for s in lista:
            extra = f"(missing: {', '.join(s['faltan'])})" if s["faltan"] else s["estado"]
            print(f"  [{s['group'] or '-'}] {'T' if s.get('tile') else ' '} {s['label']:<22} {s['width']}x{s['height']}  {s['codec_desc']:<26} {extra}")
