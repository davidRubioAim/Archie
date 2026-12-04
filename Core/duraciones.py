"""
duraciones.py (v1.16)
Versiones de duración de los ELEMENTS (10 / 15 / 20 / 30 s) y remap de tiempo.

Las campañas se montan en 10, 15, 20 y 30 s: cada ANIM (y a veces LOGO / BG) viene en varias versiones que solo
se distinguen por la duración en el nombre:  ..._ANIM_A_10s.mov, ..._ANIM_A_15s.mov, ..._ANIM_A_30s.mov
(también 15S, 15sec, 15seg, "_15_", "-15s"; no se confunde con C1 / C2 ni con códigos como 261001).

  - Agrupado: los archivos que solo cambian en la duración son UN ELEMENT lógico. En las listas (Elements del NAS,
    carpeta soltada) queda solo su versión más larga ("representante"): no salen 4 ANIMs ni LOGO / BG "ambiguos".
    Las demás versiones se buscan junto al representante cuando hace falta (versiones_de).
  - Elección: para la duración objetivo (la del strip, o la del estadio en System File) se coge la versión más
    cercana (empate -> la más larga) y se remapea el tiempo para que dure exactamente el objetivo:
        factor (velocidad) = duración de la versión / objetivo      (8 s con la de 10 s -> x1.25)
    Si la versión "ideal" (la estándar más cercana al objetivo) no está, se usa la más cercana que haya y el
    trabajo queda en REVIEW con un aviso ("ANIM A: falta versión 10 s, se usa 15 s -> x1.875").
  - Todos los elementos se aceleran: cada ANIM con su factor; LOGO / BG / CB con versiones, con el suyo; sin
    versiones (p. ej. el BG de 30 s), con el factor de la ANIM A, para ir sincronizados.
  - Doble check: la duración del nombre se compara con la real del archivo; si difieren > 0.5 s manda la real.
  - Sin tokens de duración no cambia nada (comportamiento de siempre: sin remap).

En los datos del render (System File / Strips) queda:
  datos["velocidad"] = {ruta: factor}          (lo usan render_rapido y el reproductor)
  datos["duracion_forzada"] = objetivo
  datos["remap"] = {"objetivo", "review", "avisos", "resumen", "elementos": [{"elemento", "tipo", "path",
                    "version", "dur_fuente", "factor", "versiones": {"10": ruta, ...}, "review", "aviso"}]}
"""
import os
import re
import threading
import time

ESTANDAR = (10, 15, 20, 30)
TOLERANCIA_REAL = 0.5
_UNIDADES = r"(?:SECONDS|SECOND|SEGUNDOS|SEGUNDO|SECS|SEC|SEGS|SEG|S)"
TOKEN_RE = re.compile(r"(?<![A-Z0-9])(\d{1,3}(?:[.,]\d+)?)[ ]?" + _UNIDADES + r"(?![A-Z0-9])")
# número suelto entre separadores ("_15_", "-15."), solo duraciones típicas
SUELTO_RE = re.compile(r"(?:(?<=[_\- ])|^)(5|6|8|10|12|15|20|25|30|40|45|60|90)(?=[_\- ]|$)")
_VIDEO = (".mov", ".mp4", ".m4v", ".avi", ".mkv", ".webm", ".mxf")

_lock = threading.Lock()
_dir_cache = {}       # carpeta -> (instante, [nombres])
_real_cache = {}      # (ruta, tamaño, mtime) -> duración real
DIR_TTL = 20.0


# ---------------------------------------------------------------- nombres
def _base(path):
    return os.path.splitext(os.path.basename(str(path)))[0].upper()


def _token(base):
    """(match, segundos) del token de duración de un nombre (sin extensión, en mayúsculas)."""
    m = None
    for m in TOKEN_RE.finditer(base):
        pass
    if m is None:
        for m in SUELTO_RE.finditer(base):
            pass
    if m is None:
        return None, None
    try:
        seg = float(m.group(1).replace(",", "."))
    except ValueError:
        return None, None
    return (m, seg) if 1 <= seg <= 600 else (None, None)


def duracion_nombre(path):
    """Segundos que dice el nombre (15 para ..._ANIM_A_15s.mov) o None."""
    return _token(_base(path))[1]


def clave(path):
    """Nombre sin el token de duración (para agrupar versiones del mismo ELEMENT) o None si no lleva token."""
    base = _base(path)
    m, _ = _token(base)
    if m is None:
        return None
    resto = base[:m.start()] + base[m.end():]
    resto = re.sub(r"[_\- .]+", "_", resto).strip("_")
    carpeta = os.path.normcase(os.path.dirname(os.path.abspath(str(path))))
    return carpeta, resto, os.path.splitext(str(path))[1].lower()


def agrupar(paths):
    """Lista de rutas -> (representantes en el orden original, {representante: {"10": ruta, ...}}).
    Representante = la versión más larga. Las rutas sin token de duración pasan tal cual (sin versiones)."""
    grupos, orden = {}, []
    for p in paths:
        if not p:
            continue
        k = clave(p)
        if k is None:
            orden.append(("solo", p))
            continue
        if k not in grupos:
            grupos[k] = {}
            orden.append(("grupo", k))
        grupos[k][_fmt(duracion_nombre(p))] = p
    reps, versiones = [], {}
    for tipo, v in orden:
        if tipo == "solo":
            reps.append(v)
        else:
            vers = grupos[v]
            rep = vers[max(vers, key=float)]
            reps.append(rep)
            versiones[rep] = dict(sorted(vers.items(), key=lambda kv: float(kv[0])))
    return reps, versiones


def representantes(paths):
    return agrupar(paths)[0]


def _fmt(seg):
    seg = float(seg)
    return str(int(seg)) if seg == int(seg) else f"{seg:g}"


def _listar(carpeta):
    ahora = time.time()
    with _lock:
        c = _dir_cache.get(carpeta)
        if c and ahora - c[0] < DIR_TTL:
            return c[1]
    try:
        nombres = os.listdir(carpeta)
    except OSError:
        nombres = []
    with _lock:
        _dir_cache[carpeta] = (ahora, nombres)
    return nombres


def versiones_de(path):
    """{"10": ruta, "15": ruta, ...} de las versiones de duración del ELEMENT `path` (buscadas en su carpeta).
    {} si el nombre no lleva duración."""
    if not path or not isinstance(path, str):
        return {}
    k = clave(path)
    if k is None:
        return {}
    carpeta = os.path.dirname(os.path.abspath(path))
    out = {}
    for n in _listar(carpeta):
        if n.startswith(".") or not n.lower().endswith(_VIDEO + (".png", ".jpg", ".jpeg")):
            continue
        p = os.path.join(carpeta, n)
        if clave(p) == k:
            out[_fmt(duracion_nombre(p))] = p
    if not out:
        out[_fmt(duracion_nombre(path))] = path
    return dict(sorted(out.items(), key=lambda kv: float(kv[0])))


# ---------------------------------------------------------------- duración real
def duracion_real(path):
    """Duración real del vídeo (0.0 si no se puede leer o es una imagen)."""
    if not path or not str(path).lower().endswith(_VIDEO):
        return 0.0
    try:
        st = os.stat(path)
    except OSError:
        return 0.0
    key = (os.path.abspath(path), st.st_size, int(st.st_mtime))
    if key not in _real_cache:
        try:
            from render_rapido import _info   # import tardío (render_rapido importa mucho)
            _real_cache[key] = float(_info(path)[0] or 0.0)
        except Exception:
            _real_cache[key] = 0.0
    return _real_cache[key]


def mapa_versiones(versiones, comprobar=True, avisos=None):
    """{"10": ruta} -> {segundos: ruta}. Con comprobar, si la real difiere > 0.5 s del nombre manda la real."""
    out = {}
    for txt, p in versiones.items():
        seg = float(txt)
        if comprobar:
            real = duracion_real(p)
            if real > 0 and abs(real - seg) > TOLERANCIA_REAL:
                if avisos is not None:
                    avisos.append(f"{os.path.basename(p)}: el nombre dice {_fmt(seg)} s pero dura {real:.2f} s "
                                  f"(se usa {real:.2f} s)")
                seg = round(real, 3)
        out[seg] = p
    return out


# ---------------------------------------------------------------- elección
def _mas_cercana(opciones, objetivo):
    """Más cercana al objetivo; empate -> la más larga."""
    return min(opciones, key=lambda d: (abs(d - objetivo), -d))


def ideal(objetivo):
    return _mas_cercana(ESTANDAR, objetivo)


def elegir(mapa, objetivo):
    """mapa {segundos: ruta} -> (segundos, ruta, factor, review, aviso)."""
    dur = _mas_cercana(list(mapa), objetivo)
    factor = dur / float(objetivo)
    ide = ideal(objetivo)
    review = not any(abs(d - ide) <= TOLERANCIA_REAL for d in mapa)
    aviso = ""
    if review:
        aviso = f"falta versión {_fmt(ide)} s, se usa {_fmt(dur)} s → ×{factor:.3g}"
    return dur, mapa[dur], factor, review, aviso


def _es_video(p):
    return bool(p) and str(p).lower().endswith(_VIDEO)


def resolver(archivos, objetivo, comprobar=True):
    """ELEMENTS + duración objetivo -> versión y factor de cada uno. None si no hay nada que remapear
    (sin objetivo o sin versiones de duración en ningún ELEMENT)."""
    try:
        objetivo = float(objetivo or 0)
    except (TypeError, ValueError):
        objetivo = 0.0
    if objetivo <= 0 or not archivos:
        return None
    anims = [a for a in (archivos.get("anim_zones") or []) if a]
    if not anims and archivos.get("anim_zone"):
        anims = [archivos["anim_zone"]]
    otros = [(t, archivos.get(t)) for t in ("static_logo", "background", "center_board")]
    vers = {p: versiones_de(p) for p in anims + [p for _, p in otros if p]}
    # LOGO / BG / CB con una sola versión (p. ej. solo la de 30 s) van con el factor de la ANIM A
    for _, p in otros:
        if p and len(vers.get(p) or {}) < 2:
            vers[p] = {}
    if not any(vers.values()):
        return None   # sin versiones de duración: como siempre

    avisos, elementos, velocidad = [], [], {}
    nuevas = []
    factor_a = None
    for i, p in enumerate(anims):
        nombre = f"ANIM {chr(65 + i)}" if i < 26 else f"ANIM {i + 1}"
        if vers.get(p):
            mapa = mapa_versiones(vers[p], comprobar, avisos)
            dur, ruta, factor, review, aviso = elegir(mapa, objetivo)
        else:
            ruta, dur, review, aviso = p, (duracion_real(p) if comprobar else 0.0), False, ""
            factor = None   # sin versiones: como siempre (loop), salvo que la ANIM A marque el ritmo
        if i == 0:
            factor_a = factor
        if factor is None:
            factor = factor_a if factor_a is not None else 1.0
        nuevas.append(ruta)
        if _es_video(ruta):
            velocidad[ruta] = factor
        elementos.append({"elemento": nombre, "tipo": "anim_zone", "path": ruta, "version": _fmt(dur) if dur else "",
                          "dur_fuente": round(dur, 3) if dur else 0.0, "factor": round(factor, 6),
                          "versiones": vers.get(p) or {}, "review": review, "aviso": aviso})
        if aviso:
            avisos.append(f"{nombre}: {aviso}")
    if factor_a is None:
        factor_a = 1.0

    nuevos = dict(archivos)
    nuevos["anim_zones"] = nuevas or list(archivos.get("anim_zones") or [None])
    nuevos["anim_zone"] = nuevas[0] if nuevas else archivos.get("anim_zone")
    etiquetas = {"static_logo": "LOGO", "background": "BG", "center_board": "CB"}
    for t, p in otros:
        if not p:
            continue
        if vers.get(p):
            mapa = mapa_versiones(vers[p], comprobar, avisos)
            dur, ruta, factor, review, aviso = elegir(mapa, objetivo)
        else:
            ruta, dur, factor, review, aviso = p, 0.0, factor_a, False, ""
        nuevos[t] = ruta
        if _es_video(ruta):
            velocidad[ruta] = factor
            elementos.append({"elemento": etiquetas[t], "tipo": t, "path": ruta, "version": _fmt(dur) if dur else "",
                              "dur_fuente": round(dur, 3) if dur else 0.0, "factor": round(factor, 6),
                              "versiones": vers.get(p) or {}, "review": review, "aviso": aviso})
            if aviso:
                avisos.append(f"{etiquetas[t]}: {aviso}")
    r = {"objetivo": objetivo, "archivos": nuevos, "velocidad": velocidad, "elementos": elementos,
         "avisos": avisos, "review": any(e["review"] for e in elementos)}
    r["resumen"] = resumen(r)
    return r


def resumen(r):
    """'ANIM A 10 s ×1.25 → 8 s · ANIM B 10 s ×1.25 → 8 s' (solo los ELEMENTS con versiones)."""
    if not r:
        return ""
    partes = []
    for e in r["elementos"]:
        if not e["versiones"]:
            continue
        partes.append(f"{e['elemento']} {e['version']} s ×{e['factor']:.3g}")
    if not partes:
        return ""
    return " · ".join(partes) + f" → {_fmt(r['objetivo'])} s"


def aplicar(datos, objetivo, comprobar=True):
    """Pone en `datos` (System File / strip) las versiones elegidas, el factor de cada vídeo y la duración.
    Devuelve el resultado de resolver (None = sin cambios)."""
    r = resolver(datos.get("archivos_fuente") or {}, objetivo, comprobar)
    if not r:
        return None
    versiones = {e["path"]: e["versiones"] for e in r["elementos"] if e["versiones"]}
    datos["archivos_fuente"] = dict(r["archivos"], versiones=versiones)
    datos["velocidad"] = r["velocidad"]
    datos["duracion_forzada"] = r["objetivo"]
    datos["remap"] = {k: r[k] for k in ("objetivo", "review", "avisos", "resumen", "elementos")}
    return r


def objetivo_de(valor):
    """Celda Duration (s) -> segundos (float) o None."""
    try:
        v = float(str(valor).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def representante(path):
    """La versión más larga del ELEMENT `path` (la que se carga en la interfaz); `path` si no tiene versiones."""
    vers = versiones_de(path) if path else {}
    return vers[max(vers, key=float)] if vers else path
