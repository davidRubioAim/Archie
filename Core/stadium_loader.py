"""
stadium_loader.py
Carga la librería de estadios desde la hoja máster de Google Sheets (Atlas Venue Specs)
y la devuelve con la MISMA estructura que stadium_library.json, para que app.py,
batch_manager.py y queue_manager.py no necesiten cambios.

Orden de fuentes:
  1. Google Sheets (export CSV)          -> si OK, se guarda en caché
  2. Config/stadium_cache.json           -> última descarga buena (modo offline)
  3. Config/stadium_library.json         -> JSON legacy, por si acaso
  4. Perfil "Custom" mínimo hardcodeado

v1.20: filas CUSTOM (CANVAS MASK / OFFSET X / OFFSET Y = "CUSTOM"): el System File y las zonas salen de un
MANIFEST JSON (Config/manifests/, ver manifests.py). Canvas Width / Canvas Height siguen saliendo de la hoja.

v0.52: después, Config/stadium_overrides.json (edge cases: Hoffenheim...) sustituye el perfil de esos
estadios, venga de donde venga el resto. La hoja no se toca. Ver edge_cases.py.

Configuración: usa DEFAULT_SHEET_ID / DEFAULT_SHEET_GID; se pueden sobrescribir en Config/.env
  STADIUM_SHEET_ID=<id de la URL: docs.google.com/spreadsheets/d/<ID>/edit>
  STADIUM_SHEET_GID=<gid de la pestaña: ...#gid=<GID>>
"""
import csv
import io
import json
import os
import re
import unicodedata
import urllib.request

from edge_cases import (cargar_overrides, aplicar_overrides, es_mega_strip, parse_canvas_width,
                        sectores_desde_anchos)
from manifests import custom_de_celdas, resolver_custom, nombres_indice  # v1.20

SHEET_CSV_URL = "https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"
# v0.91: AMPLIFY (2nd row) desactivado de momento en toda la app (arquitectura, previews y system files).
# v0.95: AMPLIFY en el touchline: GL de una fila y TL de "1st + 2nd" de alto (ver amplify.py).
AMPLIFY_ACTIVO = True
FETCH_TIMEOUT = 6
DEFAULT_SHEET_ID = "15hfgbbpTAd06OEmSR6Zpad3-xjgN_CiSuLtnS5-ExL0"  # AIM Sport - Atlas Venue Specs (Master Atlas)
# v0.87: la hoja TESTS (1k-DcjAS_4barGv6X280Y6EyryiQVjhbhnae7hlBkkg4) ya no se usa
# v1.11: pestañas MASTER ATLAS + MASTER ATLAS (UEFA). STADIUM_SHEET_GID admite varias separadas por comas;
# si un estadio está en las dos, manda la última pestaña (la de UEFA).
DEFAULT_SHEET_GID = "1272902361,1677030154"

# Columna de la hoja (normalizada) -> clave que espera la app
COLUMN_MAP = {
    "perimeter width": "Width",
    "perimeter height": "Height",   # ya no está en la hoja nueva: se usa Cabinet Height
    "cabinet height": "Cabinet Height",
    "goal line width": "Goal Line Size",
    "touchline width": "Touchline Width",   # v0.95: en la fila "- 2nd" es el largo de la 2nd row
    "centerboard width": "Center Board Width",
    "canvas width": "Canvas Width",
    "canvas height": "Canvas Height",
    "canvas mask": "Canvas Mask",
    "offset x": "Offset X",
    "offset y": "Offset Y",
    "fps": "FPS",
    "duration (s)": "Duration",    # v1.16: duración del estadio (versión de ANIM 10 / 15 / 20 / 30 s + remap)
    "duration": "Duration",
    "competition": "Competition",  # aún no existe en la hoja; se usa si se añade
    "amplify": "Amplify",          # y/n
    "mapping": "Mapping",          # nombre del PNG de mapping (texto, se guarda tal cual)
    "goal position": "Goal Position",   # v1.20: px absolutos desde el inicio del strip (lo usan los CUSTOM)
}
CUSTOM_KEYS = ("Canvas Mask", "Offset X", "Offset Y")   # v1.20: "CUSTOM" en alguna -> System File desde manifest
TEXT_KEYS = ("Competition", "Amplify", "Mapping")
# 'Deportivo A Coruña - 1st' / '... - 2nd'  -> mismo estadio Amplify, fila 1 o 2
ROW_SUFFIX = re.compile(r"\s*-\s*(1st|2nd)\s*$", re.IGNORECASE)
NAME_COLUMN = "club name"

DEFAULTS = {
    "Competition": "NONE",
    "Width": 0, "Height": 0, "Goal Line Size": 0, "Center Board Width": 0,
    "Canvas Width": 0, "Canvas Height": 0, "Canvas Mask": 0,  # canvas obligatorio desde la hoja
    "Offset X": 0, "Offset Y": 0, "FPS": 60,
    "Cabinet Height": 0, "Amplify": False, "Mapping": "", "Touchline Width": 0, "Duration": 0,
}
REQUIRED = ("Width", "Height", "Canvas Width", "Canvas Height")
# Columnas que tienen que existir en la cabecera (Height puede salir de Cabinet Height)
REQUIRED_COLUMNS = ("Width", "Canvas Width", "Canvas Height")

CUSTOM_PROFILE = {
    "Competition": "NONE", "Width": 39456, "Height": 144, "Goal Line Size": 11232,
    "Center Board Width": 1920, "Canvas Width": 3840, "Canvas Height": 2160,
    "Canvas Mask": 96, "Offset X": 0, "Offset Y": 0, "FPS": 60,
    "Cabinet Height": 144, "Amplify": False, "Mapping": "", "Duration": 0,
}


def _norm(text):
    """'Goal Line\\nWidth ' -> 'goal line width'"""
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _clean_name(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _to_int(value):
    """'39,456' / '39456' / '-' / '' -> int | None"""
    s = str(value or "").strip().replace(",", "").replace(".", "")
    if not s or s == "-":
        return None
    return int(s) if s.isdigit() else None


def _infer_competition(name):
    """
    La hoja no tiene columna Competition: se deduce del nombre.
      - Sigla explícita en el nombre: UWCL / UECL / UEL / UCL  (p.ej. 'Ajax - Arena (UEL)')
      - '... UEFA Women'  -> UWCL
      - '... (UEFA)'      -> UCL
      - resto             -> NONE
    """
    upper = name.upper()
    for tag in ("UWCL", "UECL", "UEL", "UCL"):
        if re.search(rf"\b{tag}\b", upper):
            return tag
    if "UEFA WOMEN" in upper:
        return "UWCL"
    if re.search(r"\bUEFA\b", upper):
        return "UCL"
    return "NONE"


def _to_bool(value):
    return _norm(value) in ("y", "yes", "si", "sí", "true", "1", "x")


def _read_row(row, col_for_key):
    """Fila del CSV -> perfil con DEFAULTS + lo que traiga la hoja (sin validar)."""
    profile = dict(DEFAULTS)
    es_custom, mid = custom_de_celdas(*(row[col_for_key[k]] if col_for_key.get(k, 1 << 30) < len(row) else ""
                                        for k in CUSTOM_KEYS))
    if es_custom:   # v1.20: se guarda en el perfil (y en la caché) para resolverlo al cargar
        profile["System Custom"] = True
        profile["Custom Manifest"] = mid or ""
    for key, col in col_for_key.items():
        raw = row[col] if col < len(row) else ""
        if key in TEXT_KEYS:
            text = _clean_name(raw)
            if key == "Amplify":
                profile[key] = _to_bool(text)
            elif text and text != "-":
                profile[key] = text.upper() if key == "Competition" else text
            continue
        if key == "Canvas Width":
            # v1.15: "24960 + salto de línea + (11880/11880)" -> Canvas Width 24960 + anchos de los sectores (MEGA STRIP por sectores)
            try:
                ancho, sectores = parse_canvas_width(raw)
            except ValueError as e:
                profile["_error_canvas"] = f"Canvas Width '{_clean_name(raw)}': {e}"
                continue
            if ancho is not None:
                profile[key] = ancho
            if sectores:
                profile["_sectores"] = sectores
            continue
        if key == "Duration":   # v1.16: admite decimales (7.5)
            try:
                v = float(str(raw).strip().replace(",", "."))
                profile[key] = int(v) if v == int(v) else v
            except ValueError:
                pass
            continue
        val = _to_int(raw)
        if val is not None:
            profile[key] = val
    return profile


def _fill_height(profile, has_height_col):
    """Sin columna Perimeter Height: altura = Cabinet Height (x2 en Amplify: lleva las dos filas)."""
    if has_height_col and profile["Height"]:
        return
    cab = profile.get("Cabinet Height") or 0
    profile["Height"] = cab * 2 if profile.get("Amplify") else cab


def parse_sheet_rows(rows):
    """
    rows: lista de listas (CSV ya leído). Detecta la fila de cabecera buscando 'Club Name'
    (la hoja tiene filas de título encima). Devuelve (stadiums: dict, warnings: list[str]).
    """
    header_idx = next((i for i, r in enumerate(rows) if NAME_COLUMN in (_norm(c) for c in r)), None)
    if header_idx is None:
        raise ValueError("No se encontró la columna 'Club Name' en la hoja.")

    headers = [_norm(c) for c in rows[header_idx]]
    name_col = headers.index(NAME_COLUMN)
    col_for_key = {COLUMN_MAP[h]: i for i, h in enumerate(headers) if h in COLUMN_MAP}

    missing = [k for k in REQUIRED_COLUMNS if k not in col_for_key]
    if "Height" not in col_for_key and "Cabinet Height" not in col_for_key:
        missing.append("Height (Perimeter Height o Cabinet Height)")
    if missing:
        raise ValueError(f"Faltan columnas obligatorias en la hoja: {missing}")
    has_height_col = "Height" in col_for_key

    stadiums, warnings = {}, []
    second_rows = []   # (nombre base, perfil, fila) de las filas '- 2nd', se unen al final
    for line_no, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
        name = _clean_name(row[name_col] if name_col < len(row) else "")
        if not name:
            continue
        if not any(_to_int(c) for c in row):
            continue  # fila plantilla/vacía (p.ej. 'NUEVO ESTADIO')

        profile = _read_row(row, col_for_key)

        m = ROW_SUFFIX.search(name)
        if m:
            base = name[:m.start()].strip()
            if m.group(1).lower() == "2nd":
                second_rows.append((base, profile, line_no))
                continue
            name = base                 # la '- 1st' da nombre y geometría al estadio
            # v0.95: estadio de 2 rows. Modo según la columna Amplify (y = AMPLIFY, n = SINGLE ROW); un nombre con
            # "Single Row" es SINGLE ROW aunque la columna diga y (la hoja duplica el estadio con las dos variantes)
            single = (not profile.get("Amplify")) or "SINGLE ROW" in name.upper()
            profile["Row Mode"] = "SINGLE ROW" if single else "AMPLIFY"
            profile["Amplify"] = True   # una fila 1st/2nd siempre es de 2 rows

        if "Competition" not in col_for_key:
            profile["Competition"] = _infer_competition(name)
        _fill_height(profile, has_height_col)

        error_canvas = profile.pop("_error_canvas", None)
        anchos_sector = profile.pop("_sectores", None)
        if error_canvas:
            warnings.append(f"{name}: {error_canvas} (fila {line_no})")
            continue
        bad = [k for k in REQUIRED if not profile[k]]
        if bad:
            warnings.append(f"{name}: falta {', '.join(bad)} (fila {line_no})")
            continue
        # v1.15: MEGA STRIP (CSKA Sofia, Pafos...): el System File es el perímetro entero en una línea, sin apilar.
        # Solo para ellos no hay límite 8192x4320; el resto de estadios sigue con el filtro de siempre.
        if anchos_sector:
            # v1.15: MEGA STRIP por sectores: un System File por sector (SECTOR LEFT / SECTOR RIGHT), sin el hueco
            # del medio (CB). Los sectores cubren el perímetro: Canvas Width tiene que ser el Width.
            try:
                if profile["Canvas Width"] != profile["Width"]:
                    raise ValueError(f"Canvas Width {profile['Canvas Width']} distinto del perímetro {profile['Width']}")
                if not 0 < profile["Canvas Height"] <= profile["Height"]:
                    raise ValueError(f"Canvas Height {profile['Canvas Height']} no es de una fila ({profile['Height']})")
                profile["Sectors"] = sectores_desde_anchos(profile["Width"], anchos_sector)
            except ValueError as e:
                warnings.append(f"{name}: sectores no validos ({e}) (fila {line_no})")
                continue
            profile["Mega Strip"] = True
        elif profile.get("System Custom"):
            pass   # v1.20: el reparto sale del manifest; el lienzo es el de la hoja
        elif es_mega_strip(profile["Width"], profile["Height"], profile["Canvas Width"], profile["Canvas Height"]):
            profile["Mega Strip"] = True
        elif profile["Canvas Height"] > 4320 or profile["Canvas Width"] > 8192:
            warnings.append(f"{name}: canvas no valido "
                            f"{profile['Canvas Width']}x{profile['Canvas Height']} (fila {line_no})")
            continue
        if name in stadiums:
            warnings.append(f"{name}: nombre duplicado, se usa la primera fila (fila {line_no})")
            continue
        stadiums[name] = profile

    # Filas '- 2nd': Archie pinta la 2nd row con la geometría de la 1st; sus datos propios
    # (Touchline, Offset X, Mapping...) se guardan en 'Row 2' para usarlos más adelante.
    for base, row2, line_no in second_rows:
        if base not in stadiums:
            warnings.append(f"{base} - 2nd: no hay fila '{base} - 1st' valida (fila {line_no})")
            continue
        # v0.95: Canvas Mask / Offset X / Offset Y a 0 también cuentan (son los del System File de la 2nd row)
        stadiums[base]["Row 2"] = {k: v for k, v in row2.items()
                                   if k not in ("Competition", "Amplify") and not k.startswith("_")
                                   and (v not in (0, "") or k in ("Canvas Mask", "Offset X", "Offset Y"))}

    # v0.95: Amplify -> alto del strip = 1st row + 2nd row (Cabinet Height de cada una)
    if not has_height_col:
        for perfil in stadiums.values():
            if perfil.get("Amplify"):
                h1 = int(perfil.get("Cabinet Height") or 0)
                h2 = int((perfil.get("Row 2") or {}).get("Cabinet Height") or 0) or h1
                if h1 > 0:
                    perfil["Height"] = h1 + h2

    return stadiums, warnings


def fetch_sheet_rows(sheet_id, gid="0"):
    url = SHEET_CSV_URL.format(sheet_id=sheet_id, gid=gid)
    req = urllib.request.Request(url, headers={"User-Agent": "Archie", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        raw = resp.read().decode("utf-8")
    if raw.lstrip().lower().startswith("<!doctype html") or "<html" in raw[:500].lower():
        # Google devuelve la página de login si la hoja no es accesible por enlace
        raise PermissionError("La hoja no es accesible (¿compartida como 'Cualquiera con el enlace'?).")
    return list(csv.reader(io.StringIO(raw)))


def orden_alfabetico(nombre):
    """v1.11: orden del selector: alfabético sin distinguir mayúsculas ni acentos ('Á' junto a 'A')."""
    sin_acentos = "".join(c for c in unicodedata.normalize("NFKD", str(nombre)) if not unicodedata.combining(c))
    return (sin_acentos.casefold(), str(nombre))


def _with_custom(stadiums):
    """'Custom' primero y el resto de estadios en orden alfabético (v1.11)."""
    resto = sorted((k for k in stadiums if k != "Custom"), key=orden_alfabetico)
    return {"Custom": dict(CUSTOM_PROFILE), **{k: stadiums[k] for k in resto}}


def fetch_and_parse(sheet_id, gids):
    """v1.11: lee y une varias pestañas. Si alguna falla, falla todo (y se usa la copia local entera, para no
    guardar una lista a la que le faltan los estadios de esa pestaña)."""
    stadiums, warnings, duplicados = {}, [], []
    for gid in gids:
        parte, avisos = parse_sheet_rows(fetch_sheet_rows(sheet_id, gid))
        for nombre in parte:
            if nombre in stadiums:
                duplicados.append(nombre)
        stadiums.update(parte)
        warnings.extend(f"[pestaña {gid}] {w}" for w in avisos)
    return stadiums, warnings, duplicados


def _read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _log_summary(log, stadiums, warnings, previous):
    names = list(stadiums.keys())
    log(f"  [ESTADIOS] {len(names)} cargados desde Google Sheets.")
    if previous:
        nuevos = [n for n in names if n not in previous]
        quitados = [n for n in previous if n not in stadiums and n != "Custom"]
        if nuevos:
            log("             Nuevos: " + ", ".join(nuevos))
        if quitados:
            log("             Ya no estan en la hoja: " + ", ".join(quitados))
    megas = [n for n, p in stadiums.items() if isinstance(p, dict) and p.get("Mega Strip")]
    if megas:   # v1.15
        def _desc(n):
            p = stadiums[n]
            sec = p.get("Sectors")
            if sec:   # v1.15: un System File por sector
                return f"{n} ({len(sec)} sectores: " + " / ".join(f"{s['w']}x{p['Canvas Height']}" for s in sec) + ")"
            return f"{n} ({p['Canvas Width']}x{p['Canvas Height']})"
        log("             MEGA STRIP (System File sin apilar): " + ", ".join(_desc(n) for n in megas))
    if warnings:
        log(f"  [ESTADIOS] {len(warnings)} omitidos por datos incompletos:")
        for w in warnings:
            log(f"             - {w}")


def load_stadium_library(config_dir, log=print, fallback_dirs=()):
    """v0.52: carga normal + overrides de edge cases (la copia local de Config/ gana a la de la versión)."""
    data, source = _load_base_library(config_dir, log, fallback_dirs)
    dirs = [*reversed(fallback_dirs), config_dir]
    overrides = cargar_overrides(dirs, log)
    base = {k: v for k, v in data.items() if k != "Custom"}
    # v1.20: filas CUSTOM -> manifest. Un CUSTOM con manifest gana al override legacy; sin manifest solo se
    # mantiene si hay override legacy (si no, se quita: con el reparto estándar el System File saldría mal).
    custom = {k: (v.get("Custom Manifest") or None) for k, v in base.items()
              if isinstance(v, dict) and v.get("System Custom")}
    # caché de antes de v1.20 (sin la marca "System Custom"): vale estar en Config/manifests/_estadios.json
    for k in nombres_indice(dirs):
        if k in base and isinstance(base[k], dict) and "System Custom" not in base[k]:
            custom.setdefault(k, None)
    base, sin_manifest = resolver_custom(base, custom, dirs, log)
    resueltos = [k for k in custom if k in base and (base[k].get("Edge Case") or {}).get("origen") == "manifest"]
    overrides = {k: v for k, v in overrides.items() if k not in resueltos}
    for n, motivo in sin_manifest.items():
        legacy = n in overrides
        log(f"  [MANIFEST] {n}: CUSTOM sin manifest ({motivo}); "
            + ("se usa stadium_overrides.json." if legacy else "se quita de la lista."))
        if not legacy:
            base.pop(n, None)
    data = _with_custom(aplicar_overrides(base, overrides, DEFAULTS, log))
    if not AMPLIFY_ACTIVO:
        data = {k: _sin_amplify(k, v) for k, v in data.items()}
    return data, source


def _sin_amplify(nombre, perfil):
    """v0.91: perfil de una sola fila: Amplify apagado y el alto de una fila (Cabinet Height, o la mitad del alto
    de las dos filas si la hoja no trae Cabinet Height)."""
    if not isinstance(perfil, dict) or not (perfil.get("Amplify") or "AMPLIFY" in str(nombre).upper()):
        return perfil
    p = dict(perfil)
    p["Amplify"] = False
    cab = int(p.get("Cabinet Height") or 0)
    p["Height"] = cab if cab > 0 else max(1, int(p.get("Height") or 0) // 2)
    return p


def _load_base_library(config_dir, log=print, fallback_dirs=()):
    """
    Devuelve (stadium_data, source) donde source ∈ {'sheets', 'cache', 'json', 'default'}.
    stadium_data mantiene el formato de stadium_library.json, con 'Custom' siempre primero.
    fallback_dirs: carpetas extra donde buscar stadium_library.json (p.ej. Config/ de la versión).
    """
    cache_path = os.path.join(config_dir, "stadium_cache.json")
    sheet_id = (os.getenv("STADIUM_SHEET_ID") or DEFAULT_SHEET_ID).strip()
    gids = [g.strip() for g in (os.getenv("STADIUM_SHEET_GID") or DEFAULT_SHEET_GID).split(",") if g.strip()]

    previous = {}
    try:
        previous = _read_json(cache_path)
    except Exception:
        pass

    try:
        stadiums, warnings, duplicados = fetch_and_parse(sheet_id, gids)
        if duplicados:
            log(f"  [ESTADIOS] En MASTER ATLAS y en MASTER ATLAS (UEFA), se usa la de UEFA: {', '.join(duplicados)}")
        if stadiums:
            data = _with_custom(stadiums)
            try:
                os.makedirs(config_dir, exist_ok=True)
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=4, ensure_ascii=False)
            except OSError as e:
                log(f"  [WARN] No se pudo guardar la copia local de estadios: {e}")
            _log_summary(log, stadiums, warnings, previous)
            return data, "sheets"
        log("  [WARN] La hoja de estadios no tiene filas validas.")
    except Exception as e:
        log(f"  [WARN] Sin conexion con la hoja de estadios ({e}).")

    if previous:
        log(f"  [ESTADIOS] {len(previous) - 1} cargados desde la copia local (ultima sincronizacion).")
        return _with_custom(previous), "cache"

    for folder in (config_dir, *fallback_dirs):
        path = os.path.join(folder, "stadium_library.json")
        try:
            data = _read_json(path)
            log(f"  [ESTADIOS] {len(data)} cargados desde stadium_library.json (respaldo).")
            return _with_custom(data), "json"
        except Exception:
            pass

    log("  [ERROR] No hay ninguna fuente de estadios; solo perfil Custom.")
    return {"Custom": dict(CUSTOM_PROFILE)}, "default"
