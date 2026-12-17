"""
refs_aplicar.py (v1.23)
Aplica una referencia ★ (botón estrella) a un caso, sin interfaz: lo usan el worker (Auto Render) y la app.

Niveles:
  - "exacta":  la ★ guardada para ESTE estadio y ESTE logo (nombre "<estadio> - <logo>", ver
               hotspot_solver.referencia_exacta). Se reproducen sus posiciones tal cual.
  - "gemela":  una ★ con las mismas strips (Width / Height / Goal Line / Center Board) y un logo del mismo tamaño
               (±1 %) y las ANIM ZONES caben con la misma compresión: otra campaña del mismo estadio con la misma
               forma de ELEMENTS. También se reproducen sus posiciones.
  - Casos solo parecidos (mismo estadio, logo algo distinto): no se copian posiciones; el Auto-Solver reutiliza la
    config de la ★ más parecida (hotspot_solver.resolver, "★ parecida").

reproducir() devuelve los datos de layout con las posiciones de la ★ (MODO MANUAL si se editó a mano) o, si las
dimensiones no coinciden, solo con su config ("recalculated").
"""
import json
import os

from log_utils import debug, log_error

TOL_LOGO = 0.01      # logo del mismo tamaño (al alto del strip)
TOL_ANIM = 0.03      # holgura de redondeo en el ancho de las ANIM ZONES


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _dims_caso(perfil_o_dims):
    if isinstance(perfil_o_dims, (tuple, list)):
        return tuple(int(v) for v in perfil_o_dims)
    p = perfil_o_dims
    return (int(p["Width"]), int(p["Height"]), int(p["Goal Line Size"]), int(p["Center Board Width"]))


def buscar(estadio, archivos, dims, config_dir=None, gemelas=True):
    """La ★ que manda para este caso -> (ref, nivel) con ref = dict de hotspot_solver.leer_referencia
    (+ "path"), nivel "exacta" | "gemela"; o (None, None)."""
    import hotspot_solver as hs
    logo = os.path.splitext(os.path.basename((archivos or {}).get("static_logo") or ""))[0]
    if not logo:
        return None, None
    try:
        _, nombre, path = hs.referencia_exacta(estadio or "stadium", logo, config_dir)
    except Exception as e:
        log_error(f"STAR exacta: {e}")
        path = None
    refs, _ = hs.cargar_referencias(config_dir)
    if path:
        r = next((r for r in refs if r["path"] == path), None)
        if r:
            return r, "exacta"
    if not gemelas:
        return None, None
    w, h, gl, cb = _dims_caso(dims)
    try:
        logo_w, anim_w = hs._dims_reales(archivos, h)
    except Exception as e:
        debug(f"STAR gemela: sin medidas de los ELEMENTS ({e})")
        return None, None
    under = hs_es_under(archivos)
    mejor = None
    for r in refs:
        if r.get("amplify") or (r["w"], r["h"], r["gl"], r["cb"]) != (w, h, gl, cb) or bool(r["under"]) != under:
            continue
        if abs(r["logo_w"] - logo_w) > TOL_LOGO * logo_w:
            continue
        anims = [e["width"] for z in r["doc"]["zonas"].values() for e in z["elementos"] if e["tipo"] == "anim_zone"]
        stretch = float(r["config"].get("stretch_limit", 15) or 0) / 100.0
        if not anims or max(anims) > anim_w * (1 + TOL_ANIM) or min(anims) < anim_w * (1 - stretch - TOL_ANIM):
            continue
        mismo = ((r["doc"].get("archie") or {}).get("stadium") or "") == (estadio or "")
        clave = (mismo, _mtime(r["path"]))
        if mejor is None or clave > mejor[0]:
            mejor = (clave, r)
    return (mejor[1], "gemela") if mejor else (None, None)


def hs_es_under(archivos):
    from auto_solver import es_logo_under
    return es_logo_under((archivos or {}).get("static_logo"))


def config_de(doc):
    """config de la ★ (config + archie.config, que trae el margin) lista para construir_datos."""
    cfg = dict(doc.get("config") or {})
    cfg.update(((doc.get("archie") or {}).get("config")) or {})
    for k in ("edge_case", "amplify_geo"):
        cfg.pop(k, None)
    cfg.setdefault("margin", 20)
    return cfg


def _firma(datos):
    from json_import import firma_elementos
    return firma_elementos(datos)


def _anim_natural(doc, archivos, margin):
    from motor_distribucion import Distribuidor
    dims = doc["dimensiones_globales"]
    z = doc["zonas"]
    try:
        return Distribuidor(dims["width"], dims["height"], z["ZONA_1"]["width"],
                            z.get("ZONA_3", {}).get("width", 0), int(margin), archivos,
                            doc.get("config") or {}).anim_w
    except Exception as e:
        debug(f"STAR: ancho natural de ANIM ZONE no disponible ({e})")
        ws = [e["width"] for zz in z.values() for e in zz["elementos"] if e["tipo"] == "anim_zone"]
        return max(ws) if ws else 1


def _remapear_anims(datos, n_anims):
    """anim_idx de la ★ -> ANIM ZONES de esta campaña (otra campaña puede tener menos)."""
    if n_anims <= 0:
        return
    for z in datos["zonas"].values():
        for e in z["elementos"]:
            if e.get("tipo") == "anim_zone" and isinstance(e.get("anim_idx"), int):
                e["anim_idx"] = e["anim_idx"] % n_anims


def reproducir(ref_path, construir):
    """Layout con la ★ de ref_path. construir(config) -> datos del motor para ESTE caso (con sus ELEMENTS).
    -> (datos, config, modo) con modo "automatic" | "manual" | "recalculated"; lanza excepción si no hay layout."""
    from manual_layout import ManualLayout
    with open(ref_path, "r", encoding="utf-8") as f:
        doc = json.load(f)
    cfg = config_de(doc)
    datos = construir(cfg)
    if not datos:
        raise RuntimeError("the layout could not be calculated with the ★ reference settings")
    objetivo = _firma(doc)
    if _firma(datos) == objetivo:
        return datos, cfg, "automatic"
    from json_import import dims_json
    d = datos["dimensiones_globales"]
    da = (int(d["width"]), int(d["height"]), int(datos["zonas"]["ZONA_1"]["width"]),
          int((datos["zonas"].get("ZONA_3") or {}).get("width", 0)))
    if dims_json(doc) != da:
        return datos, cfg, "recalculated"
    ok, motivo = ManualLayout.soportado(doc)
    if not ok:
        debug(f"STAR {os.path.basename(ref_path)}: modo manual no soportado ({motivo})")
        return datos, cfg, "recalculated"
    archivos = datos.get("archivos_fuente") or {}
    m = ManualLayout(doc, _anim_natural(doc, archivos, cfg["margin"]), cfg["margin"],
                     cfg.get("margin_tl", cfg["margin"]), cfg.get("stretch_limit", 15))
    manual = m.a_datos(datos)
    if _firma(manual) != objetivo:
        debug(f"STAR {os.path.basename(ref_path)}: el modo manual no reproduce las posiciones")
        return datos, cfg, "recalculated"
    anims = [a for a in archivos.get("anim_zones") or [] if a] or ([archivos["anim_zone"]] if archivos.get("anim_zone") else [])
    _remapear_anims(manual, len(anims))
    manual["config"] = datos.get("config", manual.get("config"))
    return manual, cfg, "manual"
