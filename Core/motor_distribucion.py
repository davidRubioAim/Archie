import math
import os
import traceback
import compat_ffmpeg  # noqa: F401  v0.78: MoviePy con ffmpeg 8 ('Stream group')
from moviepy import VideoFileClip
from PIL import Image, ImageDraw, ImageFont
from log_utils import debug, log_error
from frame_cache import FRAME_CACHE
from edge_cases import reservas_laterales

# v1.03 (GL estándar): fracción del Goal Line que ocupa el bloque de logos tras la portería. Valor por defecto
# medido en las arquitecturas aprobadas; hotspot_solver.configurar() la recalcula con Config/referencias.
CUOTA_GOAL = 0.26


class Distribuidor:

  def __init__(
      self, w_total, h_total, goal_line, cb_width, margin, archivos, config
  ):
    debug(
        f"Inicializando Motor: w_total={w_total}, config={config}"
    )
    self.w_total = w_total
    self.h_total = h_total
    self.goal_line = goal_line
    self.cb_width = cb_width
    self.margin = margin
    # v0.61: margen independiente para Goal Lines (margin) y Touchline (config["margin_tl"]).
    # Sin margin_tl (JSON antiguos) el TL usa el mismo margen que el GL: misma distribución que antes.
    self.m_gl = margin
    m_tl = config.get("margin_tl")
    self.m_tl = margin if m_tl is None or m_tl < 0 else m_tl
    self.archivos = archivos
    self.config = config
    self.anim_counter = 0
    self.gl_repartido = False   # v0.67: True si _repartir_gl ha redistribuido las dos zonas GL

    # v0.52: edge cases (stadium_overrides.json). Zonas negras en los extremos del strip que el motor
    # no puede ocupar, y Goal Position absoluta (px desde el inicio del strip; el GLR va en espejo).
    edge = config.get("edge_case") or {}
    self.res_izq, self.res_der = reservas_laterales(edge, w_total)
    self.goal_pos = edge.get("goal_position")

    # v0.61: config["dims"] = {"static_logo": [w, h], "anim": [w, h]} evita leer los ficheros
    # (lo usa el hotspot_solver para las referencias JSON, cuyos media pueden no estar accesibles).
    dims = config.get("dims") or {}
    if dims.get("static_logo"):
      self.logo_w, self.logo_h = dims["static_logo"]
    else:
      self.logo_w, self.logo_h = self.get_dimensions(
          archivos.get("static_logo"), 1000, 200
      )

    self.anim_files = [f for f in archivos.get("anim_zones", []) if f is not None]
    if not self.anim_files and archivos.get("anim_zone"):
      self.anim_files = [archivos["anim_zone"]]

    if dims.get("anim"):
      self.anim_w, self.anim_h = dims["anim"]
    else:
      self.anim_w, self.anim_h = self.get_dimensions(
          self.anim_files[0] if self.anim_files else None, 3000, 200
      )

    if self.logo_h > 0:
      self.logo_w = int(self.logo_w * (self.h_total / self.logo_h))
    self.logo_w = max(1, self.logo_w)

    if self.anim_h > 0:
      self.anim_w = int(self.anim_w * (self.h_total / self.anim_h))
    self.anim_w = max(1, self.anim_w)

    debug(
        f"Dimensiones Motor calculadas: logo_w={self.logo_w},"
        f" anim_w={self.anim_w}"
    )

  def get_dimensions(self, path, def_w, def_h):
    if not path:
      return def_w, def_h
    # Ruta rápida: metadatos cacheados (evita abrir un VideoFileClip en cada cálculo)
    try:
      w, h = FRAME_CACHE.dimensions(path)
      if w and h:
        return w, h
    except Exception as e:
      debug(f"FrameCache sin dimensiones para '{path}', usando lectura directa: {e}")
    ext = os.path.splitext(path)[1].lower()
    if ext in [".mov", ".mp4", ".avi", ".m4v"]:
      try:
        with VideoFileClip(path) as cl:
          return cl.size
      except Exception as e:
        log_error(f"Error leyendo dim Video: {e}")
        return def_w, def_h
    else:
      try:
        with Image.open(path) as im:
          return im.size
      except Exception as e:
        log_error(f"Error leyendo dim Image: {e}")
        return def_w, def_h

  def get_anim_idx(self):
    idx = self.anim_counter
    self.anim_counter += 1
    return idx

  def place_logos(self, x_start, qty):
    elements = []
    cx = x_start
    for _ in range(qty):
      elements.append({
          "tipo": "static_logo",
          "width": self.logo_w,
          "x_absoluta": int(cx),
      })
      cx += self.logo_w + self.margin
    return elements

  def fill_space(self, w_avail, max_anims=None):
    stretch = self.config.get("stretch_limit", 15) / 100.0
    squash_logos = self.config.get("squash_logos", False)

    max_k = int(w_avail // (self.anim_w + self.margin)) + 2

    if max_anims is not None and max_anims >= 0:
      if max_anims == 0:
        return self._fill_only_logos(w_avail)
      max_k = min(max_k, max_anims - 1)

    max_k = max(0, max_k)

    # v0.61: el ancho del grupo separador se calcula con el margen vigente (GL o TL)
    w_sep = (
        self.qty_tl * self.logo_w + max(0, self.qty_tl - 1) * self.margin
        if self.qty_tl > 0
        else 0
    )
    for k in range(max_k, -1, -1):
      req_anim = (k + 1) * self.anim_w
      req_logo = k * w_sep
      req_marg = (2 * k) * self.margin

      if req_anim + req_logo + req_marg <= w_avail:
        gap = w_avail - (req_anim + req_logo + req_marg)
        return self._build_fill_list(k, 1.0, 1.0, gap)
      elif stretch > 0:
        target_w = w_avail - req_marg
        if squash_logos:
          S = (
              target_w / (req_anim + req_logo)
              if (req_anim + req_logo) > 0
              else 1.0
          )
          if S >= (1.0 - stretch) and S > 0:
            return self._build_fill_list(k, S, S, 0)
        else:
          if req_anim > 0:
            S_anim = (target_w - req_logo) / req_anim
            if S_anim >= (1.0 - stretch) and S_anim > 0:
              return self._build_fill_list(k, S_anim, 1.0, 0)
    return []

  def _fill_only_logos(self, w_avail):
    if w_avail <= 0 or self.logo_w <= 0:
      return []
    N = int(w_avail // (self.logo_w + self.margin))
    if N <= 0:
      return []
    S = (w_avail - (N * self.logo_w)) / float(N)
    elements = []
    for i in range(N):
      pos = (S / 2.0) + i * (self.logo_w + S)
      elements.append({
          "tipo": "static_logo",
          "width": self.logo_w,
          "offset_x": pos,
          "is_fill": True,
      })
    return elements

  def _build_fill_list(self, k, S_anim, S_logo, gap):
    elements = []
    w_a = int(self.anim_w * S_anim)
    w_l_individual = int(self.logo_w * S_logo)

    total_items = (k + 1) + (k * self.qty_tl)
    extra_gap = gap / float(total_items) if total_items > 0 else 0
    cx = extra_gap / 2.0

    for i in range(k + 1):
      elements.append({
          "tipo": "anim_zone",
          "width": w_a,
          "offset_x": cx,
          "anim_idx": self.get_anim_idx(),
      })
      cx += w_a + self.margin + extra_gap
      if i < k:
        for _ in range(self.qty_tl):
          elements.append({
              "tipo": "static_logo",
              "width": w_l_individual,
              "offset_x": cx,
              "is_fill": True,
          })
          cx += w_l_individual + self.margin + extra_gap
    return elements

  def place_fill(self, w_avail, start_x, max_anims=None):
    if w_avail <= 0:
      return []
    elements = self.fill_space(w_avail, max_anims=max_anims)
    for e in elements:
      e["x_absoluta"] = int(start_x + e.get("offset_x", 0))
    return elements

  def _espaciar_clusters(self, zonas, cb_start, cb_end):
    """v0.62 (config "even_spacing"): un grupo de 2+ logos entre dos ANIM ZONES de la misma zona (p. ej. los
    3 logos tras la portería) reparte el hueco libre por igual: misma distancia entre logos y entre los
    logos y las ANIM ZONES contiguas. Antes los logos iban pegados al margen mínimo y todo el hueco sobrante
    quedaba a los lados del grupo."""
    if not self.config.get("even_spacing", False) or self.config.get("logo_under"):
      return
    fronteras = [self.goal_line, self.w_total - self.goal_line]
    fronteras += [cb_start, cb_end] if self.cb_width > 0 else [self.w_total / 2.0]
    for zona in zonas.values():
      elems = sorted(zona["elementos"], key=lambda e: e["x_absoluta"])
      anims = [e for e in elems if e["tipo"] == "anim_zone"]
      for a, b in zip(anims, anims[1:]):
        x0 = a["x_absoluta"] + a["width"]
        x1 = b["x_absoluta"]
        if x1 <= x0 or any(x0 < f < x1 for f in fronteras):
          continue
        logos = [e for e in elems if e["tipo"] == "static_logo"
                 and e["x_absoluta"] >= x0 - 1 and e["x_absoluta"] + e["width"] <= x1 + 1]
        if len(logos) < 2:
          continue
        hueco = (x1 - x0 - sum(e["width"] for e in logos)) / float(len(logos) + 1)
        if hueco <= 0:
          continue
        cx = x0 + hueco
        for e in sorted(logos, key=lambda e: e["x_absoluta"]):
          e["x_absoluta"] = int(round(cx))
          e.pop("offset_x", None)
          cx += e["width"] + hueco

  # v0.70: puntuación de cada grupo de logos visibles según su sitio (menos es mejor; None = no vale)
  _PUNTOS_GRUPO = {
      "pequeno": {"sep": {2: 20, 3: 0, 4: 45, 5: 40}, "goal": {3: 10, 5: 0}, "centro": {3: 0, 5: 0},
                  "cb": {2: 20, 3: 0, 4: 45, 5: 40}, "cerca": {2: 20, 3: 0}, "corner": {3: 0}},
      "otro": {"sep": {1: 15, 2: 20, 3: 0}, "goal": {1: 10, 3: 0, 5: 20}, "centro": {1: 10, 3: 0, 5: 20},
               "cb": {1: 10, 2: 20, 3: 0}, "cerca": {1: 10, 2: 20, 3: 0}, "corner": {1: 20, 2: 10, 3: 0}},
  }

  def _under_alineado(self, zonas, limites, hide):
    """v0.70 (Logo Under con hotspots): en vez de una rejilla equidistante que no sabe dónde caen las ANIM
    ZONES, cada tramo (GL, TL; sin CB el TL entero) es una rejilla de N celdas iguales y las ANIM ZONES ocupan
    m celdas enteras. Así los logos bajo las ANIM ZONES quedan tapados del todo (se animan) y los de entre
    medias se ven enteros. Se eligen N, m y cuántos logos se ven en cada hueco:
      - logos pequeños: nunca 1 logo suelto; mejor impares (separadores 3 o 2, goal 5 o 3, centro 3 o 5,
        corner del fondo exactamente 3 entre el GL y el TL);
      - la menor compresión de las ANIM ZONES y una densidad parecida a la de Qty GL/TL Under.
    Las ANIM ZONES (cantidad y orden) son las del reparto normal. -> True si se ha aplicado."""
    if self.res_izq or self.res_der or self.goal_pos is not None or self.goal_line <= 0:
      return False
    w = float(self.logo_w)
    aw = float(self.anim_w)
    s_lim = max(0.0, min(0.5, float(self.config.get("stretch_limit") or 0) / 100.0))
    clase = "pequeno" if w / float(self.h_total) < 2.2 else "otro"
    puntos = self._PUNTOS_GRUPO[clase]
    cb = self.cb_width > 0
    gl, W = self.goal_line, self.w_total
    if cb:
      segs = [("ZONA_1",), ("ZONA_2",), ("ZONA_4",), ("ZONA_5",)]
    else:
      segs = [("ZONA_1",), ("ZONA_2", "ZONA_4"), ("ZONA_5",)]
    qty = {"ZONA_1": self.config.get("qty_gl_under", 1), "ZONA_5": self.config.get("qty_gl_under", 1),
           "ZONA_2": self.config.get("qty_tl_under", 1), "ZONA_4": self.config.get("qty_tl_under", 1)}
    clave_qty = {"ZONA_1": "qty_gl_under", "ZONA_5": "qty_gl_under", "ZONA_2": "qty_tl_under", "ZONA_4": "qty_tl_under"}
    locks = set((self.config.get("overrides") or {}).get("locks") or ())

    def tipo_borde(x):
      if abs(x - 0) < 1 or abs(x - W) < 1:
        return "nada" if hide else "cerca"
      if abs(x - gl) < 2 or abs(x - (W - gl)) < 2:
        return "corner"
      return "cb"

    info = []
    for seg in segs:
      L0, L1 = limites[seg[0]][0], limites[seg[-1]][1]
      if L1 - L0 < w:
        return False
      anims = sorted((e for zn in seg for e in zonas[zn]["elementos"] if e["tipo"] == "anim_zone"),
                     key=lambda e: e["x_absoluta"])
      A = len(anims)
      tipos = [tipo_borde(L0)]
      for a, b in zip(anims, anims[1:]):
        x0, x1 = a["x_absoluta"] + a["width"], b["x_absoluta"]
        if x0 - 1 <= gl / 2.0 <= x1 + 1 or x0 - 1 <= W - gl / 2.0 <= x1 + 1:
          tipos.append("goal")
        elif not cb and x0 - 1 <= W / 2.0 <= x1 + 1:
          tipos.append("centro")
        else:
          tipos.append("sep")
      tipos.append(tipo_borde(L1))
      if A == 0:
        tipos = ["libre"]
      p_obj = (L1 - L0) / float(max(1, sum(int(qty[zn] or 1) for zn in seg)))
      # v1.09: cantidad pedida en el chat (bloqueada): N exacto en el tramo, no una densidad orientativa
      n_fijo = sum(int(qty[zn] or 0) for zn in seg) if any(clave_qty[zn] in locks for zn in seg) else None
      info.append({"seg": seg, "L0": L0, "L1": L1, "anims": anims, "tipos": tipos, "p_obj": p_obj, "n_fijo": n_fijo})

    def opciones_de(t):
      if t == "nada":
        return {0: 0.0}
      if t == "corner":
        return {k: 0.0 for k in range(0, 4)}
      return puntos[t]

    def mejor_reparto(opciones, R):
      """Reparto de R logos visibles entre los huecos con la menor puntuación, para cada (primer, último)
      hueco (los de los corners se suman con el tramo de al lado). Mochila: lineal en huecos x R."""
      res = {}
      n = len(opciones)
      if n == 1:
        if R in opciones[0]:
          res[(R, R)] = (opciones[0][R], [R])
        return res
      medio = opciones[1:-1]
      # dp[r] = (coste, ks) para repartir r entre los huecos del medio
      dp = {0: (0.0, [])}
      for op in medio:
        nd = {}
        for r, (c, ks) in dp.items():
          for k, v in op.items():
            if r + k <= R and (r + k not in nd or c + v < nd[r + k][0] - 1e-9):
              nd[r + k] = (c + v, ks + [k])
        dp = nd
      for kf, vf in opciones[0].items():
        for kl, vl in opciones[-1].items():
          r = R - kf - kl
          if r in dp:
            c, ks = dp[r]
            res[(kf, kl)] = (vf + vl + c, [kf] + ks + [kl])
      return res

    def candidatos(it):
      """-> {(logos del primer hueco, del último): (puntuación, N, m, ks)} con lo mejor de cada caso."""
      L = it["L1"] - it["L0"]
      A = len(it["anims"])
      opciones = [opciones_de(t) for t in it["tipos"]] if A else []
      res = {}
      n_min = max(1, int(L // (w * 2.6)))
      n_max = int(L // (w * 1.15))
      if it.get("n_fijo") is not None:
        if it["n_fijo"] <= 0:
          return {}
        n_min = n_max = min(it["n_fijo"], int(L // w))   # lo que quepa (la verificación del chat avisa)
      for N in range(n_min, n_max + 1):
        p = L / float(N)
        dens = abs(p - it["p_obj"]) / it["p_obj"] * 100.0
        if A == 0:
          clave = (N, N)
          if clave not in res or dens * 2.0 < res[clave][0]:
            res[clave] = (dens * 2.0, N, 0, [N])
          continue
        for m in set([int(aw // p), int(aw // p) + 1]):
          if m <= 0 or p * m > aw + 0.5 or p * m < aw * (1.0 - s_lim) - 0.5:
            continue
          R = N - A * m
          if R < 0:
            continue
          base = (aw - p * m) / aw * 100.0 * 10.0 + dens * 2.0
          for clave, (pts, ks) in mejor_reparto(opciones, R).items():
            if clave not in res or base + pts < res[clave][0] - 1e-9:
              res[clave] = (base + pts, N, m, ks)
      return res

    # programación dinámica a lo largo del strip: los corners del fondo suman el grupo de los dos tramos
    corner_ok = puntos["corner"]
    estados = {None: (0.0, [])}
    for it in info:
      cands = candidatos(it)
      if not cands:
        return False
      nuevos = {}
      for prev_k, (sc_prev, camino) in estados.items():
        for (kf, kl), (sc, N, m, ks) in cands.items():
          extra = 0.0
          if it["tipos"][0] == "corner":
            total = (prev_k or 0) + kf
            if total not in corner_ok:
              continue
            extra = corner_ok[total]
          last = kl if it["tipos"][-1] == "corner" else None
          tot = sc_prev + sc + extra
          if last not in nuevos or tot < nuevos[last][0] - 1e-9:
            nuevos[last] = (tot, camino + [(N, m, ks)])
      estados = nuevos
      if not estados:
        return False
    _, mejor = min(estados.values(), key=lambda v: v[0])

    # colocar: anims sobre celdas enteras, un logo por celda (bajo las anims se animan, entre medias se ven)
    for zn in limites:
      zonas[zn]["elementos"] = [e for e in zonas[zn]["elementos"] if e["tipo"] != "static_logo"]
    zona_de = lambda x: next((zn for zn in ("ZONA_1", "ZONA_2", "ZONA_4", "ZONA_5")
                              if zonas[zn]["x_inicio"] <= x < zonas[zn]["x_inicio"] + max(1, zonas[zn]["width"])),
                             None)
    for it, (N, m, ks) in zip(info, mejor):
      L0 = it["L0"]
      p = (it["L1"] - L0) / float(N)
      celda = 0
      for j, a in enumerate(it["anims"]):
        celda += ks[j]
        xa = int(round(L0 + p * celda))
        a["x_absoluta"] = xa
        a["width"] = max(1, int(round(L0 + p * (celda + m))) - xa)
        a["offset_x"] = 0.0
        celda += m
      for i in range(N):
        x = int(round(L0 + p * i + (p - w) / 2.0))
        zn = zona_de(x + w / 2.0) or it["seg"][0]
        zonas[zn]["elementos"].append({"tipo": "static_logo", "width": int(w), "x_absoluta": x})
    for zn in limites:
      # las anims de un tramo combinado (TL sin CB) se quedan en su zona original
      pass
    return True

  def _separadores_under(self, zonas, limites):
    """v0.69 (Logo Under): la rejilla equidistante de logos no sabe dónde caen las ANIM ZONES, y a veces todos
    los logos entre dos ANIM ZONES las pisan un poco: se animan para dejar ver la ANIM ZONE y no queda ningún
    separador a la vista. Aquí, en cada hueco entre dos ANIM ZONES (sin el CB en medio) en el que no cabe ya
    un logo entero, se lleva el logo libre más cercano al centro del hueco y se vuelven a repartir por igual
    los logos de alrededor (los que ya hacen de separador no se mueven). La cantidad de logos no cambia,
    salvo que en un tramo ya no quepan."""
    w = self.logo_w
    logos = {zn: [e for e in zonas[zn]["elementos"] if e["tipo"] == "static_logo"] for zn in limites}
    bloques = sorted((e for z in zonas.values() for e in z["elementos"] if e["tipo"] in ("anim_zone", "center_board")),
                     key=lambda e: e["x_absoluta"])
    dentro = lambda e, x0, x1: e["x_absoluta"] >= x0 and e["x_absoluta"] + e["width"] <= x1
    fijos, movidos = set(), set()
    for a, b in zip(bloques, bloques[1:]):
      if a["tipo"] == "center_board" or b["tipo"] == "center_board":
        continue
      x0, x1 = a["x_absoluta"] + a["width"], b["x_absoluta"]
      if x1 - x0 < w:
        continue
      ya = [e for zn in logos for e in logos[zn] if dentro(e, x0, x1)]
      if ya:
        fijos.update(id(e) for e in ya)
        continue
      c = (x0 + x1) / 2.0
      zn = next((z for z, (l0, l1) in limites.items() if l0 <= c <= l1), None)
      if zn is None:   # hueco fuera de la rejilla (p. ej. en el centro sin CB): la zona más cercana
        zn = min(limites, key=lambda z: max(limites[z][0] - c, c - limites[z][1], 0))
      x = int(round(c - w / 2.0))
      x = max(int(math.ceil(x0)), min(x, int(math.floor(x1 - w))))
      if x < x0 or x + w > x1:
        continue
      libres = [e for e in logos[zn] if id(e) not in fijos]
      if libres:
        e = min(libres, key=lambda e: abs(e["x_absoluta"] + w / 2.0 - c))
      else:
        e = {"tipo": "static_logo", "width": w}
        zonas[zn]["elementos"].append(e)
        logos[zn].append(e)
      e["x_absoluta"] = x
      fijos.add(id(e))
      movidos.add(id(e))
    if not movidos:
      return
    # en cada zona con algún logo movido: los fijos se quedan; los libres se reparten entre los tramos que dejan
    # (en proporción al sitio de cada tramo) y, dentro de cada tramo, a la misma distancia
    for zn, (l0, l1) in limites.items():
      ls = logos[zn]
      # fijos que caen en el tramo de esta zona, sean de esta zona o de la de al lado (un separador puede
      # quedar a caballo entre dos zonas)
      fx = sorted((e for z in logos for e in logos[z] if id(e) in fijos
                   and e["x_absoluta"] < l1 and e["x_absoluta"] + w > l0), key=lambda e: e["x_absoluta"])
      if not any(id(e) in movidos for e in fx):
        continue
      libres = sorted((e for e in ls if id(e) not in fijos), key=lambda e: e["x_absoluta"])
      cortes = [None] + fx + [None]
      tramos = []
      for izq, der in zip(cortes, cortes[1:]):
        L = l0 if izq is None else izq["x_absoluta"] + w
        R = l1 if der is None else der["x_absoluta"]
        pl, pr = (0.5 if izq is None else 1.0), (0.5 if der is None else 1.0)
        tramos.append([L, R, pl, pr, 0])
      K = len(libres)
      cap = [max(0, int(math.floor((R - L) / float(w)))) for L, R, _, _, _ in tramos]
      total = sum(max(0.0, R - L) for L, R, _, _, _ in tramos) or 1.0
      for t, c in zip(tramos, cap):
        t[4] = min(c, int(K * max(0.0, t[1] - t[0]) / total))
      resto = K - sum(t[4] for t in tramos)
      while resto > 0:
        # el siguiente logo va al tramo con más sitio libre por logo
        opciones = [i for i, t in enumerate(tramos) if t[4] < cap[i]]
        if not opciones:
          break
        i = max(opciones, key=lambda i: (tramos[i][1] - tramos[i][0]) / float(tramos[i][4] + 1))
        tramos[i][4] += 1
        resto -= 1
      it = iter(libres)
      usados = []
      for L, R, pl, pr, k in tramos:
        if not k:
          continue
        g = (R - L - k * w) / float(k - 1 + pl + pr)
        x = L + g * pl
        for _ in range(k):
          e = next(it)
          e["x_absoluta"] = int(round(x))
          usados.append(id(e))
          x += w + g
      sobran = set(id(e) for e in libres) - set(usados)
      if sobran:
        zonas[zn]["elementos"] = [e for e in zonas[zn]["elementos"] if id(e) not in sobran]

  def _arquitectura_gl(self, zonas, warnings):
    """v1.03 (gl_estandar, por defecto ON): construye cada Goal Line con la arquitectura aprobada

        |h| logo cerca |h| ANIM |h| logo x k (tras la portería) |h| ANIM |h| logo corner |h|

    - 1 ANIM ZONE a cada lado de la portería (config "anims_gl_lado"; >1 -> separadas por un logo).
    - k (logos tras la portería) automático: el que deja el bloque del goal más cerca de CUOTA_GOAL del ancho
      del GL (aprendido de las referencias; ~26%), penalizando aplastar las ANIM ZONES o quedarse sin hueco.
      Con "goal_auto": False se usa qty_goal tal cual.
    - Huecos iguales, bordes incluidos; las ANIM ZONES a su ancho real mientras el hueco llegue a ~1,5 alturas,
      y si no, comprimidas lo justo hasta el stretch_limit. GLR en espejo del GLL.
    Si no cabe (o hay edge case, logo under, corner partido, offset...) no toca nada y sigue el motor de siempre.
    -> True si ha reconstruido las dos Goal Lines."""
    c = self.config
    if (not c.get("gl_estandar", True) or not c.get("even_spacing") or c.get("logo_under") or c.get("corner_logo")
        or c.get("stretch_fit_per") or (c.get("gl_offset") or 0) or self.res_izq or self.res_der
        or self.goal_pos is not None or self.goal_line <= 0 or not self.archivos.get("static_logo")
        or not self.anim_files):
      return False
    W = float(self.goal_line)
    lw = float(self.logo_w)
    n_lado = max(1, int(c.get("anims_gl_lado") or 1))
    cap = int(c.get("max_anim_gl") or 0)
    if cap > 0:
      n_lado = max(1, min(n_lado, cap // 2))
    hueco_obj = float(c.get("hueco_gl") or round(self.h_total * 225.0 / 144.0))
    s_lim = max(0.0, min(0.9, float(c.get("stretch_limit") or 0) / 100.0))
    w_min, w_max = self.anim_w * (1.0 - s_lim), float(self.anim_w)
    cuota_obj = float(c.get("cuota_goal") or CUOTA_GOAL)
    ov = c.get("overrides") or {}
    if ov.get("allow_no_goal_logos") and int(c.get("qty_goal") or 0) == 0:
      # v1.08: el usuario confirmó en el chat porterías SIN logos (aviso de arquitectura): 0 no es "Auto"
      opciones = [0]
    # v1.09: qty_goal pedido en el chat (lock) -> se usa tal cual; 0 sigue siendo Auto salvo allow_no_goal_logos
    elif c.get("goal_auto", True) and not ("qty_goal" in (ov.get("locks") or ()) and int(c.get("qty_goal") or 0) > 0):
      opciones = range(1, 10)
    else:
      opciones = [int(c.get("qty_goal") or 0)]
    n_anims = 2 * n_lado
    mejor = None
    for k in opciones:
      if k < 0:
        continue
      n_logos = 2 + k + 2 * (n_lado - 1)
      n_huecos = n_logos + n_anims + 1
      libre = W - n_logos * lw
      w_a = max(w_min, min(w_max, (libre - n_huecos * hueco_obj) / n_anims))
      hueco = (libre - n_anims * w_a) / n_huecos
      if hueco < max(1.0, self.m_gl):
        continue
      cuota = (k * lw + max(0, k - 1) * hueco) / W
      # puntos: distancia a la cuota aprendida (en %), + deformación de las ANIM ZONES (%) y hueco por debajo
      # del objetivo (%) como penalización: a igualdad, antes 1 logo menos que ANIM ZONES aplastadas
      compr = 100.0 * (w_max - w_a) / w_max
      corto = 100.0 * max(0.0, hueco_obj - hueco) / hueco_obj
      clave = (100.0 * abs(cuota - cuota_obj) + 0.6 * compr + 0.1 * corto, compr)
      if mejor is None or clave < mejor[0]:
        mejor = (clave, k, w_a, hueco)
    if mejor is None:
      return False
    _, k, w_a, hueco = mejor

    # secuencia (simétrica: vale igual para GLL y GLR)
    lado = []
    for i in range(n_lado):
      lado.append("A")
      if i < n_lado - 1:
        lado.append("S")
    secuencia = ["L"] + lado + ["G"] * k + lado[::-1] + ["L"]

    nuevos = {}
    for z0 in (0, self.w_total - self.goal_line):
      nombre = next((n for n, z in zonas.items()
                     if z.get("x_inicio") == z0 and z.get("width") == self.goal_line), None)
      if nombre is None:
        return False
      viejos = zonas[nombre]["elementos"]
      if any(e["tipo"] not in ("static_logo", "anim_zone") for e in viejos):
        return False
      idx_viejos = [e.get("anim_idx") for e in sorted(viejos, key=lambda e: e["x_absoluta"])
                    if e["tipo"] == "anim_zone" and e.get("anim_idx") is not None]
      if z0 > 0:
        idx_viejos = idx_viejos[::-1]   # GLR: el que se conserva es el del lado de la portería/corner
      # anchos enteros primero y el resto repartido en huecos iguales (sin acumular redondeos)
      ancho_a = max(1, int(round(w_a)))
      anchos = [ancho_a if t == "A" else int(lw) for t in secuencia]
      h_int = (self.goal_line - sum(anchos)) / float(len(secuencia) + 1)
      els, acum = [], 0
      ia = 0
      for i, t in enumerate(secuencia):
        xi = int(round(z0 + h_int * (i + 1) + acum))
        acum += anchos[i]
        if t == "A":
          idx = idx_viejos[ia] if ia < len(idx_viejos) else self.get_anim_idx()
          ia += 1
          els.append({"tipo": "anim_zone", "width": anchos[i], "offset_x": 0.0, "anim_idx": idx, "x_absoluta": xi})
        else:
          e = {"tipo": "static_logo", "width": anchos[i], "x_absoluta": xi}
          if t == "S":
            e["is_fill"] = True
          els.append(e)
      if els[0]["x_absoluta"] < z0 or els[-1]["x_absoluta"] + els[-1]["width"] > z0 + self.goal_line:
        return False
      if any(b["x_absoluta"] < a["x_absoluta"] + a["width"] for a, b in zip(els, els[1:])):
        return False
      nuevos[nombre] = els
    for nombre, els in nuevos.items():
      zonas[nombre]["elementos"] = els
    while "goal_overlap" in warnings:
      warnings.remove("goal_overlap")
    self.gl_repartido = True
    self.gl_estandar_info = {"qty_goal": k, "anims_lado": n_lado, "anim_w": round(w_a, 1), "hueco": round(hueco, 1)}
    debug(f"GL estándar: goal={k} logos, {n_lado} ANIM/lado, ANIM {w_a:.0f}px (nativo {self.anim_w}), hueco {hueco:.0f}px")
    return True

  def _repartir_gl(self, zonas, warnings):
    """v0.67/v0.68 (even_spacing): reparte cada Goal Line con todos sus elementos equidistantes:

        |h| logo cerca |h| ANIM |h| logo |h| logo |h| logo |h| ANIM |h| logo corner |h|

    Todos los huecos iguales, bordes incluidos. Prioridad: la menor compresión de las ANIM ZONES. El hueco
    mínimo buscado es ~1,5 alturas del strip (225 px a 144 px de alto, config "hueco_gl"): si sin comprimir ya
    se llega, las ANIM ZONES se quedan a su ancho y el hueco crece; si no, se comprimen solo lo justo para
    llegar, hasta el stretch_limit. Si aun así el hueco quedara por debajo del margen, no se toca nada."""
    c = self.config
    if (not c.get("even_spacing") or c.get("logo_under") or c.get("amplify") or (c.get("gl_offset") or 0)
        or self.res_izq or self.res_der or self.goal_pos is not None or self.goal_line <= 0
        or "goal_overlap" in warnings or "touchline_overlap" in warnings):
      return
    hueco_obj = float(c.get("hueco_gl") or round(self.h_total * 225.0 / 144.0))
    s_lim = max(0.0, min(0.9, float(c.get("stretch_limit") or 0) / 100.0))
    w_min, w_max = self.anim_w * (1.0 - s_lim), float(self.anim_w)
    planes = []
    for z0, z1 in ((0, self.goal_line), (self.w_total - self.goal_line, self.w_total)):
      zona = next((z for z in zonas.values() if z.get("x_inicio") == z0 and z.get("width") == z1 - z0), None)
      if zona is None:
        return
      els = sorted(zona["elementos"], key=lambda e: e["x_absoluta"])
      if any(e["tipo"] not in ("static_logo", "anim_zone") for e in els):
        return
      idx_a = [i for i, e in enumerate(els) if e["tipo"] == "anim_zone"]
      # los dos extremos tienen que ser logos (sin logos de los extremos ocultos) y debe haber ANIM ZONES
      if not idx_a or els[0]["tipo"] != "static_logo" or els[-1]["tipo"] != "static_logo":
        return
      if any(b - a == 1 for a, b in zip(idx_a, idx_a[1:])):
        return   # dos ANIM ZONES seguidas: no es una GL normal
      libre = (z1 - z0) - sum(e["width"] for e in els if e["tipo"] == "static_logo")
      k = len(idx_a)
      plan = None
      # v0.68: equidistantes; si no caben (logos muy anchos), el logo del extremo y el del corner pegados a
      # su ANIM ZONE (patrón de v0.67, como la referencia de Club Brugge Mastercard)
      for pegados in (set(), {idx_a[0] - 1, idx_a[-1]}):   # hueco i = entre els[i] y els[i+1]
        n_huecos = (len(els) - 1 - len(pegados)) + 2          # + los dos bordes
        w_a = (libre - n_huecos * hueco_obj) / float(k)
        w_a = max(w_min, min(w_max, w_a))
        hueco = (libre - k * w_a) / float(n_huecos)
        if hueco >= self.m_gl and hueco > 0:
          plan = (z0, els, pegados, w_a, hueco)
          break
      if plan is None:
        return
      planes.append(plan)
    nuevos = []
    for z0, els, pegados, w_a, hueco in planes:
      x, pos = z0 + hueco, []
      for i, e in enumerate(els):
        xi = int(round(x))
        ancho = max(1, int(round(x + w_a)) - xi) if e["tipo"] == "anim_zone" else e["width"]
        pos.append((e, xi, ancho))
        x = xi + ancho + (0 if i in pegados else hueco)
      # en enteros: ni solapes por redondeo ni salirse de la zona; si no, no se toca nada
      if pos[0][1] < z0 or pos[-1][1] + pos[-1][2] > z0 + self.goal_line:
        return
      if any(b[1] < a[1] + a[2] for a, b in zip(pos, pos[1:])):
        return
      nuevos.append(pos)
    for pos in nuevos:
      for e, xi, ancho in pos:
        e["x_absoluta"] = xi
        if e["tipo"] == "anim_zone":
          e["width"] = ancho
          e["offset_x"] = 0.0
        else:
          e.pop("offset_x", None)
    self.gl_repartido = True

  def _aplicar_stretch_fit(self, zonas, warnings, cb_start, cb_end):
    if not self.config.get("stretch_fit_per", False):
      return

    elementos_izq = []
    elementos_der = []

    for zona in zonas.values():
      for e in zona["elementos"]:
        if e["tipo"] == "center_board":
          continue

        if self.cb_width > 0:
          centro_e = e["x_absoluta"] + (e["width"] / 2.0)
          if centro_e >= cb_end:
            elementos_der.append(e)
          elif centro_e <= cb_start:
            elementos_izq.append(e)
          else:
            if centro_e < (self.w_total / 2.0):
              elementos_izq.append(e)
            else:
              elementos_der.append(e)
        else:
          elementos_izq.append(e)

    max_distorsion = 1.0

    def procesar_bloque(elementos, bound_left, bound_right):
      nonlocal max_distorsion
      if not elementos:
        return

      elementos.sort(key=lambda e: e["x_absoluta"])
      nuevos_datos = []

      for i, e in enumerate(elementos):
        orig_x = e["x_absoluta"]
        orig_w = e["width"]
        orig_end = orig_x + orig_w

        if i == 0:
          espacio_izq = orig_x - bound_left
          crecimiento_izq = max(0, espacio_izq)
        else:
          prev_end = elementos[i - 1]["x_absoluta"] + elementos[i - 1]["width"]
          espacio_izq = orig_x - prev_end
          crecimiento_izq = max(0, espacio_izq / 2.0)

        if i == len(elementos) - 1:
          espacio_der = bound_right - orig_end
          crecimiento_der = max(0, espacio_der)
        else:
          next_x = elementos[i + 1]["x_absoluta"]
          espacio_der = next_x - orig_end
          crecimiento_der = max(0, espacio_der / 2.0)

        nuevo_x = int(orig_x - crecimiento_izq)
        nuevo_end = int(orig_end + crecimiento_der)
        nuevo_w = nuevo_end - nuevo_x

        nuevos_datos.append({"x_absoluta": nuevo_x, "width": nuevo_w})

      for i, e in enumerate(elementos):
        orig_w = e["width"]
        e["x_absoluta"] = nuevos_datos[i]["x_absoluta"]
        e["width"] = nuevos_datos[i]["width"]

        if orig_w > 0:
          dist = e["width"] / float(orig_w)
          if dist > max_distorsion:
            max_distorsion = dist

    bound_izq = self.res_izq
    bound_der_izq = cb_start if self.cb_width > 0 else self.w_total - self.res_der
    procesar_bloque(elementos_izq, bound_izq, bound_der_izq)

    if self.cb_width > 0:
      bound_der = cb_end
      bound_der_der = self.w_total - self.res_der
      procesar_bloque(elementos_der, bound_der, bound_der_der)

    if max_distorsion > 1.15 and "stretch_fit_15" not in warnings:
      warnings.append("stretch_fit_15")

  def procesar(self):
    try:
      debug("Iniciando procesar()...")
      cb_start = (self.w_total / 2) - (self.cb_width / 2)
      cb_end = cb_start + self.cb_width

      z1_w = self.goal_line
      z2_start = z1_w
      z2_w = cb_start - z2_start
      z4_start = cb_end
      z4_w = (self.w_total - self.goal_line) - z4_start
      z5_start = self.w_total - self.goal_line
      z5_w = self.goal_line

      if self.config.get("amplify", False):
        debug("Entrando a modo procesar_amplify (Flexbox)...")
        return self.procesar_amplify(
            cb_start,
            cb_end,
            z1_w,
            z2_start,
            z2_w,
            z4_start,
            z4_w,
            z5_start,
            z5_w,
        )

      if not self.archivos.get("static_logo"):
        debug(
            "Entrando a modo procesar_fallback (sin logo)..."
        )
        return self.procesar_fallback(
            cb_start,
            cb_end,
            z1_w,
            z2_start,
            z2_w,
            z4_start,
            z4_w,
            z5_start,
            z5_w,
        )

      zonas = {
          "ZONA_1": {"x_inicio": 0, "width": z1_w, "elementos": []},
          "ZONA_2": {
              "x_inicio": int(z2_start),
              "width": int(z2_w),
              "elementos": [],
          },
          "ZONA_3": {
              "x_inicio": int(cb_start),
              "width": self.cb_width,
              "elementos": [],
          },
          "ZONA_4": {
              "x_inicio": int(z4_start),
              "width": int(z4_w),
              "elementos": [],
          },
          "ZONA_5": {
              "x_inicio": int(z5_start),
              "width": int(z5_w),
              "elementos": [],
          },
      }

      warnings = []
      if self.cb_width > 0:
        zonas["ZONA_3"]["elementos"].append({
            "tipo": "center_board",
            "width": self.cb_width,
            "x_absoluta": int(cb_start),
        })

      qty_goal = self.config.get("qty_goal", 1) or 0
      qty_corner = self.config.get("qty_corner", 1) or 0
      qty_cb = self.config.get("qty_cb", 1) or 0
      self.qty_tl = self.config.get("qty_tl", 1) or 0
      corner_logo_split = self.config.get("corner_logo", False)

      # --- BLINDAJE ARCHIE: Si Logo Under está ON, anulamos esquinas por defecto ---
      # v0.61: salvo que la config pida reservar los hotspots ("under_hotspots"): entonces el hueco de los
      # corners se respeta y las ANIM ZONES no se colocan encima de ellos (los logos se purgan igual abajo).
      if (self.config.get("logo_under", False) and not corner_logo_split
          and not self.config.get("under_hotspots", False)):
        qty_corner = 0

      max_anim_gl = self.config.get("max_anim_gl", 0)
      max_anim_tl = self.config.get("max_anim_tl", 0)
      cap_gl = max_anim_gl if max_anim_gl > 0 else None
      cap_tl = max_anim_tl if max_anim_tl > 0 else None

      def ancho_cluster(n, m):
        return n * self.logo_w + max(0, n - 1) * m if n > 0 else 0

      # v0.61: GL (zonas 1 y 5) con m_gl, TL (zonas 2 y 4, logos del CB) con m_tl
      m_gl, m_tl = self.m_gl, self.m_tl
      w_goal = ancho_cluster(qty_goal, m_gl)
      w_cb = ancho_cluster(qty_cb, m_tl)
      w_corner = ancho_cluster(qty_corner, m_gl)      # lado GL del corner (y extremos)
      w_corner_tl = ancho_cluster(qty_corner, m_tl)   # lado TL del corner

      hide_extreme_edges = self.config.get("hide_extreme_edges", False)
      self.margin = m_gl
      m_half = m_gl / 2.0
      m_half_tl = m_tl / 2.0

      if not hide_extreme_edges and qty_corner > 0:
        zonas["ZONA_1"]["elementos"].extend(
            self.place_logos(self.res_izq + m_half, qty_corner)
        )
        zonas["ZONA_5"]["elementos"].extend(
            self.place_logos(
                (self.w_total - self.res_der - m_half) - w_corner, qty_corner
            )
        )
        z1_left_bound = self.res_izq + m_half + w_corner
        z5_right_bound = (self.w_total - self.res_der - m_half) - w_corner
      else:
        z1_left_bound = self.res_izq + m_half
        z5_right_bound = self.w_total - self.res_der - m_half

      if corner_logo_split and qty_corner > 0:
        c1_start = z1_w - (w_corner / 2.0)
        c1_end = z1_w + (w_corner / 2.0)
        c2_start = z5_start - (w_corner / 2.0)
        c2_end = z5_start + (w_corner / 2.0)

        zonas["ZONA_1"]["elementos"].extend(
            self.place_logos(c1_start, qty_corner)
        )
        zonas["ZONA_4"]["elementos"].extend(
            self.place_logos(c2_start, qty_corner)
        )
      elif qty_corner > 0:
        # corner del fondo: un cluster en el GL (margen GL) y otro en el TL (margen TL)
        # v0.65: hueco propio entre el logo del GL y el del TL en el corner del fondo (_corner_gap, lo calcula
        # calcular_layout_data con even_spacing); sin él, el margen mínimo de siempre
        cg_half = (self.config.get("_corner_gap") or 0) / 2.0
        c1_start = (z1_w - max(m_half, cg_half)) - w_corner
        c1_end_logo = z2_start + max(m_half_tl, cg_half)
        c2_start = (z5_start - max(m_half_tl, cg_half)) - w_corner_tl
        c2_end_logo = z5_start + max(m_half, cg_half)

        zonas["ZONA_1"]["elementos"].extend(
            self.place_logos(c1_start, qty_corner)
        )
        self.margin = m_tl
        zonas["ZONA_2"]["elementos"].extend(
            self.place_logos(c1_end_logo, qty_corner)
        )
        zonas["ZONA_4"]["elementos"].extend(
            self.place_logos(c2_start, qty_corner)
        )
        self.margin = m_gl
        zonas["ZONA_5"]["elementos"].extend(
            self.place_logos(c2_end_logo, qty_corner)
        )

        c1_end = c1_end_logo + w_corner_tl
        c2_end = c2_end_logo + w_corner
      else:
        c1_start = z1_w - m_half
        c1_end = z2_start + m_half_tl
        c2_start = z5_start - m_half_tl
        c2_end = z5_start + m_half

      gl_offset_pct = self.config.get("gl_offset", 0) / 100.0
      anchor_1 = z1_w * (0.5 + gl_offset_pct)
      if self.goal_pos is not None:  # v0.52: portería en posición absoluta (ignora la zona negra)
        anchor_1 = self.goal_pos + z1_w * gl_offset_pct

      if qty_goal > 0:
        gl1_start = anchor_1 - (w_goal / 2.0)
        gl1_end = anchor_1 + (w_goal / 2.0)
        zonas["ZONA_1"]["elementos"].extend(
            self.place_logos(gl1_start, qty_goal)
        )
        w_avail_1L = gl1_start - z1_left_bound
        w_avail_1R = c1_start - gl1_end
      else:
        gl1_start = anchor_1
        gl1_end = anchor_1
        w_avail_1L = c1_start - z1_left_bound
        w_avail_1R = 0

      if w_avail_1L < 0 or (qty_goal > 0 and w_avail_1R < 0):
        warnings.append("goal_overlap")

      zonas["ZONA_1"]["elementos"].extend(
          self.place_fill(w_avail_1L, z1_left_bound, max_anims=cap_gl)
      )
      if qty_goal > 0:
        zonas["ZONA_1"]["elementos"].extend(
            self.place_fill(w_avail_1R, gl1_end, max_anims=cap_gl)
        )

      self.margin = m_tl
      m_half = m_half_tl
      if self.cb_width == 0:
        cb_center = self.w_total / 2.0
        if qty_cb > 0:
          cb_cluster_start = cb_center - (w_cb / 2.0)
          cb_cluster_end = cb_center + (w_cb / 2.0)
          zonas["ZONA_2"]["elementos"].extend(
              self.place_logos(cb_cluster_start, qty_cb)
          )
          w_avail_2 = cb_cluster_start - c1_end
          w_avail_4 = c2_start - cb_cluster_end
          tl_left_end = cb_cluster_start
          tl_right_start = cb_cluster_end
        else:
          w_avail_2 = c2_start - c1_end
          w_avail_4 = 0
          tl_left_end = cb_center
          tl_right_start = cb_center

        if w_avail_2 < 0 or (qty_cb > 0 and w_avail_4 < 0):
          warnings.append("touchline_overlap")
        zonas["ZONA_2"]["elementos"].extend(
            self.place_fill(w_avail_2, c1_end, max_anims=cap_tl)
        )
        if qty_cb > 0:
          zonas["ZONA_4"]["elementos"].extend(
              self.place_fill(w_avail_4, cb_cluster_end, max_anims=cap_tl)
          )
      else:
        if qty_cb > 0:
          cb_logo_z2_start = (cb_start - m_half) - w_cb
          cb_logo_z4_start = cb_end + m_half
          zonas["ZONA_2"]["elementos"].extend(
              self.place_logos(cb_logo_z2_start, qty_cb)
          )
          zonas["ZONA_4"]["elementos"].extend(
              self.place_logos(cb_logo_z4_start, qty_cb)
          )

          w_avail_2 = cb_logo_z2_start - c1_end
          w_avail_4 = c2_start - (cb_logo_z4_start + w_cb)
          tl_left_end = cb_logo_z2_start
          tl_right_start = cb_logo_z4_start + w_cb
        else:
          w_avail_2 = (cb_start - m_half) - c1_end
          w_avail_4 = c2_start - (cb_end + m_half)
          tl_left_end = cb_start - m_half
          tl_right_start = cb_end + m_half

        if w_avail_2 < 0 or w_avail_4 < 0:
          warnings.append("touchline_overlap")
        zonas["ZONA_2"]["elementos"].extend(
            self.place_fill(w_avail_2, c1_end, max_anims=cap_tl)
        )
        zonas["ZONA_4"]["elementos"].extend(
            self.place_fill(w_avail_4, tl_right_start, max_anims=cap_tl)
        )

      self.margin = m_gl
      m_half = m_gl / 2.0
      anchor_5 = z5_w * (0.5 - gl_offset_pct)
      anchor_5_abs = z5_start + anchor_5
      if self.goal_pos is not None:
        anchor_5_abs = self.w_total - self.goal_pos - z5_w * gl_offset_pct

      if qty_goal > 0:
        gl5_start = anchor_5_abs - (w_goal / 2.0)
        gl5_end = anchor_5_abs + (w_goal / 2.0)
        zonas["ZONA_5"]["elementos"].extend(
            self.place_logos(gl5_start, qty_goal)
        )
        w_avail_5L = gl5_start - c2_end
        w_avail_5R = z5_right_bound - gl5_end
      else:
        gl5_start = anchor_5_abs
        gl5_end = anchor_5_abs
        w_avail_5L = z5_right_bound - c2_end
        w_avail_5R = 0

      if w_avail_5L < 0 or (qty_goal > 0 and w_avail_5R < 0):
        warnings.append("goal_overlap")

      zonas["ZONA_5"]["elementos"].extend(
          self.place_fill(w_avail_5L, c2_end, max_anims=cap_gl)
      )
      if qty_goal > 0:
        zonas["ZONA_5"]["elementos"].extend(
            self.place_fill(w_avail_5R, gl5_end, max_anims=cap_gl)
        )

      # --- 6. POST-PROCESADO LOGO UNDER (Con Space-Around proporcional PURO POR ZONA) ---
      if self.config.get("logo_under"):
        debug(
            "Iniciando post-procesado Logo Under PURGADO Y"
            " EQUIDISTANTE..."
        )
        try:
          # 1. PURGA TOTAL: En modo Logo Under, eliminamos TODOS los static_logos previos de las zonas
          # (ya sean de relleno 'is_fill', de porterías 'qty_goal', o de clústeres de touchline).
          # Respetamos únicamente el Center Board (Zona 3) y las Anim Zones ya calculadas.
          for z_name in [
              "ZONA_1",
              "ZONA_2",
              "ZONA_4",
              "ZONA_5",
          ]:  # No tocamos ZONA_3 (Center Board)
            zonas[z_name]["elementos"] = [
                e
                for e in zonas[z_name]["elementos"]
                if e["tipo"] != "static_logo"
            ]

          N_gl = int(self.config.get("qty_gl_under", 1))
          N_tl = int(self.config.get("qty_tl_under", 1))

          def gen_equi(x1, x2, N):
            res = []
            if N <= 0 or x2 <= x1:
              return res
            w_avail = x2 - x1
            max_possible = math.floor(w_avail / self.logo_w)
            N = min(N, max_possible)
            if N <= 0:
              return res
            if N == 1:
              res.append({
                  "tipo": "static_logo",
                  "width": self.logo_w,
                  "x_absoluta": int(x1 + (w_avail - self.logo_w) / 2),
              })
            else:
              # Space-Around puro: Separación S y S/2 en los extremos
              S = (w_avail - N * self.logo_w) / float(N)
              S = max(0.0, S)
              for i in range(N):
                pos = x1 + (S / 2.0) + i * (self.logo_w + S)
                res.append({
                    "tipo": "static_logo",
                    "width": self.logo_w,
                    "x_absoluta": int(pos),
                })
            return res

          # Coordenadas limpias de fronteras físicas por zona
          lu_z1_start = (
              z1_left_bound
              if (not hide_extreme_edges and qty_corner > 0)
              else self.res_izq
          )
          lu_c1_start = c1_start if qty_corner > 0 else z1_w
          lu_c1_end = c1_end if qty_corner > 0 else z2_start
          lu_c2_start = c2_start if qty_corner > 0 else z5_start
          lu_c2_end = c2_end if qty_corner > 0 else z5_start
          lu_z5_end = (
              z5_right_bound
              if (not hide_extreme_edges and qty_corner > 0)
              else self.w_total - self.res_der
          )

          # v0.61: con hotspots reservados la rejilla cubre la zona entera (también el hueco de corners y CB,
          # que es justo donde queremos ver la marca); las ANIM ZONES ya se han apartado de esos huecos.
          if self.config.get("under_hotspots", False):
            lu_z1_start = self.res_izq
            lu_c1_start = z1_w
            lu_c1_end = z2_start
            lu_c2_start = z5_start
            lu_c2_end = z5_start
            lu_z5_end = self.w_total - self.res_der
            tl_left_end = cb_start if self.cb_width > 0 else self.w_total / 2.0
            tl_right_start = cb_end if self.cb_width > 0 else self.w_total / 2.0

          # 2. GENERACIÓN UNIFORME PURA SIN SUBDIVISIÓN DE PORTERÍAS NI CLÚSTERES
          # ZONA 1: De extremo izquierdo hasta frontera de corner/zona 2
          zonas["ZONA_1"]["elementos"].extend(
              gen_equi(lu_z1_start, lu_c1_start, N_gl)
          )

          # ZONA 2: Desde frontera de corner/zona 1 hasta el Center Board (o mitad)
          zonas["ZONA_2"]["elementos"].extend(
              gen_equi(lu_c1_end, tl_left_end, N_tl)
          )

          # ZONA 4: Desde el Center Board (o mitad) hasta frontera de corner/zona 5
          zonas["ZONA_4"]["elementos"].extend(
              gen_equi(tl_right_start, lu_c2_start, N_tl)
          )

          # ZONA 5: De frontera de corner/zona 4 hasta extremo derecho
          zonas["ZONA_5"]["elementos"].extend(
              gen_equi(lu_c2_end, lu_z5_end, N_gl)
          )

          # v0.70: rejilla alineada con las ANIM ZONES y grupos de logos con cantidades fijas
          limites_lu = {
              "ZONA_1": (lu_z1_start, lu_c1_start), "ZONA_2": (lu_c1_end, tl_left_end),
              "ZONA_4": (tl_right_start, lu_c2_start), "ZONA_5": (lu_c2_end, lu_z5_end)}
          alineado = False
          if self.config.get("even_spacing", False) and self.config.get("under_hotspots", False):
            try:
              alineado = self._under_alineado(zonas, limites_lu, hide_extreme_edges)
            except Exception as e_al:
              traceback.print_exc()
              log_error(f"Logo Under alineado falló: {e_al}")
              alineado = False
          # v0.69: entre dos ANIM ZONES siempre queda al menos un logo entero a la vista (frozen)
          if self.config.get("even_spacing", False) and not alineado:
            self._separadores_under(zonas, {
                "ZONA_1": (lu_z1_start, lu_c1_start), "ZONA_2": (lu_c1_end, tl_left_end),
                "ZONA_4": (tl_right_start, lu_c2_start), "ZONA_5": (lu_c2_end, lu_z5_end)})

          # 3. Clasificación de 'animated' o 'frozen' según colisión con Anim Zones
          all_anims = []
          for z_name, z_data in zonas.items():
            for e in z_data["elementos"]:
              if e["tipo"] == "anim_zone":
                all_anims.append(e)

          for z_name, z_data in [
              ("ZONA_1", zonas["ZONA_1"]),
              ("ZONA_2", zonas["ZONA_2"]),
              ("ZONA_4", zonas["ZONA_4"]),
              ("ZONA_5", zonas["ZONA_5"]),
          ]:
            for e in z_data["elementos"]:
              if e["tipo"] == "static_logo":
                logo_start = e["x_absoluta"]
                logo_end = logo_start + e["width"]
                is_anim = False
                for az in all_anims:
                  az_s = az["x_absoluta"]
                  az_e = az_s + az["width"]
                  if logo_start < az_e and logo_end > az_s:
                    is_anim = True
                    break
                e["logo_under_type"] = "animated" if is_anim else "frozen"
                e["freeze_on_frame_1"] = not is_anim

          for z_name in zonas.keys():
            zonas[z_name]["elementos"].sort(key=lambda e: e["x_absoluta"])

        except Exception as e:
          traceback.print_exc()
          log_error(
              f"Error CRÍTICO dentro del bloque Logo Under: {e}"
          )

      if not self.config.get("logo_under"):
        self._espaciar_clusters(zonas, cb_start, cb_end)
        if not self._arquitectura_gl(zonas, warnings):   # v1.03
          self._repartir_gl(zonas, warnings)
        self._aplicar_stretch_fit(zonas, warnings, cb_start, cb_end)

      return {
          "proyecto": "AE_EXPORT",
          "dimensiones_globales": {"width": self.w_total, "height": self.h_total},
          "archivos_fuente": self.archivos,
          "zonas": zonas,
          "warnings": warnings,
      }
    except Exception as e:
      traceback.print_exc()
      log_error(f"Error CRÍTICO en procesar(): {e}")
      raise e

  def procesar_amplify(
      self, cb_start, cb_end, z1_w, z2_start, z2_w, z4_start, z4_w, z5_start, z5_w
  ):
    zonas = {
        "ZONA_1": {"x_inicio": 0, "width": z1_w, "elementos": []},
        "ZONA_2": {"x_inicio": int(z2_start), "width": int(z2_w), "elementos": []},
        "ZONA_3": {
            "x_inicio": int(cb_start),
            "width": self.cb_width,
            "elementos": [],
        },
        "ZONA_4": {"x_inicio": int(z4_start), "width": int(z4_w), "elementos": []},
        "ZONA_5": {"x_inicio": int(z5_start), "width": int(z5_w), "elementos": []},
    }

    warnings = []
    if self.cb_width > 0:
      zonas["ZONA_3"]["elementos"].append({
          "tipo": "center_board",
          "width": self.cb_width,
          "x_absoluta": int(cb_start),
      })

    stretch = self.config.get("stretch_limit", 10) / 100.0
    squash_logos = self.config.get("squash_logos", False)

    qty_goal = self.config.get("qty_goal", 1)
    qty_tl = self.config.get("qty_tl", 1)

    def fill_zone_flexbox(z_name, z_width, z_start, target_logos):
      if z_width <= 0:
        return

      best_A = 0
      best_L = 0
      best_Sa = 1.0
      best_Sl = 1.0
      found_combo = False

      if target_logos == 0:
        max_a = int((z_width + self.margin) // max(1, self.anim_w)) + 1
        for a_test in range(max_a, 0, -1):
          req_w = a_test * self.anim_w
          if req_w <= z_width:
            best_A, best_L = a_test, 0
            found_combo = True
            break
          elif stretch > 0:
            factor = z_width / float(req_w) if req_w > 0 else 1.0
            if factor >= (1.0 - stretch) and factor > 0:
              best_A, best_L = a_test, 0
              best_Sa = factor if squash_logos else factor
              found_combo = True
              break
      else:
        max_total_items = (
            int((z_width + self.margin) // max(1, min(self.anim_w, self.logo_w)))
            + 2
        )

        for total_items in range(max_total_items * 2, 1, -1):
          a_test = total_items // 2
          l_test = total_items - a_test

          if target_logos > 0:
            l_test = min(l_test, target_logos)

          if a_test < 1 or l_test < 1:
            continue

          req_w = a_test * self.anim_w + l_test * self.logo_w
          if req_w <= z_width:
            best_A, best_L = a_test, l_test
            found_combo = True
            break
          elif stretch > 0:
            factor = z_width / float(req_w) if req_w > 0 else 1.0
            if factor >= (1.0 - stretch) and factor > 0:
              best_A, best_L = a_test, l_test
              best_Sa = factor if squash_logos else 1.0
              best_Sl = (
                  factor
                  if squash_logos
                  else (
                      (z_width - a_test * self.anim_w) / float(l_test * self.logo_w)
                      if (l_test * self.logo_w) > 0
                      else 1.0
                  )
              )
              if best_Sl >= (1.0 - stretch) and best_Sl > 0:
                found_combo = True
                break

      if not found_combo and target_logos > 0:
        best_A = 0
        max_logos = int(z_width // max(1, self.logo_w))
        if max_logos >= 1:
          best_L = min(max_logos, target_logos)
          best_Sl = 1.0
        else:
          best_L = 1
          best_Sl = max(0.1, z_width / float(self.logo_w))

        if z_name in ["ZONA_1", "ZONA_5"]:
          warnings.append("goal_overlap")
        else:
          warnings.append("touchline_overlap")
      elif not found_combo and target_logos == 0:
        best_A = 1
        best_L = 0
        best_Sa = max(0.1, z_width / float(self.anim_w))

      items = []
      a_count, l_count = best_A, best_L

      while a_count > 0 or l_count > 0:
        if l_count >= a_count and l_count > 0:
          items.append(
              {"tipo": "static_logo", "w": max(1, int(self.logo_w * best_Sl))}
          )
          l_count -= 1
        if a_count > 0:
          items.append(
              {"tipo": "anim_zone", "w": max(1, int(self.anim_w * best_Sa))}
          )
          a_count -= 1
        if l_count > 0 and l_count > a_count:
          items.append(
              {"tipo": "static_logo", "w": max(1, int(self.logo_w * best_Sl))}
          )
          l_count -= 1

      if not items:
        return

      if z_name in ["ZONA_4", "ZONA_5"]:
        items.reverse()

      if self.config.get("invert_order", False):
        items.reverse()

      total_items_w = sum(item["w"] for item in items)
      S = max(0, z_width - total_items_w)
      N = len(items)
      G = S / float(N) if N > 0 else 0

      cx = z_start + (G / 2.0)
      for item in items:
        elem = {"tipo": item["tipo"], "width": item["w"], "x_absoluta": int(cx)}
        if item["tipo"] == "anim_zone":
          elem["anim_idx"] = self.get_anim_idx()
        else:
          elem["logo_under_type"] = "frozen"
          elem["freeze_on_frame_1"] = True
        zonas[z_name]["elementos"].append(elem)
        cx += item["w"] + G

    fill_zone_flexbox("ZONA_1", z1_w - self.res_izq, self.res_izq, qty_goal)
    fill_zone_flexbox("ZONA_2", z2_w, z2_start, qty_tl)
    fill_zone_flexbox("ZONA_4", z4_w, z4_start, qty_tl)
    fill_zone_flexbox("ZONA_5", z5_w - self.res_der, z5_start, qty_goal)

    return {
        "proyecto": "AE_EXPORT",
        "dimensiones_globales": {"width": self.w_total, "height": self.h_total},
        "archivos_fuente": self.archivos,
        "zonas": zonas,
        "warnings": warnings,
    }

  def procesar_fallback(
      self, cb_start, cb_end, z1_w, z2_start, z2_w, z4_start, z4_w, z5_start, z5_w
  ):
    zonas = {
        "ZONA_1": {"x_inicio": 0, "width": z1_w, "elementos": []},
        "ZONA_2": {"x_inicio": int(z2_start), "width": int(z2_w), "elementos": []},
        "ZONA_3": {
            "x_inicio": int(cb_start),
            "width": self.cb_width,
            "elementos": [],
        },
        "ZONA_4": {"x_inicio": int(z4_start), "width": int(z4_w), "elementos": []},
        "ZONA_5": {"x_inicio": int(z5_start), "width": int(z5_w), "elementos": []},
        "ZONA_FALLBACK": {
            "x_inicio": 0,
            "width": self.w_total,
            "elementos": [],
        },
    }
    if self.cb_width > 0:
      zonas["ZONA_FALLBACK"]["elementos"].append({
          "tipo": "center_board",
          "width": self.cb_width,
          "x_absoluta": int(cb_start),
      })

    left_w = cb_start - self.res_izq
    n_left = int((left_w + self.margin) // (self.anim_w + self.margin))
    if n_left > 0:
      gap = (left_w - n_left * self.anim_w) / max(1, n_left)
      cx = self.res_izq + gap / 2.0
      for _ in range(n_left):
        zonas["ZONA_FALLBACK"]["elementos"].append({
            "tipo": "anim_zone",
            "width": self.anim_w,
            "x_absoluta": int(cx),
            "anim_idx": self.get_anim_idx(),
        })
        cx += self.anim_w + gap

    right_w = self.w_total - self.res_der - cb_end
    n_right = int((right_w + self.margin) // (self.anim_w + self.margin))
    if n_right > 0:
      gap = (right_w - n_right * self.anim_w) / max(1, n_right)
      cx = cb_end + gap / 2.0
      for _ in range(n_right):
        zonas["ZONA_FALLBACK"]["elementos"].append({
            "tipo": "anim_zone",
            "width": self.anim_w,
            "x_absoluta": int(cx),
            "anim_idx": self.get_anim_idx(),
        })
        cx += self.anim_w + gap

    warnings = []
    self._aplicar_stretch_fit(zonas, warnings, cb_start, cb_end)

    return {
        "proyecto": "AE_EXPORT",
        "dimensiones_globales": {"width": self.w_total, "height": self.h_total},
        "archivos_fuente": self.archivos,
        "zonas": zonas,
        "warnings": warnings,
    }


def segmentos_arquitectura(datos, h_total, w_total):
  """Geometría de la imagen de arquitectura (3 filas: GL izq, touchline, GL der).

  Devuelve ((res_w, res_h), [(x_ini_master, x_fin_master, x_res, y_res) x 3]).
  La usan generar_imagen_arquitectura y el reproductor de la preview, para que
  ambos coloquen cada tramo del strip exactamente en el mismo sitio.
  """
  z1_w = datos["zonas"]["ZONA_1"]["width"]
  z2_s = datos["zonas"]["ZONA_2"]["x_inicio"]
  z4_e = (
      datos["zonas"]["ZONA_4"]["x_inicio"] + datos["zonas"]["ZONA_4"]["width"]
  )
  z5_s = datos["zonas"]["ZONA_5"]["x_inicio"]
  z234_w = max(1, z4_e - z2_s)

  def tramo(x1, x2):
    x1, x2 = sorted([max(0, min(x1, w_total)), max(0, min(x2, w_total))])
    return x1, x2

  t1, t2, t5 = tramo(0, z1_w), tramo(z2_s, z4_e), tramo(z5_s, w_total)

  v_gap = int(h_total * 2.8)
  top_margin = int(h_total * 2.8)
  res_h = top_margin + (h_total * 3) + (v_gap * 2)

  y1 = top_margin
  y2 = top_margin + h_total + v_gap
  y3 = top_margin + (h_total * 2) + (v_gap * 2)

  x_c1 = 0
  x_c2 = int((z234_w - (t2[1] - t2[0])) / 2)
  x_c5 = max(0, z234_w - (t5[1] - t5[0]))

  return (z234_w, res_h), [
      (t1[0], t1[1], x_c1, y1),
      (t2[0], t2[1], x_c2, y2),
      (t5[0], t5[1], x_c5, y3),
  ]


def generar_imagen_arquitectura(
    master, datos, h_total, w_total, gl_offset_pct, bg_color=(0, 0, 0, 0),
    resample=None, max_png_width=16000
):
  def safe_crop(img, x1, y1, x2, y2):
    x1, x2 = sorted([max(0, min(x1, img.width)), max(0, min(x2, img.width))])
    y1, y2 = sorted([max(0, min(y1, img.height)), max(0, min(y2, img.height))])
    return img.crop((x1, y1, x2, y2))

  (z234_w, res_h), segs = segmentos_arquitectura(datos, h_total, w_total)
  (s1, x_c1, y1), (s2, x_c2, y2), (s5, x_c5, y3) = (
      (seg[0], seg[2], seg[3]) for seg in segs
  )

  # v0.98: 2 rows -> las Goal Lines a su alto real (sin la franja de arriba, que no tiene pantalla)
  from amplify import franjas_arquitectura
  (v1a, v1b), (v2a, v2b), (v5a, v5b) = franjas_arquitectura(datos, h_total)
  c1 = safe_crop(master, s1, v1a, segs[0][1], v1b)
  c2 = safe_crop(master, s2, v2a, segs[1][1], v2b)
  c5 = safe_crop(master, s5, v5a, segs[2][1], v5b)

  res = Image.new("RGBA", (z234_w, res_h), bg_color)

  res.paste(c1, (x_c1, y1 + v1a), c1 if c1.mode == "RGBA" else None)
  res.paste(c2, (x_c2, y2 + v2a), c2 if c2.mode == "RGBA" else None)
  res.paste(c5, (x_c5, y3 + v5a), c5 if c5.mode == "RGBA" else None)

  font_size = max(40, int(h_total * 0.7))
  try:
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    font_path = os.path.join(base_dir, "Assets", "Montserrat-Bold.ttf")
    font = ImageFont.truetype(font_path, size=font_size)
  except IOError:
    font = ImageFont.load_default()

  draw = ImageDraw.Draw(res)
  text_color = (100, 100, 100, 255)

  def draw_label(text, cx, bottom_y, anchor="mb"):
    draw.text((cx, bottom_y), text, fill=text_color, font=font, anchor=anchor)

  def draw_bracket(cx, text_y):
    bw = int(h_total * 10)
    bh = int(h_total * 0.5)
    lw = max(3, int(h_total * 0.05))

    base_y = text_y + int(h_total * 0.15)
    bx1 = cx - (bw // 2)
    bx2 = cx + (bw // 2)

    draw.line([(bx1, base_y), (bx2, base_y)], fill=text_color, width=lw)
    draw.line([(bx1, base_y), (bx1, base_y + bh)], fill=text_color, width=lw)
    draw.line([(bx2, base_y), (bx2, base_y + bh)], fill=text_color, width=lw)

  def draw_dashed_vertical(x, text_y):
    bh = int(h_total * 0.5)
    base_y = text_y + int(h_total * 0.15)
    lw = max(3, int(h_total * 0.05))
    dash_len = int(h_total * 0.15)

    y = base_y
    y_end = base_y + bh
    while y < y_end:
      draw.line(
          [(x, y), (x, min(y + dash_len, y_end))], fill=text_color, width=lw
      )
      y += dash_len * 2

  z1_w = datos["zonas"]["ZONA_1"]["width"]
  z5_w = datos["zonas"]["ZONA_5"]["width"]

  cx_g1 = x_c1 + int(z1_w * (0.5 + gl_offset_pct))
  cx_g5 = x_c5 + int(z5_w * (0.5 - gl_offset_pct))
  goal_pos = ((datos.get("config") or {}).get("edge_case") or {}).get("goal_position")
  if goal_pos is not None:  # v0.52: misma posición absoluta que usa el motor
    cx_g1 = x_c1 + int(goal_pos + z1_w * gl_offset_pct) - segs[0][0]
    cx_g5 = x_c5 + int(w_total - goal_pos - z5_w * gl_offset_pct) - segs[2][0]

  text_y1 = y1 - int(h_total * 1.3)
  text_y2 = y2 - int(h_total * 0.5)
  text_y3 = y3 - int(h_total * 1.3)

  draw_bracket(cx_g1, text_y1)
  draw_label("GOAL LEFT", cx_g1, text_y1)
  draw_label("GOAL LINE LEFT", x_c1, text_y1, anchor="lb")
  draw_label("CORNER", x_c1 + c1.width, text_y1, anchor="rb")
  draw_dashed_vertical(x_c1 + c1.width - max(1, int(h_total * 0.02)), text_y1)

  geo_amp = datos.get("amplify_geo")   # v0.95: estadios de 2 rows
  if geo_amp:
    from amplify import etiqueta
    texto_tl = "TOUCHLINE · " + etiqueta(geo_amp)
  else:
    texto_tl = "TOUCHLINE"
  draw_label(texto_tl, x_c2 + (c2.width / 2), text_y2)

  draw_bracket(cx_g5, text_y3)
  draw_label("CORNER", x_c5, text_y3, anchor="lb")
  draw_dashed_vertical(x_c5 + max(1, int(h_total * 0.02)), text_y3)
  draw_label("GOAL RIGHT", cx_g5, text_y3)
  draw_label("GOAL LINE RIGHT", x_c5 + c5.width, text_y3, anchor="rb")

  # max_png_width=None (preview) evita el reescalado final: la UI ya escala al mostrar
  if max_png_width and res.width > max_png_width:
    ratio = max_png_width / float(res.width)
    new_h = int(res.height * ratio)
    if resample is not None:
      resamp = resample
    else:
      try:
        resamp = Image.Resampling.LANCZOS
      except AttributeError:
        resamp = Image.LANCZOS
    res = res.resize((max_png_width, new_h), resamp)

  return res


def calcular_layout_data(
    w_total, h_total, goal_line, cb_width, margin, archivos_cargados, config
):
  """v1.03: cálculo de siempre + Touchline equidistante (todos los huecos iguales, bordes incluidos)."""
  # v1.13: NO LOGOS BETWEEN ANIM ZONES -> ANIM ZONES seguidas por todo el perímetro (ver mega_zona.py)
  if config.get("no_logos_entre_anims"):
    import mega_zona
    return mega_zona.calcular(calcular_layout_data, w_total, h_total, goal_line, cb_width, margin,
                              archivos_cargados, config)
  datos = _calcular_layout(w_total, h_total, goal_line, cb_width, margin, archivos_cargados, config)
  try:
    _tl_equidistante(datos, config, margin)
  except Exception as e:
    log_error(f"TL equidistante: {e}")
  # v1.04: LOGO UNDER sin logos medio tapados entre ANIM ZONES + ANIM A/B de izquierda a derecha
  from logo_under import postprocesar
  postprocesar(datos, config, margin)
  return datos


def _tl_equidistante(datos, config, margin):
  """v1.03 (tl_equidistante, por defecto ON con even_spacing): reparte los elementos de cada Touchline
  (ZONA_2 / ZONA_4) con huecos iguales, bordes incluidos, sin cambiar anchos ni orden. En AMPLIFY se reparte
  cada fila por separado. No toca nada si el hueco resultante quedara por debajo del margen del TL."""
  if (not datos or not config.get("even_spacing") or not config.get("tl_equidistante", True)
      or config.get("logo_under") or config.get("stretch_fit_per")):
    return
  m_tl = config.get("margin_tl")
  m_tl = margin if m_tl is None or m_tl < 0 else m_tl
  for zn in ("ZONA_2", "ZONA_4"):
    z = (datos.get("zonas") or {}).get(zn)
    if not z or not z.get("elementos"):
      continue
    if any(e["tipo"] not in ("static_logo", "anim_zone") for e in z["elementos"]):
      continue
    filas = {}
    for e in z["elementos"]:
      filas.setdefault((e.get("y"), e.get("h")), []).append(e)
    z0, W = z["x_inicio"], z["width"]
    planes = []
    for els in filas.values():
      els = sorted(els, key=lambda e: e["x_absoluta"])
      if els[0]["x_absoluta"] < z0 or els[-1]["x_absoluta"] + els[-1]["width"] > z0 + W:
        planes = None   # fila que no cabe en la zona (2nd row recortada...): no se toca la zona
        break
      hueco = (W - sum(e["width"] for e in els)) / float(len(els) + 1)
      if hueco < max(1.0, m_tl):
        planes = None
        break
      pos, acum = [], 0
      for i, e in enumerate(els):
        pos.append((e, int(round(z0 + hueco * (i + 1) + acum))))
        acum += e["width"]
      planes.append(pos)
    if not planes:
      continue
    for pos in planes:
      for e, xi in pos:
        e["x_absoluta"] = xi
        e.pop("offset_x", None) if e["tipo"] == "static_logo" else e.update(offset_x=0.0)


def _calcular_layout(
    w_total, h_total, goal_line, cb_width, margin, archivos_cargados, config
):
  # v0.95: AMPLIFY en el touchline -> dos pasadas del motor de siempre (GL a 1 fila, TL a 1st + 2nd), ver amplify.py
  if config.get("amplify"):
    from amplify import calcular_layout_amplify
    return calcular_layout_amplify(_calcular_layout, w_total, h_total, goal_line, cb_width, margin,
                                   archivos_cargados, config)
  dist = Distribuidor(w_total, h_total, goal_line, cb_width, margin, archivos_cargados, config)
  datos = dist.procesar()
  # v0.67: si las Goal Lines ya se han repartido con hueco uniforme, el logo GL del corner ya queda separado
  # del TL (como en las arquitecturas optimizadas): no hace falta la 2ª pasada del hueco del corner.
  if datos and dist.gl_repartido:
    return datos
  # v0.65 (even_spacing): el par de logos GL/TL del corner del fondo se separa como el resto de elementos.
  # 1ª pasada con el margen mínimo -> se mide el hueco típico entre ANIM ZONE y logo -> 2ª pasada con ese hueco
  # en el corner (se reduce si así no cabe).
  if (datos and config.get("even_spacing") and not config.get("logo_under") and not config.get("amplify")
      and (config.get("qty_corner") or 0) > 0 and not config.get("corner_logo") and archivos_cargados.get("static_logo")):
    objetivo = _hueco_tipico(datos, goal_line, w_total)
    if objetivo and objetivo > margin:
      for factor in (1.0, 0.75, 0.5, 0.25):
        cg = objetivo * factor
        if cg <= margin:
          break
        prueba = Distribuidor(w_total, h_total, goal_line, cb_width, margin, archivos_cargados,
                              dict(config, _corner_gap=cg)).procesar()
        avisos = prueba.get("warnings", [])
        n_a = lambda d: sum(1 for z in d["zonas"].values() for e in z["elementos"] if e["tipo"] == "anim_zone")
        if "goal_overlap" not in avisos and "touchline_overlap" not in avisos and n_a(prueba) >= n_a(datos):
          return prueba
  return datos


def _hueco_tipico(datos, goal_line, w_total):
  """Mediana de los huecos entre una ANIM ZONE y el logo de al lado (GL y TL), sin contar el corner."""
  huecos = []
  for z in datos["zonas"].values():
    els = sorted((e for e in z["elementos"] if e["tipo"] in ("anim_zone", "static_logo")), key=lambda e: e["x_absoluta"])
    for a, b in zip(els, els[1:]):
      if (a["tipo"] == "anim_zone") != (b["tipo"] == "anim_zone"):
        g = b["x_absoluta"] - (a["x_absoluta"] + a["width"])
        if g > 0:
          huecos.append(g)
  if not huecos:
    return 0
  huecos.sort()
  return huecos[len(huecos) // 2]