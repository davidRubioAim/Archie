"""
nas_campaigns.py (v0.58)
Localiza en el NAS la carpeta de cada campaña y sus ELEMENTS.

Estructura:  <raíz>\\Brands\\<BRAND>\\<CÓDIGO>\\Output\\Elements\\*.mov
  - La raíz es la primera accesible de NAS_ROOTS (o de la variable NAS_ROOTS en Config/.env, separadas por ;).
  - No se usa el nombre de la carpeta de la brand (ADIDAS, VOLKSWAGEN...): se recorren todas las carpetas
    y subcarpetas de Brands (hasta SCAN_DEPTH niveles) y se indexa cada carpeta cuyo nombre EMPIECE por un
    código (ADID-RMXX-261001, también con _ o espacios, con o sin texto detrás).
  - El índice código -> ruta se guarda en Config/nas_index.json para no recorrer el NAS en cada arranque.

Los ELEMENTS se clasifican con auto_import.detectar_tipo (LOGO / ANIM / BG / CB en el nombre).
Arquitecturas guardadas: <CÓDIGO>\\Output\\Elements\\Archie\\<Estadio>.json

v0.97: tras cada escaneo se mira en segundo plano qué campañas tienen ELEMENTS (.mov con etiqueta en
Output\\Elements o en sus subcarpetas) y se guarda en el índice ("elements"), para que la lista ON THE NAS
pueda enseñar por defecto solo esas.
"""
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from auto_import import detectar_tipo, EXTENSIONES_ELEMENTS
from duraciones import representantes  # v1.16
from campaign_loader import normalizar_codigo, codigo_valido

NAS_ROOTS = (r"\\192.168.110.242\Motion Team", r"\\192.168.20.242\Motion Team")
BRANDS_DIR = "Brands"
ELEMENTS_REL = ("Output", "Elements")
ARCHIE_DIR = "Archie"
INDEX_FILE = "nas_index.json"
PROBE_TIMEOUT = 6      # s: un recurso SMB que no responde puede tardar ~20 s en fallar
RESCAN_MIN_S = 60
SCAN_DEPTH = 3         # niveles bajo Brands en los que se buscan carpetas de campaña (Brands\<BRAND>\[...]\<CÓDIGO ...>)
# v0.60: la carpeta puede llevar texto detrás del código: "ABNB-LIGA-251201 - AD 2 - Airbnb x LaLiga"
CODE_PREFIX_RE = re.compile(r"^\s*([A-Z0-9]{4})[-_ ]([A-Z0-9]{4})[-_ ](\d{6})(?!\d)")      # s: una campaña que no está en el índice provoca un reescaneo, como mucho uno por minuto

ELEMENTS_WORKERS = 8   # v0.97: carpetas Elements que se miran a la vez al revisar qué campañas tienen ELEMENTS
ELEMENTS_DEPTH = 3     # niveles de subcarpetas dentro de Elements
IGNORAR_SUB = {"ARCHIE", "OLD", "ARCHIVE", "BACKUP", "TEMP", "TMP"}

REQUIRED = ("anim_zone", "static_logo", "background")
NOMBRES = {"anim_zone": "ANIM", "static_logo": "LOGO", "background": "BG", "center_board": "CB",
           "background_small": "BG SMALL"}   # v1.19: BG SMALL es opcional (no está en REQUIRED)
UNICOS = ("static_logo", "background", "center_board", "background_small")   # uno por campaña (varios -> review)

# Estados de los ELEMENTS de una campaña
ST_NO_NAS = "no_nas"            # NAS inaccesible
ST_NOT_FOUND = "not_found"      # no hay carpeta de la campaña / no hay Elements
ST_INCOMPLETE = "incomplete"    # faltan BG, ANIM o LOGO
ST_REVIEW = "review"            # hay varios archivos de un mismo tipo (LOGO o BG): elegir a mano
ST_READY = "ready"


def raices():
    env = [r.strip() for r in (os.getenv("NAS_ROOTS") or "").split(";") if r.strip()]
    return env or list(NAS_ROOTS)


def _contar_en(ed):
    """Nº de ficheros con etiqueta (LOGO/ANIM/BG/CB) en una carpeta Elements y sus subcarpetas. Bloqueante."""
    n = [0]

    def rec(path, depth):
        try:
            entradas = list(os.scandir(path))
        except OSError:
            return
        for e in entradas:
            if e.name.startswith((".", "_", "$", "#")):
                continue
            try:
                if e.is_dir():
                    if depth < ELEMENTS_DEPTH and e.name.strip().upper() not in IGNORAR_SUB:
                        rec(e.path, depth + 1)
                elif e.name.lower().endswith(EXTENSIONES_ELEMENTS) and detectar_tipo(e.name):
                    n[0] += 1
            except OSError:
                pass
    rec(ed, 1)
    return n[0]


def _isdir_timeout(path, timeout=PROBE_TIMEOUT):
    res = [False]
    t = threading.Thread(target=lambda: res.__setitem__(0, os.path.isdir(path)), daemon=True)
    t.start()
    t.join(timeout)
    return res[0]


def codigo_de_carpeta(nombre):
    """'ABNB-LIGA-251201 - AD 2 - Airbnb x LaLiga' -> ('ABNB-LIGA-251201', 'AD 2 - Airbnb x LaLiga'); si no, (None, '')."""
    m = CODE_PREFIX_RE.match(nombre.upper())
    if not m:
        return None, ""
    code = "-".join(m.groups())
    resto = nombre[m.end():].strip(" -_·.")
    return code, resto


def safe_name(text):
    return re.sub(r'[<>:"/\\|?*]+', "_", str(text or "")).strip().strip(".") or "Stadium"


def _ceder_paso(max_s=8.0):
    """v1.11: mientras Archie lee los ELEMENTS de la campaña abierta (ffmpeg por SMB), el escaneo de CAMPAIGNS
    espera: las dos cosas a la vez contra el mismo NAS hacían que cada lectura tardase varios segundos."""
    try:
        from frame_cache import FRAME_CACHE
    except Exception:
        return
    fin = time.time() + max_s
    while FRAME_CACHE.leyendo() and time.time() < fin:
        time.sleep(0.05)


class NasIndex:
    def __init__(self, config_dir, log=print):
        self.config_dir = config_dir
        self.log = log
        self.root = None
        self.codes = {}          # CÓDIGO -> carpeta de la campaña
        self.brand_dirs = {}     # prefijo (ADID) -> carpeta de la brand (para el aviso cuando falta la campaña)
        self.titles = {}         # CÓDIGO -> texto de la carpeta detrás del código ("AD 2 - Airbnb x LaLiga")
        self.elements = {}       # v0.97: CÓDIGO -> nº de ELEMENTS en Output\Elements (y subcarpetas)
        self.revisando = None    # v0.97: (hechas, total) mientras se revisan los ELEMENTS de todas
        self.scanned_at = None
        self.lock = threading.Lock()
        self.scan_lock = threading.Lock()
        self._last_scan_ts = 0.0
        self._last_scan_ok = False
        self._leer_cache()

    # ------------------------------------------------------------ caché
    def _cache_path(self):
        return os.path.join(self.config_dir, INDEX_FILE)

    def _leer_cache(self):
        try:
            with open(self._cache_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            self.codes = data.get("codes", {})
            self.brand_dirs = data.get("brand_dirs", {})
            self.titles = data.get("titles", {})
            self.elements = data.get("elements", {})
            self.scanned_at = data.get("scanned_at")
            self.root = data.get("root")
        except Exception:
            pass

    def _guardar_cache(self):
        try:
            os.makedirs(self.config_dir, exist_ok=True)  # v1.04: equipo nuevo sin Config/
            with open(self._cache_path(), "w", encoding="utf-8") as f:
                json.dump({"root": self.root, "scanned_at": self.scanned_at, "codes": self.codes,
                           "brand_dirs": self.brand_dirs, "titles": self.titles, "elements": self.elements},
                          f, ensure_ascii=False, indent=1)
        except OSError:
            pass

    # ------------------------------------------------------------ NAS
    def buscar_raiz(self):
        """Primera raíz con carpeta Brands accesible, o None."""
        for r in raices():
            if _isdir_timeout(os.path.join(r, BRANDS_DIR)):
                return r
        return None

    def escanear(self):
        """Recorre Brands\\*\\ y rehace el índice. Devuelve True si el NAS respondió. Bloqueante (usar en hilo)."""
        with self.scan_lock:
            ok = self._escanear()
            self._last_scan_ts, self._last_scan_ok = time.time(), ok
            return ok

    def escanear_si_toca(self):
        """Reescanea si hace más de RESCAN_MIN_S del último escaneo. Devuelve si el NAS respondió."""
        with self.scan_lock:
            if time.time() - self._last_scan_ts < RESCAN_MIN_S:
                return self._last_scan_ok
        return self.escanear()

    def _escanear(self):
        root = self.buscar_raiz()
        if not root:
            self.log("  [NAS] Ninguna raíz accesible: " + " | ".join(raices()))
            return False
        brands = os.path.join(root, BRANDS_DIR)
        codes, brand_dirs, titles = {}, {}, {}
        repetidos = {}   # v1.11: código -> todas sus carpetas, cuando hay más de una
        t0 = time.time()
        n_dirs = [0]

        def recorrer(path, depth, brand_path):
            # v0.60: se baja por todas las subcarpetas (hasta SCAN_DEPTH) y se para en cuanto una empieza por un código
            _ceder_paso()
            try:
                entradas = [e for e in os.scandir(path) if e.is_dir()]
            except OSError:
                return
            n_dirs[0] += 1
            for e in entradas:
                code, titulo = codigo_de_carpeta(e.name)
                if code:
                    if code not in codes:
                        codes[code] = e.path
                        titles[code] = titulo
                    else:
                        repetidos.setdefault(code, [(codes[code], titles[code])]).append((e.path, titulo))
                    brand_dirs.setdefault(code[:4], brand_path or path)
                elif depth < SCAN_DEPTH and not e.name.startswith((".", "$", "#")):
                    recorrer(e.path, depth + 1, brand_path or e.path)

        if not _isdir_timeout(brands):
            self.log(f"  [NAS] No se puede listar {brands}")
            return False
        recorrer(brands, 1, None)
        # v1.11: si hay varias carpetas con el mismo código (p. ej. 'MAST-UEFA-260402' vieja, solo con PSDs, y
        # 'MAST-UEFA-260402 - CLICK TO PAY' con los vídeos), se usa la que tiene ELEMENTS (la que más tenga).
        for code, candidatas in repetidos.items():
            _ceder_paso()
            cuentas = [(_contar_en(os.path.join(ruta, *ELEMENTS_REL)), i) for i, (ruta, _) in enumerate(candidatas)]
            n, i = max(cuentas, key=lambda c: (c[0], -c[1]))
            if n > 0:
                codes[code], titles[code] = candidatas[i]
            self.log(f"  [NAS] {code}: {len(candidatas)} carpetas con el mismo código; se usa "
                     f"'{os.path.basename(codes[code])}' ({n} ELEMENTS)")
        with self.lock:
            self.root, self.codes, self.brand_dirs, self.titles = root, codes, brand_dirs, titles
            self.scanned_at = time.strftime("%Y-%m-%d %H:%M")
        self._guardar_cache()
        self.log(f"  [NAS] {len(codes)} campañas indexadas ({n_dirs[0]} carpetas leídas, {time.time() - t0:.1f} s).")
        return True

    def disponibles(self):
        """[(código, título de la carpeta)] ordenados, para la lista de campañas del NAS."""
        with self.lock:
            return sorted((c, self.titles.get(c, "")) for c in self.codes)

    # ------------------------------------------------------------ v0.97: qué campañas tienen ELEMENTS
    def tiene_elements(self, code):
        """True / False, o None si todavía no se ha mirado."""
        with self.lock:
            n = self.elements.get(code)
        return None if n is None else n > 0

    def contar_elements(self, code):
        """Nº de .mov con etiqueta (LOGO/ANIM/BG/CB) en Output\\Elements y sus subcarpetas. Bloqueante."""
        ed = self.elements_dir(code) if self.carpeta(code) else None
        return _contar_en(ed) if ed else 0

    def marcar_elements(self, code, n):
        with self.lock:
            self.elements[code] = int(n)

    def revisar_elements(self, progreso=None):
        """Cuenta los ELEMENTS de todas las campañas del índice (en paralelo). Bloqueante (usar en hilo).
        progreso(hechas, total) se llama de vez en cuando (desde este hilo)."""
        codes = [c for c, _ in self.disponibles()]
        total, hechas = len(codes), [0]
        self.revisando = (0, total)

        def uno(code):
            try:
                n = self.contar_elements(code)
            except Exception:
                n = 0
            self.marcar_elements(code, n)
            hechas[0] += 1
            self.revisando = (hechas[0], total)
            if progreso and (hechas[0] % 8 == 0 or hechas[0] == total):   # v1.11: el contador sube a menudo
                progreso(hechas[0], total)
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=ELEMENTS_WORKERS) as ex:
            list(ex.map(uno, codes))
        with self.lock:
            for c in [c for c in self.elements if c not in self.codes]:
                del self.elements[c]
        self.revisando = None
        self._guardar_cache()
        con = sum(1 for c in codes if self.elements.get(c))
        self.log(f"  [NAS] ELEMENTS revisados: {con}/{total} campañas con ELEMENTS ({time.time() - t0:.1f} s).")

    def carpeta(self, code):
        with self.lock:
            return self.codes.get(code)

    def elements_dir(self, code):
        """Carpeta Output\\Elements de la campaña (exista o no). None si ni siquiera se conoce la brand."""
        base = self.carpeta(code)
        if base:
            return os.path.join(base, *ELEMENTS_REL)
        brand = self.brand_dirs.get(code[:4])
        if brand:
            return os.path.join(brand, code, *ELEMENTS_REL)
        return None

    def ruta_esperada(self, code):
        """Ruta para el aviso: la real si se conoce, si no el patrón con <BRAND>."""
        ruta = self.elements_dir(code)
        if ruta:
            return ruta
        root = self.root or raices()[0]
        return os.path.join(root, BRANDS_DIR, "<BRAND>", code, *ELEMENTS_REL)

    def archie_dir(self, code):
        ed = self.elements_dir(code)
        return os.path.join(ed, ARCHIE_DIR) if ed and self.carpeta(code) else None

    # ------------------------------------------------------------ ELEMENTS
    def inspeccionar(self, code, rescan_if_missing=True):
        """-> dict(status, files, missing, ambiguous, path). Bloqueante (usar en hilo)."""
        info = {"status": ST_NOT_FOUND, "files": None, "missing": list(REQUIRED), "ambiguous": [],
                "path": self.ruta_esperada(code)}
        if not self.carpeta(code) and rescan_if_missing:
            # Carpeta nueva desde el último escaneo (o índice vacío): se reescanea una vez
            if not self.escanear_si_toca():
                info["status"] = ST_NO_NAS
                return info
            info["path"] = self.ruta_esperada(code)
        if not self.carpeta(code):
            if not self.root and not self.buscar_raiz():
                info["status"] = ST_NO_NAS
            return info

        ed = self.elements_dir(code)
        info["path"] = ed
        if not _isdir_timeout(ed):
            if not _isdir_timeout(self.carpeta(code)):
                info["status"] = ST_NO_NAS if not self.buscar_raiz() else ST_NOT_FOUND
            return info
        try:
            nombres = sorted(os.listdir(ed), key=str.lower)
        except OSError:
            return info

        por_tipo = {"anim_zone": [], "static_logo": [], "background": [], "center_board": [], "background_small": []}
        for n in nombres:
            ruta = os.path.join(ed, n)
            if n.startswith(".") or not n.lower().endswith(EXTENSIONES_ELEMENTS) or not os.path.isfile(ruta):
                continue
            t = detectar_tipo(n)
            if t in por_tipo:
                por_tipo[t].append(ruta)

        if not any(por_tipo.values()):
            return info   # carpeta Elements vacía = Elements no encontrados
        # v1.16: versiones de duración (10 / 15 / 20 / 30 s) del mismo ELEMENT cuentan como uno
        por_tipo = {t: representantes(lst) for t, lst in por_tipo.items()}

        anims = por_tipo["anim_zone"]
        files = {"anim_zones": anims or [None], "anim_zone": anims[0] if anims else None,
                 "static_logo": None, "background": None, "center_board": None, "background_small": None}
        ambiguous = []
        for t in UNICOS:
            if len(por_tipo[t]) == 1:
                files[t] = por_tipo[t][0]
            elif len(por_tipo[t]) > 1:
                ambiguous.append(t)
        missing = [t for t in REQUIRED if not por_tipo[t]]
        info.update(files=files, missing=missing, ambiguous=ambiguous,
                    status=ST_INCOMPLETE if missing else (ST_REVIEW if ambiguous else ST_READY))
        return info


# ---------------------------------------------------------------- textos (inglés, para los PMs)
def mensaje(code, info):
    st, path = info["status"], info.get("path") or ""
    if st == ST_NO_NAS:
        return ("The NAS could not be reached (" + " / ".join(raices()) + ").\n\n"
                "Please check your network or VPN connection and press Refresh.")
    if st == ST_NOT_FOUND:
        return (f"Elements not found for campaign {code}.\n\n"
                f"Please contact the Studio to request the Elements (BG, ANIM and LOGO) for this campaign "
                f"and make sure they are saved in:\n{path}\n\n"
                f"This campaign cannot be rendered until its Elements are available.")
    if st == ST_INCOMPLETE:
        faltan = ", ".join(NOMBRES[t] for t in info["missing"])
        return (f"Incomplete Elements for campaign {code}: {faltan} missing.\n\n"
                f"Please contact the Studio to request the missing Elements for this campaign "
                f"and make sure they are saved in:\n{path}\n\n"
                f"This campaign cannot be rendered until its Elements are complete.")
    if st == ST_REVIEW:
        tipos = " and ".join(NOMBRES[t] for t in info["ambiguous"])
        return (f"More than one {tipos} file was found for campaign {code}.\n\n"
                f"Open the FILES tab and drop the correct file before reviewing this campaign.")
    return ""
