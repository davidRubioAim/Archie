"""
mega_zona.py (v1.13) - checkbox NO LOGOS BETWEEN ANIM ZONES (Manual Edit, se guarda por campaña).

Algunas marcas no quieren logos entre las ANIM ZONES. Con el check:
  - Se ignoran los hotspots (porterías, corners, centro): las ANIM ZONES van seguidas por todo el perímetro, a su
    ancho nativo, tantas como quepan, y el sobrante se reparte en huecos iguales (también en los bordes).
    Ej.: 10000 px y ANIM de 300 px -> 33 ANIM ZONES y 100 px repartidos en los 34 huecos.
  - Lienzos (donde se cortan las ANIM ZONES):
      sin CB ........ 1 lienzo: GLL + TLL + TLR + GLR
      con CB ........ 2 lienzos: GLL + TLL | TLR + GLR (el CB se queda)
      AMPLIFY ....... 3 lienzos: GLL (1st row) | TL amplificado (partido por el CB si lo hay) | GLR (1st row),
                      para no partir ANIM ZONES en el cambio de altura del corner
      SINGLE ROW .... la 1st row como un estadio normal (1 o 2 lienzos) + la 2nd row (partida por su CB)
    Las zonas negras del edge case también cortan los lienzos.
  - ANIM A / B (C...) se alternan de izquierda a derecha por todo el perímetro, sin reiniciar en cada zona
    (con una sola ANIM se repite).
  - LOGO UNDER: los logos se quedan donde los pone el reparto estándar, debajo, y TODOS son "animated": se ven al
    principio y desaparecen con las ANIM ZONES (ninguno se queda en el frame 0).
  - Logo standard: no se pone ningún logo.
"""
import math

from edge_cases import reservas_laterales
from log_utils import debug

CLAVE = "no_logos_entre_anims"


def _anim_w(alto, archivos, config):
    from motor_distribucion import Distribuidor
    return Distribuidor(1000, int(alto), 0, 0, 0, archivos, dict(config, amplify=False)).anim_w


def _restar(tramos, cortes):
    """tramos [(a, b)] menos los intervalos de cortes."""
    for c0, c1 in sorted(cortes):
        nuevos = []
        for a, b in tramos:
            if c1 <= a or c0 >= b:
                nuevos.append((a, b))
                continue
            if c0 > a:
                nuevos.append((a, c0))
            if c1 < b:
                nuevos.append((c1, b))
        tramos = nuevos
    return [(a, b) for a, b in tramos if b - a > 0]


def repartir(a, b, aw):
    """-> [(x, ancho)]: tantas ANIM ZONES de ancho aw como quepan en [a, b], huecos iguales (bordes incluidos)."""
    L = float(b - a)
    if aw <= 0 or L < aw:
        return []
    n = int(math.floor(L / aw + 1e-9))
    hueco = (L - n * aw) / float(n + 1)
    return [(int(math.floor(a + hueco * (i + 1) + aw * i + 1e-6)), int(aw)) for i in range(n)]


def _cbs(zonas):
    return [e for z in zonas.values() for e in z.get("elementos", []) if e.get("tipo") == "center_board"
            and e.get("width", 0) > 0]


def _corta_fila(e, y, h):
    """¿El elemento (CB) ocupa la fila [y, y + h)? Sin y/h ocupa todo el alto."""
    if e.get("y") is None or y is None:
        return True
    return e["y"] < y + h and e["y"] + e.get("h", 0) > y


def calcular(calc, w_total, h_total, goal_line, cb_width, margin, archivos, config):
    """calc = motor_distribucion.calcular_layout_data. Calcula el reparto estándar (para los logos LOGO UNDER, el CB
    y la geometría) y cambia todas las ANIM ZONES por las del perímetro."""
    base = {k: v for k, v in config.items() if k != CLAVE}
    datos = calc(w_total, h_total, goal_line, cb_width, margin, archivos, base)
    zonas = datos.setdefault("zonas", {})
    zonas.pop("ZONA_FALLBACK", None)
    under = bool(config.get("logo_under")) and bool(archivos.get("static_logo"))
    cbs = _cbs(zonas)

    # 1. fuera ANIM ZONES (y logos si no es LOGO UNDER); los LOGO UNDER, todos animados
    for z in zonas.values():
        nuevos = []
        for e in z.get("elementos", []):
            if e.get("tipo") == "anim_zone":
                continue
            if e.get("tipo") == "static_logo":
                if not under:
                    continue
                e["logo_under_type"] = "animated"
                e["freeze_on_frame_1"] = False
                e.pop("frozen", None)
            nuevos.append(e)
        z["elementos"] = nuevos

    # 2. lienzos: (x0, x1, y, h, zona a la izquierda del centro, zona a la derecha)
    res_izq, res_der = reservas_laterales(config.get("edge_case") or {}, w_total)
    negras = [(float(a), float(b)) for a, b in ((config.get("edge_case") or {}).get("zonas_negras") or [])]
    geo = datos.get("amplify_geo") if config.get("amplify") else None
    filas = []
    if geo and geo.get("modo") == "single":
        filas.append((res_izq, w_total - res_der, geo["h2"], geo["h1"], None, None))
        filas.append((geo["tl2_s"], geo["tl2_e"], 0, geo["h2"], "FILA2_2", "FILA2_4"))
    elif geo:
        filas.append((res_izq, geo["tl2_s"], geo["h2"], geo["h1"], "ZONA_1", "ZONA_1"))
        filas.append((geo["tl2_s"], geo["tl2_e"], 0, geo["H"], "ZONA_2", "ZONA_4"))
        filas.append((geo["tl2_e"], w_total - res_der, geo["h2"], geo["h1"], "ZONA_5", "ZONA_5"))
    else:
        filas.append((res_izq, w_total - res_der, None, int(h_total), None, None))

    anims = []
    if [f for f in archivos.get("anim_zones") or [] if f] or archivos.get("anim_zone"):
        for x0, x1, y, h, z_izq, z_der in filas:
            cortes = [(e["x_absoluta"], e["x_absoluta"] + e["width"]) for e in cbs if _corta_fila(e, y, h)]
            aw = _anim_w(h, archivos, base)
            for a, b in _restar([(float(x0), float(x1))], cortes + negras):
                for x, w in repartir(a, b, aw):
                    e = {"tipo": "anim_zone", "width": w, "x_absoluta": x, "offset_x": 0.0}
                    if y is not None:
                        e.update(y=int(y), h=int(h))
                    anims.append((e, z_izq, z_der))

    # 3. cada ANIM ZONE a su zona (por el centro)
    def zona_por_x(c):
        for zn, z in zonas.items():
            if zn.startswith("ZONA_") and z.get("x_inicio", 0) <= c < z.get("x_inicio", 0) + max(1, z.get("width", 0)):
                return zn
        return "ZONA_1" if c < w_total / 2.0 else "ZONA_5"

    for e, z_izq, z_der in anims:
        c = e["x_absoluta"] + e["width"] / 2.0
        zn = (z_izq if c < w_total / 2.0 else z_der) or zona_por_x(c)
        if zn not in zonas:
            zonas[zn] = {"x_inicio": int(e["x_absoluta"]), "width": int(e["width"]), "elementos": []}
        zonas[zn]["elementos"].append(e)

    # 4. ANIM A / B... de izquierda a derecha por todo el perímetro
    for i, e in enumerate(sorted((e for e, _, _ in anims), key=lambda e: (e["x_absoluta"], e.get("y") or 0))):
        e["anim_idx"] = i
    for z in zonas.values():
        z["elementos"].sort(key=lambda e: e["x_absoluta"])
    datos["warnings"] = []
    debug(f"NO LOGOS BETWEEN ANIM ZONES: {len(anims)} ANIM ZONES en {len(filas)} fila(s)"
          f"{', LOGO UNDER todos animados' if under else ', sin logos'}")
    return datos
