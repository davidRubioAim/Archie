"""
strips_motor.py (v1.12, modo STRIPS)
Distribución de ELEMENTS (LOGO / ANIM) en un strip: la lógica del SYSTEM FILE sin hotspots, como si todo el
strip fuese una sola zona.

Reglas:
  - Cada ELEMENT se escala al alto del strip (aunque su alto nativo no sea 288).
  - Se empieza y se termina con LOGO, con el máximo de ANIMs posible y nunca dos ANIMs juntas. Entre ANIMs van
    1-3 logos (más logos juntos cuanto más pequeño es el logo).
  - Si no cabe LOGO+ANIM+LOGO se empieza con LOGO y se termina con ANIM; si tampoco, solo logos.
  - Si ni un logo cabe al alto del strip, se ajusta al ANCHO (strip en amarillo: revisión manual).
  - Espaciado: gap = (ancho strip - suma de anchos) / N elements; margen izquierdo = derecho = gap / 2.
    Gap mínimo = 10 % del alto del strip (los ELEMENTS nunca se tocan).

Un layout es una lista de items {"tipo": "static_logo" | "anim_zone", "src": índice de la ANIM, "frozen": bool}.
La geometría (x, ancho, alto) se recalcula siempre a partir de la lista: borrar, duplicar o añadir ELEMENTS
recoloca los gaps solo.

LOGO UNDER (logo con "LOGO UNDER" en el nombre o casilla Logo Under), como en las ZONES del SYSTEM FILE:
  - Los logos se reparten equidistantes por todo el strip (space-around: gap S entre logos y S/2 en los bordes),
    también los que quedan debajo de las ANIMs.
  - Las ANIMs van encima, centradas sobre un logo, con k logos a la vista entre cada dos ANIMs (k se elige en el
    selector de Layout). Los extremos del strip siempre son logos.
  - Los logos que no pisa ninguna ANIM se quedan en el frame 0; los que quedan debajo se animan.
  - Densidad de logos: 80 % del máximo que cabe con el gap mínimo (como Qty GL/TL Under en System Files).
  Los items llevan "u": [n logos de la rejilla, posición en la rejilla, k].

v1.14 · NO LOGOS BETWEEN ANIM ZONES (casilla del trabajo, como en System Files): solo ANIMs, tantas como quepan,
  alternando A / B..., con el sobrante repartido en huecos iguales (también en los bordes) y sin solaparse.
  Con LOGO UNDER los logos se quedan en su rejilla, debajo, y todos se animan (ninguno se queda en el frame 0).
  Los items llevan "m": 1.
"""
import copy
import math

import duraciones  # v1.16: versiones de 10 / 15 / 20 / 30 s y remap de tiempo

LOGO, ANIM = "static_logo", "anim_zone"
GAP_MIN_FRAC = 0.10          # gap mínimo = 10 % del alto del strip
MAX_LOGOS_GRUPO = 3
MAX_CANDIDATOS = 14          # layouts que se ofrecen en el selector de cada strip
UNDER_DENSIDAD = 0.8         # LOGO UNDER: logos de la rejilla = 80 % del máximo (como en System Files)
UNDER_MAX_K = 6              # LOGO UNDER: hasta 6 logos a la vista entre ANIMs en el selector
ASPECT_PEQUENO = 2.2         # logo con aspect < 2.2 -> "pequeño" (como REGLAS_DEFECTO del hotspot_solver)


class StripsError(Exception):
    """Operación que no se puede hacer (no cabe, dos ANIMs juntas...). El texto se enseña tal cual."""


# ---------------------------------------------------------------- medidas
def gap_minimo(h):
    return max(2, int(math.ceil(GAP_MIN_FRAC * h)))


def ancho_escalado(dim, h):
    """Ancho de un ELEMENT (w, h nativos) escalado al alto h del strip."""
    w0, h0 = dim
    if not w0 or not h0:
        return max(1, h)
    return max(1, int(round(w0 * h / float(h0))))


class Medidas:
    """Dimensiones nativas de los ELEMENTS de un trabajo: logo y una por ANIM (en orden)."""

    def __init__(self, logo, anims, under=False, sin_logos=False):
        self.logo = tuple(logo) if logo else None
        self.anims = [tuple(a) for a in anims if a]
        self.under = bool(under)   # LOGO UNDER
        self.sin_logos = bool(sin_logos)   # v1.14: NO LOGOS BETWEEN ANIM ZONES

    @property
    def hay_logo(self):
        return self.logo is not None

    @property
    def n_anims(self):
        return len(self.anims)

    def dim(self, item):
        if item["tipo"] == LOGO:
            return self.logo or (1, 1)
        return self.anims[item.get("src", 0) % max(1, self.n_anims)] if self.anims else (1, 1)


def _logo(frozen=False):
    return {"tipo": LOGO, "src": 0, "frozen": frozen}


def _anim(src, frozen=False):
    return {"tipo": ANIM, "src": src, "frozen": frozen}


# ---------------------------------------------------------------- geometría
def es_under(items):
    return bool(items) and "u" in items[0]


def es_mega(items):
    """v1.14: layout de NO LOGOS BETWEEN ANIM ZONES."""
    return bool(items) and any("m" in i for i in items)


def geometria(w, h, items, medidas):
    """Coloca los items en el strip. Devuelve dict:
      elementos: [{tipo, src, frozen, x, w, y, h, fit}]  ·  gap  ·  cabe (gap >= mínimo)  ·  fit (amarillo)."""
    if es_mega(items):
        return _geometria_mega(w, h, items, medidas)
    if es_under(items):
        return _geometria_under(w, h, items, medidas)
    n = len(items)
    if n == 0:
        return {"elementos": [], "gap": float(w), "cabe": True, "fit": False}
    gmin = gap_minimo(h)
    anchos = [ancho_escalado(medidas.dim(it), h) for it in items]
    altos = [h] * n
    fit = False
    if n == 1 and anchos[0] + gmin > w:
        # v1.12: ni un ELEMENT cabe al alto del strip -> se ajusta al ancho (amarillo, revisión manual)
        w0, h0 = medidas.dim(items[0])
        anchos[0] = max(1, w - gmin)
        altos[0] = max(1, min(h, int(round(h0 * anchos[0] / float(max(1, w0))))))
        fit = True
    gap = (w - sum(anchos)) / float(n)
    els = []
    x = gap / 2.0
    for it, aw, ah in zip(items, anchos, altos):
        e = dict(it)
        e.update({"x": int(round(x)), "w": aw, "y": (h - ah) // 2, "h": ah, "fit": fit})
        els.append(e)
        x += aw + gap
    return {"elementos": els, "gap": gap, "cabe": gap >= gmin - 1e-6, "fit": fit}


# ---------------------------------------------------------------- LOGO UNDER
def _rejilla(w, h, n, medidas):
    """n logos equidistantes (space-around). -> (ancho logo, gap S, x de cada logo)."""
    lw = ancho_escalado(medidas.logo or (1, 1), h)
    S = (w - n * lw) / float(n) if n else float(w)
    return lw, S, [S / 2.0 + i * (lw + S) for i in range(n)]


def _geometria_under(w, h, items, medidas):
    n = items[0]["u"][0]
    lw, S, xs = _rejilla(w, h, n, medidas)
    els = []
    for it in items:
        e = dict(it)
        if it["tipo"] == LOGO:
            x, ew = xs[it["u"][1]], lw
        else:
            ew = ancho_escalado(medidas.dim(it), h)
            x = xs[it["u"][1]] + lw / 2.0 - ew / 2.0        # centrada sobre su logo
            x = min(max(0.0, x), w - ew)
        e.update({"x": int(round(x)), "w": ew, "y": 0, "h": h, "fit": False})
        els.append(e)
    return {"elementos": els, "gap": S, "cabe": S >= gap_minimo(h) - 1e-6, "fit": False}


# ---------------------------------------------------------------- v1.14: NO LOGOS BETWEEN ANIM ZONES
def layout_mega(w, h, medidas):
    """Solo ANIMs (A, B... alternadas), tantas como quepan; con LOGO UNDER, la rejilla de logos debajo. None si no
    cabe ninguna ANIM."""
    if not medidas.n_anims:
        return None
    anchos = [ancho_escalado(a, h) for a in medidas.anims]
    total, n = 0, 0
    while total + anchos[n % len(anchos)] <= w:
        total += anchos[n % len(anchos)]
        n += 1
    if n == 0:
        return None
    items = []
    if medidas.under and medidas.hay_logo:
        logos = layout_under(w, h, medidas, 0) or []
        items = [dict(i, m=1) for i in logos]
    items += [{"tipo": ANIM, "src": j % medidas.n_anims, "frozen": False, "m": 1} for j in range(n)]
    return items


def _geometria_mega(w, h, items, medidas):
    els = []
    logos = [it for it in items if it["tipo"] == LOGO and "u" in it]
    if logos:
        lw, S, xs = _rejilla(w, h, logos[0]["u"][0], medidas)
        for it in logos:
            e = dict(it)
            e.update({"x": int(round(xs[it["u"][1]])), "w": lw, "y": 0, "h": h, "fit": False})
            els.append(e)
    anims = [it for it in items if it["tipo"] == ANIM]
    anchos = [ancho_escalado(medidas.dim(it), h) for it in anims]
    gap = (w - sum(anchos)) / float(len(anims) + 1) if anims else float(w)
    x = gap
    for it, aw in zip(anims, anchos):
        e = dict(it)
        e.update({"x": int(math.floor(x + 1e-6)), "w": aw, "y": 0, "h": h, "fit": False})
        els.append(e)
        x += aw + gap
    return {"elementos": els, "gap": gap, "cabe": gap >= -1e-6, "fit": False}


def _tapados(lw, S, aw):
    """Logos a cada lado del central que pisa una ANIM de ancho aw centrada sobre un logo."""
    p = lw + S
    r = 0
    while (r + 1) * p - lw / 2.0 < aw / 2.0 - 1e-6:     # el logo r+1 empieza antes de que acabe la ANIM
        r += 1
    return r


def layout_under(w, h, medidas, k, n=None):
    """Rejilla de n logos + ANIMs con k logos a la vista entre cada dos (k = 0: solo logos). None si no cabe.
    Sin n: 80 % del máximo, ±1 logo si así los dos extremos del strip quedan con los mismos logos a la vista."""
    if not medidas.hay_logo:
        return None
    if n is None:
        lw = ancho_escalado(medidas.logo, h)
        n_max = int(w // (lw + gap_minimo(h)))
        if n_max < 1:
            return None
        n0 = max(1, int(round(n_max * UNDER_DENSIDAD)))
        primero = None
        for nn in (n0, n0 - 1, n0 + 1):
            if not 1 <= nn <= n_max:
                continue
            items = layout_under(w, h, medidas, k, nn)
            if items is None:
                continue
            primero = primero or items
            if _extremos_iguales(items):
                return items
        return primero
    lw, S, xs = _rejilla(w, h, n, medidas)
    if S < gap_minimo(h) - 1e-6:
        return None
    centros = []
    if k > 0 and medidas.n_anims:
        aw = max(ancho_escalado(a, h) for a in medidas.anims)
        r = _tapados(lw, S, aw)
        bloque = 2 * r + 1
        # m ANIMs: m bloques tapados + (m-1)·k logos entre ANIMs + al menos 1 logo a la vista en cada extremo
        m = 0
        while (m + 1) * bloque + m * k + 2 <= n:
            m += 1
        if m == 0:
            return None
        libres = n - (m * bloque + (m - 1) * k)
        izq = libres // 2
        centros = [izq + r + j * (bloque + k) for j in range(m)]
    items = [{"tipo": LOGO, "src": 0, "frozen": False, "u": [n, i, k]} for i in range(n)]
    items += [{"tipo": ANIM, "src": j % max(1, medidas.n_anims), "frozen": False, "u": [n, c, k]}
              for j, c in enumerate(centros)]
    return items


def _extremos_iguales(items):
    n = items[0]["u"][0]
    pos = [i["u"][1] for i in items if i["tipo"] == ANIM]
    return not pos or pos[0] == n - 1 - pos[-1]


def candidatos_under(w, h, medidas):
    out, vistos = [], set()
    q = q_preferido(w, h, medidas)
    for k in sorted(range(1, UNDER_MAX_K + 1), key=lambda k: (k != q, k)):   # sugerido: k = logos por grupo
        items = layout_under(w, h, medidas, k)
        if not items:
            continue
        clave = tuple(i["u"][1] for i in items if i["tipo"] == ANIM)
        if clave in vistos:
            continue
        vistos.add(clave)
        out.append((etiqueta(items), items))
    solo = layout_under(w, h, medidas, 0)
    if solo:
        out.append((etiqueta(solo), solo))
    if not out:
        out.append(("1 × LOGO · fit", [_logo()]))
    return out


def _cabe(w, h, items, medidas):
    return geometria(w, h, items, medidas)["cabe"]


# ---------------------------------------------------------------- candidatos
def _secuencia(k, q, final_anim, n_anims):
    """L^q (A L^q)^k ; con final_anim: L^q (A L^q)^(k-1) A."""
    items = [_logo() for _ in range(q)]
    for i in range(k):
        items.append(_anim(i % max(1, n_anims)))
        if final_anim and i == k - 1:
            break
        items.extend(_logo() for _ in range(q))
    return items


def _max_k(w, h, q, final_anim, medidas):
    """Máximo de ANIMs que caben con grupos de q logos (búsqueda creciente, se corta al primer fallo)."""
    best = 0
    k = 1
    while True:
        if not _cabe(w, h, _secuencia(k, q, final_anim, medidas.n_anims), medidas):
            return best
        best = k
        k += 1
        if k > 500:
            return best


def _max_logos(w, h, medidas):
    best = 0
    m = 1
    while m <= 2000 and _cabe(w, h, [_logo() for _ in range(m)], medidas):
        best = m
        m += 1
    return best


def etiqueta(items):
    """Texto corto del layout: 'L·A·L·A·L (2 ANIM)', 'L(AL)×12 (12 ANIM)', '6 × LOGO'."""
    if not items:
        return "Empty"
    if es_mega(items):
        n_a = sum(1 for i in items if i["tipo"] == ANIM)
        n_l = len(items) - n_a
        return f"NO LOGOS · {n_a} ANIM" + (f" · {n_l} LOGO UNDER" if n_l else "")
    if es_under(items):
        n_l = sum(1 for i in items if i["tipo"] == LOGO)
        n_a = len(items) - n_l
        if not n_a:
            return f"UNDER · {n_l} × LOGO"
        k = items[0]["u"][2]
        return f"UNDER · {k} logo{'s' if k != 1 else ''} between ANIMs ({n_a} ANIM)"
    n_a = sum(1 for i in items if i["tipo"] == ANIM)
    n_l = len(items) - n_a
    if n_a == 0:
        return f"{n_l} × LOGO"
    letras = "".join("A" if i["tipo"] == ANIM else "L" for i in items)
    if len(letras) <= 11:
        txt = "·".join(letras)
    else:
        # compacta el patrón repetido: L(AL)×12 / LL(ALL)×5·A
        q = len(letras) - len(letras.lstrip("L"))
        bloque = "A" + "L" * q
        cuerpo = letras[q:]
        reps = 0
        while cuerpo.startswith(bloque):
            reps += 1
            cuerpo = cuerpo[len(bloque):]
        txt = f"{'L' * q}({bloque})×{reps}" + (f"·{'·'.join(cuerpo)}" if cuerpo else "")
    return f"{txt} ({n_a} ANIM)"


def candidatos(w, h, medidas):
    """Layouts posibles para un strip, el sugerido primero: [(etiqueta, items)].
    Sin logo: solo ANIMs (no puede haber dos juntas -> una). Sin ANIMs: solo logos."""
    if getattr(medidas, "sin_logos", False):   # v1.14: NO LOGOS BETWEEN ANIM ZONES
        mega = layout_mega(w, h, medidas)
        if mega:
            return [(etiqueta(mega), mega)]
    if medidas.under and medidas.hay_logo:
        return candidatos_under(w, h, medidas)[:MAX_CANDIDATOS]
    out = []
    vistos = set()

    def add(items):
        if not items:
            return
        clave = tuple((i["tipo"], i["src"]) for i in items)
        if clave in vistos or not _cabe(w, h, items, medidas):
            return
        vistos.add(clave)
        out.append((etiqueta(items), items))

    if not medidas.hay_logo:
        if medidas.n_anims:
            add([_anim(0)])
            if not out:   # ni una ANIM al alto del strip: ajustada al ancho
                out.append((etiqueta([_anim(0)]) + " · fit", [_anim(0)]))
        return out

    q_pref = q_preferido(w, h, medidas)
    if medidas.n_anims:
        # 1) simétricos L…L, del máximo de ANIMs hacia abajo; para cada k primero el q preferido
        ks = {q: _max_k(w, h, q, False, medidas) for q in range(1, MAX_LOGOS_GRUPO + 1)}
        k_top = max(ks.values())
        for k in range(k_top, 0, -1):
            for q in sorted(range(1, MAX_LOGOS_GRUPO + 1), key=lambda q: (abs(q - q_pref), q)):
                if ks[q] >= k:
                    add(_secuencia(k, q, False, medidas.n_anims))
        # 2) empiezan en LOGO y terminan en ANIM
        for q in range(1, MAX_LOGOS_GRUPO + 1):
            for k in range(_max_k(w, h, q, True, medidas), 0, -1):
                add(_secuencia(k, q, True, medidas.n_anims))
    # 3) solo logos
    m = _max_logos(w, h, medidas)
    for mm in range(m, 0, -1):
        add([_logo() for _ in range(mm)])
    if not out:   # 4) ni un logo al alto del strip: un logo ajustado al ancho (amarillo)
        out.append(("1 × LOGO · fit", [_logo()]))
    return _ordenar(out, w, h, medidas)[:MAX_CANDIDATOS]


def q_preferido(w, h, medidas):
    """Logos por grupo según el tamaño del logo: 1 si es ancho/medio, 2 si es pequeño (aspect < 2.2)."""
    lw, lh = medidas.logo or (1, 1)
    return 1 if lw / float(max(1, lh)) >= ASPECT_PEQUENO else 2


def _ordenar(cands, w, h, medidas):
    """El sugerido primero: simétrico (L…L) con el máximo de ANIMs; si no hay simétrico con ANIMs, L…A con el
    máximo de ANIMs; si no, solo logos (el máximo). El resto, en el orden de generación."""
    def info(items):
        n_a = sum(1 for i in items if i["tipo"] == ANIM)
        sim = items[0]["tipo"] == LOGO and items[-1]["tipo"] == LOGO
        return n_a, sim

    sim_con_anim = [c for c in cands if info(c[1])[0] > 0 and info(c[1])[1]]
    asim = [c for c in cands if info(c[1])[0] > 0 and not info(c[1])[1]]
    if sim_con_anim:
        sugerido = sim_con_anim[0]   # ya vienen del máximo de ANIMs hacia abajo y con el q preferido primero
    elif asim:
        sugerido = max(asim, key=lambda c: (info(c[1])[0], -len(c[1])))
    else:
        sugerido = cands[0]
    return [sugerido] + [c for c in cands if c is not sugerido]


def sugerido(w, h, medidas):
    return copy.deepcopy(candidatos(w, h, medidas)[0][1])


# ---------------------------------------------------------------- edición
def _sin_anims_juntas(items):
    return all(not (a["tipo"] == ANIM and b["tipo"] == ANIM) for a, b in zip(items, items[1:]))


def _validar(w, h, items, medidas, label):
    if es_mega(items):
        raise StripsError(f"{label}: 'No logos between anim zones' places the ANIMs automatically "
                          f"(untick it to edit the layout by hand).")
    if es_under(items):
        raise StripsError(f"{label}: in LOGO UNDER, change the distribution from the Layout menu "
                          f"(logos between ANIMs).")
    if not items:
        raise StripsError(f"{label}: a strip needs at least one element.")
    if not _sin_anims_juntas(items):
        raise StripsError(f"{label}: two ANIMs can't go together.")
    if len(items) > 1 and not _cabe(w, h, items, medidas):
        raise StripsError(f"No room in {label}. Adding another element would leave the elements touching. "
                          f"Delete one first or pick a lighter layout.")
    return items


def _no_under(items, label):
    if es_under(items) or es_mega(items):
        _validar(0, 0, items, None, label)


def borrar(w, h, items, i, medidas, label):
    _no_under(items, label)
    nuevo = copy.deepcopy(items)
    del nuevo[i]
    return _validar(w, h, nuevo, medidas, label)


def duplicar(w, h, items, i, medidas, label):
    _no_under(items, label)
    nuevo = copy.deepcopy(items)
    it = copy.deepcopy(items[i])
    if it["tipo"] == ANIM:
        nuevo[i + 1:i + 1] = [_logo(), it]   # A -> A L A' (nunca dos ANIMs juntas)
        if i + 3 < len(nuevo) and nuevo[i + 3]["tipo"] == ANIM:
            nuevo.insert(i + 3, _logo())
    else:
        nuevo.insert(i + 1, it)
    return _validar(w, h, nuevo, medidas, label)


def _siguiente_src(items, medidas):
    n = sum(1 for i in items if i["tipo"] == ANIM)
    return n % max(1, medidas.n_anims)


def anadir(w, h, items, i, tipo, medidas, label, src=None):
    """Añade un LOGO o una ANIM detrás del item i (i = -1: al principio). Con ANIM se meten los logos que hagan
    falta para que no quede junto a otra ANIM."""
    _no_under(items, label)
    nuevo = copy.deepcopy(items)
    pos = i + 1
    if tipo == LOGO:
        nuevo.insert(pos, _logo())
    else:
        if not medidas.n_anims:
            raise StripsError("Load an ANIM first.")
        bloque = [_anim(_siguiente_src(items, medidas) if src is None else src)]
        if pos > 0 and nuevo[pos - 1]["tipo"] == ANIM:
            bloque.insert(0, _logo())
        if pos < len(nuevo) and nuevo[pos]["tipo"] == ANIM:
            bloque.append(_logo())
        nuevo[pos:pos] = bloque
    return _validar(w, h, nuevo, medidas, label)


def reemplazar(w, h, items, i, tipo, medidas, label, src=0):
    _no_under(items, label)
    nuevo = copy.deepcopy(items)
    if tipo == ANIM and not medidas.n_anims:
        raise StripsError("Load an ANIM first.")
    nuevo[i] = _anim(src) if tipo == ANIM else _logo()
    return _validar(w, h, nuevo, medidas, label)


def congelar(items, i):
    nuevo = copy.deepcopy(items)
    nuevo[i]["frozen"] = not nuevo[i].get("frozen", False)
    return nuevo


def indice_en(geo, x):
    """Item del layout bajo la coordenada x del strip (o None)."""
    els = geo["elementos"]
    for i in range(len(els) - 1, -1, -1):     # en LOGO UNDER las ANIMs (al final) van encima de los logos
        e = els[i]
        if e["x"] <= x < e["x"] + e["w"]:
            return i
    return None


def insercion_en(geo, x):
    """Índice detrás del que se inserta al hacer clic en el hueco x (-1 = al principio)."""
    pos = -1
    for i, e in enumerate(geo["elementos"]):
        if e["x"] + e["w"] / 2.0 <= x:
            pos = i
    return pos


# ---------------------------------------------------------------- datos para el render
def logos_congelados_under(elementos):
    """LOGO UNDER (mismo criterio que System Files, logo_under.clasificar): los logos que no pisa ninguna ANIM
    se quedan en el frame 0; los que quedan debajo de una ANIM se animan con ella. Devuelve los índices de los
    logos congelados. 'elementos' usa x / w (geometria) o x_absoluta / width (datos de render)."""
    def caja(e):
        x = e.get("x_absoluta", e.get("x", 0))
        return x, x + e.get("width", e.get("w", 0))
    anims = [caja(e) for e in elementos if e.get("tipo") == ANIM]
    fijos = set()
    for i, e in enumerate(elementos):
        if e.get("tipo") != LOGO:
            continue
        x0, x1 = caja(e)
        if not any(min(x1, a1) - max(x0, a0) > 0 for a0, a1 in anims):
            fijos.add(i)
    return fijos


def datos_render(spec, items, medidas, archivos, bg_frozen=False, logo_under=False, logo_encima=False):
    """Datos con la estructura que lee render_rapido._Escena (una sola zona) + lo propio del strip."""
    w, h = int(spec["width"]), int(spec["height"])
    geo = geometria(w, h, items, medidas)
    anims = [a for a in (archivos.get("anim_zones") or []) if a]
    elementos = []
    for e in geo["elementos"]:
        el = {"tipo": e["tipo"], "x_absoluta": e["x"], "width": e["w"], "y": e["y"], "h": e["h"],
              "frozen": bool(e.get("frozen"))}
        if e["tipo"] == ANIM:
            el["anim_idx"] = e.get("src", 0)
        elementos.append(el)
    if logo_under:
        fijos = set() if es_mega(items) else logos_congelados_under(elementos)   # v1.14: sin logos, todos animados
        for i, el in enumerate(elementos):
            if el["tipo"] == LOGO:
                el["logo_under_type"] = "frozen" if i in fijos else "animated"
    datos = {
        "proyecto": "STRIP",
        "dimensiones_globales": {"width": w, "height": h},
        "fps": spec["fps"],
        "duracion_forzada": float(spec["duration"]),
        "bg_frozen": bool(bg_frozen),
        "archivos_fuente": {"background": archivos.get("background"), "static_logo": archivos.get("static_logo"),
                            "anim_zones": anims, "anim_zone": anims[0] if anims else None},
        "zonas": {"STRIP": {"x_inicio": 0, "width": w, "elementos": elementos}},
        "config": {"logo_under": bool(logo_under),
                   "logo_under_encima": bool(logo_under and logo_encima),   # v1.14: Logo under over Anim Zones
                   "no_logos_entre_anims": es_mega(items)},
        "strip": {"stadium": spec["stadium"], "display": spec["display"], "label": spec["label"],
                  "codec": spec["codec"], "ext": spec["ext"], "fit": geo["fit"],
                  "codec_sheet": spec.get("codec_sheet") or spec["codec"],      # v1.15: H.264 > 16384 px -> H.265
                  "nota_codec": spec.get("nota_codec", "")},
    }
    # v1.16: versión de duración de cada ELEMENT (10 / 15 / 20 / 30 s) más cercana a la del strip + remap de tiempo
    duraciones.aplicar(datos, spec["duration"])
    return datos


def remap_strip(spec, archivos):
    """v1.16: versión y factor de cada ELEMENT para la duración del strip (None si no hay versiones)."""
    return duraciones.resolver(archivos or {}, spec.get("duration"))
