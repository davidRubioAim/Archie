"""
Reproductor de vídeo de la Architecture Preview (v0.35).

Funciona como las instancias de Cinema 4D:
- Cada ELEMENT de vídeo se decodifica UNA sola vez (un proceso ffmpeg por archivo) a un proxy
  de baja resolución que se guarda en memoria. El proxy no depende de la arquitectura: cambiar
  sliders o volver a pulsar Create Architecture no vuelve a decodificar nada.
- La escena es una lista de instancias (archivo + posición en el strip). En cada tick se toma
  el frame del proxy de cada archivo y se pinta en todas sus instancias, directamente a la
  resolución de pantalla y solo en la parte visible (zoom/arrastre incluidos).
- Lo estático (textos, logos, center board, fondo si es imagen) se compone una vez como capa base.
- En pausa se sustituye el proxy por el frame a resolución completa (FRAME_CACHE).

v0.39: el mismo reloj y los mismos proxies pintan varias vistas (Architecture Preview y
System File Preview). Cada vista tiene su escena (capa base + dónde cae cada tramo del strip)
y sus callbacks de zoom/pintado; los vídeos se siguen decodificando una sola vez.
"""
import atexit
import math
import os
import subprocess
import threading
import time
import weakref

from PIL import Image, ImageTk

from moviepy.config import FFMPEG_BINARY
from moviepy.tools import cross_platform_popen_params

from frame_cache import FRAME_CACHE
from log_utils import debug, log_error

try:
    _BILINEAR = Image.Resampling.BILINEAR
except AttributeError:
    _BILINEAR = Image.BILINEAR

PLAYER_FPS = 12                         # frames por segundo de la reproducción (y de los proxies)
PROXY_LADDER = (24, 48, 96, 144, 216, 288)
PROXY_BUDGET = 700 * 1024 * 1024        # memoria máxima para proxies de todos los ELEMENTS
RESUME_DELAY_MS = 900                   # reanudar tras dejar de tocar sliders

_READERS = weakref.WeakSet()


def sobre(dst, img, pos):
    """v1.14: pega img (RGBA) ENCIMA de dst (RGBA) con composición "over" de verdad (Image.alpha_composite).
    Image.paste(img, pos, img) mezcla también el canal alfa (alfa = a*a + fondo*(1-a)): en los bordes con feather / blur
    el lienzo se quedaba semitransparente (0.75 en a = 0.5) y, al mostrarlo sobre el fondo oscuro de la ventana,
    salían franjas oscuras en cada borde con alfa de los ELEMENTS."""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    x, y = int(pos[0]), int(pos[1])
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(dst.width, x + img.width), min(dst.height, y + img.height)
    if x1 <= x0 or y1 <= y0:
        return
    dst.alpha_composite(img, (x0, y0), (x0 - x, y0 - y, x1 - x, y1 - y))


@atexit.register
def _stop_all_readers():
    for r in list(_READERS):
        r.stop()


class ProxyReader:
    """Decodifica un vídeo entero, una vez, a PLAYER_FPS y altura 'height', guardando los frames en RAM."""

    def __init__(self, path, info, height, fps=PLAYER_FPS):
        self.path = path
        self.fps = fps
        src_w, src_h = info["size"]
        self.height = int(height)
        self.width = max(1, int(round(src_w * self.height / float(max(1, src_h)))))
        self.duration = max(1.0 / fps, float(info["duration"] or 0.0))
        self.total = max(1, int(math.ceil(self.duration * fps)))
        self.frames = []        # bytes RGBA (los bytes no los rastrea el GC: nada de objetos Tk/PIL en este hilo)
        self.done = False
        self.error = None
        self._proc = None
        self._stopped = False
        _READERS.add(self)
        threading.Thread(target=self._run, daemon=True, name=f"proxy:{os.path.basename(path)}").start()

    @property
    def nbytes(self):
        return self.width * self.height * 4 * self.total

    def _run(self):
        cmd = [
            FFMPEG_BINARY, "-v", "error", "-nostdin", "-threads", "2",
            "-i", self.path, "-an",
            "-vf", f"fps={self.fps},scale={self.width}:{self.height}:flags=area",
            "-pix_fmt", "rgba", "-f", "rawvideo", "-",
        ]
        frame_size = self.width * self.height * 4
        try:
            # v1.14: alfa premultiplicado (ProRes 4444 de AE) -> recto, como FRAME_CACHE y el render. Sin esto, al
            # reproducir, los bordes con feather / blur de los ELEMENTS salían como franjas oscuras (en pausa no).
            from alpha_utils import es_premultiplicado, despremultiplicar
            premult = es_premultiplicado(self.path)
        except Exception as e:
            debug(f"Reproductor: no se pudo comprobar el alfa de '{os.path.basename(self.path)}': {e}")
            premult, despremultiplicar = False, None
        try:
            params = cross_platform_popen_params({"stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL})
            self._proc = subprocess.Popen(cmd, bufsize=frame_size * 4, **params)
            read = self._proc.stdout.read
            while not self._stopped:
                data = read(frame_size)
                if len(data) < frame_size:
                    break
                if premult:
                    data = bytes(despremultiplicar(data, self.width, self.height))
                self.frames.append(data)
            if not self.frames and not self._stopped:
                raise RuntimeError("ffmpeg no devolvió frames")
            self.total = max(1, len(self.frames)) if not self._stopped else self.total
        except Exception as e:
            self.error = e
            log_error(f"Reproductor: no se pudo decodificar '{self.path}': {e}")
        finally:
            self.done = True
            self._kill()
            debug(f"Reproductor: proxy {os.path.basename(self.path)} {self.width}x{self.height} -> {len(self.frames)} frames"
                  f" (alfa {'premultiplicado -> recto' if premult else 'recto'})")

    def _kill(self):
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        if proc:
            try:
                proc.stdout.close()
            except Exception:
                pass

    def stop(self):
        self._stopped = True
        self._kill()

    def index(self, t):
        return min(self.total - 1, int((t % self.duration) * self.fps + 1e-6))

    def has(self, t):
        return self.index(t) < len(self.frames) or (self.done and bool(self.frames))

    def image(self, t):
        """Frame en t, o el último decodificado si aún no ha llegado (None si no hay ninguno)."""
        n = len(self.frames)
        if not n:
            return None
        idx = min(self.index(t), n - 1)
        return Image.frombuffer("RGBA", (self.width, self.height), self.frames[idx], "raw", "RGBA", 0, 1)

    def progress(self):
        return 1.0 if self.done else min(1.0, len(self.frames) / float(self.total))


class Escena:
    """Lo que hay que pintar: capa estática + instancias de cada ELEMENT."""

    def __init__(self, static_res, segmentos, h_total, instancias, videos, v_slice=None, velocidad=None, duracion=None):
        self.static_res = static_res            # PIL RGBA con lo que no se mueve
        self.res_size = static_res.size
        self.segmentos = segmentos              # [(x_ini, x_fin, x_res, y_res[, (v0, v1)])] (motor_distribucion)
                                                # v0.98: (v0, v1) opcional = filas del strip que se ven en ese tramo
        self.h_total = h_total
        # franja vertical del strip que se pinta en cada segmento (AMPLIFY: media altura en el System File)
        self.v_slice = v_slice or (0, h_total)
        # instancias en orden de pintado: dict(src=ruta_video | PIL.Image, x=, w=, mask=bool)
        # v0.95: y=, h= opcionales (franja del strip que ocupa; AMPLIFY). Sin ellas, el alto completo.
        self.instancias = instancias
        self.videos = videos                    # {ruta: info} de los vídeos únicos animados
        self.duration = max([v["duration"] for v in videos.values()] + [1.0 / PLAYER_FPS])
        # v1.16: versiones de duración -> cada vídeo a su velocidad y la escena dura lo que pide el estadio / strip
        self.velocidad = {k: float(v) for k, v in (velocidad or {}).items() if v}
        if duracion:
            self.duration = max(1.0 / PLAYER_FPS, float(duracion))

    def t_fuente(self, src, t):
        """Tiempo del vídeo `src` en el instante t de la escena (remap de tiempo)."""
        return t * self.velocidad.get(src, 1.0)


class Vista:
    """Un panel donde pinta el reproductor. view_fn / static_view_fn / show_fn hacen lo mismo que
    app.player_view / app.player_static_view / app.player_show, pero para este panel."""

    def __init__(self, view_fn, static_view_fn, show_fn):
        self.view_fn = view_fn
        self.static_view_fn = static_view_fn
        self.show_fn = show_fn
        self.escena = None
        self.pesada = False   # v1.11: True = no se repinta mientras se arrastra la línea de tiempo (3D PREVIEW)
        self.reset()

    def reset(self):
        self._view_key = None
        self._base_view = None
        self._placements = None
        self._still_memo = {}

    def prepare(self, view):
        """Devuelve True si la vista ha cambiado (zoom, pan, tamaño o escena)."""
        escena = self.escena
        key = (view["cw"], view["ch"], round(view["zoom"], 6), round(view["pan_x"], 2), round(view["pan_y"], 2), id(escena))
        if key == self._view_key:
            return False
        self._view_key = key
        self._still_memo = {}
        self._base_view = self.static_view_fn(escena.static_res).convert("RGBA")

        rw, rh = escena.res_size
        cw, ch, zoom = view["cw"], view["ch"], view["zoom"]
        sw, sh = max(1, int(rw * zoom)), max(1, int(rh * zoom))
        px = int((cw - sw) / 2 + view["pan_x"])
        py = int((ch - sh) / 2 + view["pan_y"])
        kx, ky = sw / float(rw), sh / float(rh)
        h_total = escena.h_total
        sy0, sy1 = escena.v_slice
        hh = sy1 - sy0
        # nada fuera de la imagen (p. ej. filas del System File que caen por debajo del lienzo)
        lim_x0, lim_x1 = max(0, px), min(cw, px + sw)
        lim_y0, lim_y1 = max(0, py), min(ch, py + sh)

        placements = []
        for inst in escena.instancias:
            x, w = inst["x"], inst["w"]
            iy, ih = inst.get("y", 0), inst.get("h", h_total)
            r0, r1 = max(iy, sy0), min(iy + ih, sy1)   # filas del strip que se ven de esta instancia
            subs = []
            if w > 0 and ih > 0 and r1 > r0:
                for seg in escena.segmentos:
                    a, b, rx, ry = seg[:4]
                    lo, hi = max(x, a), min(x + w, b, a + (rw - rx))
                    if hi <= lo: continue
                    q0, q1 = r0, r1
                    if len(seg) > 4 and seg[4]:   # v0.98: Goal Lines de un estadio de 2 rows (solo la 1st row)
                        q0, q1 = max(q0, seg[4][0]), min(q1, seg[4][1])
                        if q1 <= q0: continue
                    vx0, vx1 = px + (rx + lo - a) * kx, px + (rx + hi - a) * kx
                    vy0, vy1 = py + (ry + q0 - sy0) * ky, py + (ry + q1 - sy0) * ky
                    dx0, dx1 = max(lim_x0, int(round(vx0))), min(lim_x1, int(round(vx1)))
                    dy0, dy1 = max(lim_y0, int(round(vy0))), min(lim_y1, int(round(vy1)))
                    if dx1 - dx0 < 1 or dy1 - dy0 < 1: continue
                    # coordenadas fuente normalizadas (0..1 sobre el frame completo de la instancia)
                    u0 = ((dx0 - px) / kx - rx + a - x) / w
                    u1 = ((dx1 - px) / kx - rx + a - x) / w
                    v0 = (sy0 + (dy0 - py) / ky - ry - iy) / ih
                    v1 = (sy0 + (dy1 - py) / ky - ry - iy) / ih
                    subs.append((dx0, dy0, dx1 - dx0, dy1 - dy0,
                                 max(0.0, u0), max(0.0, v0), min(1.0, u1), min(1.0, v1)))
            placements.append(subs)
        self._placements = placements
        return True

    def compose(self, view, t, source):
        self.prepare(view)
        canvas = self._base_view.copy()
        frames = {}
        memo = {}
        for inst, subs in zip(self.escena.instancias, self._placements):
            if not subs: continue
            src = inst["src"]
            key_src = src if isinstance(src, str) else id(src)
            if key_src not in frames:
                frames[key_src] = source(src, t)
            img, persistent = frames[key_src]
            if img is None: continue
            fw, fh = img.size
            store = self._still_memo if (persistent and not isinstance(src, str)) else memo
            for dx, dy, tw, th, u0, v0, u1, v1 in subs:
                box = (u0 * fw, v0 * fh, u1 * fw, v1 * fh)
                k = (key_src, round(box[0], 3), round(box[1], 3), round(box[2], 3), round(box[3], 3), tw, th)
                piece = store.get(k)
                if piece is None:
                    piece = img.resize((tw, th), _BILINEAR, box=box)
                    store[k] = piece
                if inst.get("mask", True):
                    sobre(canvas, piece, (dx, dy))   # v1.14: "over" de verdad (antes paste: alfa del lienzo < 1)
                else:
                    canvas.paste(piece, (dx, dy))
        return canvas


class PreviewPlayer:
    """
    app debe ofrecer:
      app.after / app.after_cancel
      app.player_view()            -> dict(cw, ch, zoom, pan_x, pan_y) o None
      app.player_static_view(img)  -> PIL del tamaño del contenedor (zoom/pan aplicados), para la capa base
      app.player_show(img)         -> pinta el frame en el panel
      app.player_state_changed()   -> refrescar botones / barra / tiempo
    Vistas extra (System File Preview): add_vista(Vista(...)) y set_escena(escena, {vista: escena}).
    """

    def __init__(self, app):
        self.app = app
        self.escena = None
        self.t = 0.0
        self.playing = False
        self.loop = True
        self.engaged = False            # True cuando el panel muestra el reproductor en vez de los 8 keyframes
        self.buffering = False
        self.readers = {}               # (ruta, altura) -> ProxyReader
        self.proxy_h = None
        self._tick_id = None
        self._resume_id = None
        self._hq_id = None
        self._resume_after_interrupt = False
        self._held = False
        self._last_wall = None
        self._hq = None                 # (t, {ruta: PIL}) frames a resolución completa para la pausa
        self.last_render_ms = 0.0
        self.vista = Vista(app.player_view, app.player_static_view, app.player_show)  # Architecture Preview
        self.vistas = [self.vista]

    def add_vista(self, vista):
        self.vistas.append(vista)
        return vista

    def _vistas_activas(self):
        return [v for v in self.vistas if v.escena is not None]

    # ---------- Escena ----------
    def set_escena(self, escena, extras=None):
        """extras: {vista: escena} para las vistas adicionales (mismos vídeos e instancias)."""
        self.escena = escena
        self.vista.escena = escena
        for v in self.vistas[1:]:
            v.escena = (extras or {}).get(v)
        for v in self.vistas:
            v.reset()
        self._hq = None
        if not escena.videos:
            self.pause()
            self.engaged = False
        else:
            self.t = self.t % escena.duration if escena.duration else 0.0
            # liberar proxies de archivos que ya no están en la escena
            for key in list(self.readers):
                if key[0] not in escena.videos:
                    self.readers.pop(key).stop()
            if self.engaged:
                self._ensure_readers()
        self.app.player_state_changed()
        if self.engaged:
            self.render()
            if not self.playing:
                self._schedule_hq()

    def clear(self):
        self.pause()
        self.escena = None
        for v in self.vistas:
            v.escena = None
            v.reset()
        self.engaged = False
        self.app.player_state_changed()

    @property
    def ready(self):
        return self.escena is not None and bool(self.escena.videos)

    @property
    def duration(self):
        return self.escena.duration if self.escena else 0.0

    # ---------- Proxies ----------
    def _altura_proxy(self, views):
        """views: [(vista, view)]. La altura del proxy cubre la vista que más zoom tenga."""
        h = self.escena.h_total
        on_screen = 1
        for vista, view in views:
            rh = vista.escena.res_size[1]
            on_screen = max(on_screen, h * max(1, int(rh * view["zoom"])) / float(rh))
        ladder = sorted({min(h, v) for v in PROXY_LADDER} | {h})
        target = next((v for v in ladder if v >= on_screen), ladder[-1])
        # bajar de escalón si no cabe en el presupuesto de memoria
        while True:
            total = 0
            for info in self.escena.videos.values():
                sw, sh = info["size"]
                total += int(round(sw * target / float(max(1, sh)))) * target * 4 * math.ceil(max(info["duration"], 0.1) * PLAYER_FPS)
            if total <= PROXY_BUDGET or target == ladder[0]:
                return target
            target = ladder[max(0, ladder.index(target) - 1)]

    def _ensure_readers(self):
        if not self.ready: return
        views = [(v, v.view_fn()) for v in self._vistas_activas()]
        views = [(v, view) for v, view in views if view is not None]
        if not views: return
        h = self._altura_proxy(views)
        if self.proxy_h is not None and h <= self.proxy_h and all((p, self.proxy_h) in self.readers for p in self.escena.videos):
            return  # el proxy actual ya tiene resolución de sobra
        self.proxy_h = h
        for path, info in self.escena.videos.items():
            if (path, h) not in self.readers:
                self.readers[(path, h)] = ProxyReader(path, info, h)
        # los proxies de otras alturas se quedan hasta que el nuevo termine (ver _gc_readers)

    def _gc_readers(self):
        for key in list(self.readers):
            path, h = key
            if h != self.proxy_h and (path, self.proxy_h) in self.readers and self.readers[(path, self.proxy_h)].done:
                self.readers.pop(key).stop()

    def _reader(self, path, t):
        """Mejor proxy disponible para path en t: el de la altura actual o, mientras carga, otro que ya tenga el frame."""
        cur = self.readers.get((path, self.proxy_h))
        if cur is not None and cur.has(t):
            return cur
        for (p, h), r in sorted(self.readers.items(), key=lambda kv: -kv[0][1]):
            if p == path and r.has(t):
                return r
        return cur

    def buffer_progress(self):
        if not self.ready or self.proxy_h is None: return 0.0
        rs = [self.readers.get((p, self.proxy_h)) for p in self.escena.videos]
        rs = [r for r in rs if r is not None]
        return min([r.progress() for r in rs] or [0.0])

    # ---------- Transporte ----------
    def play(self):
        if not self.ready: return
        if self.duration and not self.loop and self.t >= self.duration - 1e-3:
            self.t = 0.0
        self.engaged = True
        self.playing = True
        self._hq = None
        self._cancelar_hq()
        self._ensure_readers()
        self._last_wall = time.perf_counter()
        self.app.player_state_changed()
        self._tick()

    @property
    def hq_shown(self):
        return self._hq is not None and abs(self._hq[0] - self.t) < 1e-6

    def pause(self):
        self._resume_after_interrupt = False
        self._cancel(self._resume_id); self._resume_id = None
        was = self.playing
        self.playing = False
        self.buffering = False
        self._cancel(self._tick_id); self._tick_id = None
        if was:
            self.app.player_state_changed()
            self._schedule_hq()

    def toggle(self):
        if self.playing: self.pause()
        else: self.play()

    def seek(self, t, hq=False, rapido=False):
        """rapido (v1.11, arrastrando la línea de tiempo): sin las vistas pesadas (3D) y sin pedir frames a
        resolución completa; al soltar se llama con hq=True y se pinta todo."""
        if not self.ready: return
        self.engaged = True
        self.t = max(0.0, min(self.duration, t))
        self._hq = None
        self._cancelar_hq()
        self._ensure_readers()
        self.render(rapido=rapido)
        self.app.player_state_changed()
        if hq and not self.playing:
            self._schedule_hq()

    def interrupt(self):
        """El usuario está tocando parámetros: pausar y reanudar solo cuando deje de hacerlo."""
        if self._held: return
        if self.playing:
            self.pause()
            self._resume_after_interrupt = True
        if self._resume_after_interrupt:
            self._cancel(self._resume_id)
            self._resume_id = self.app.after(RESUME_DELAY_MS, self._resume)

    def hold(self):
        """Como interrupt(), pero sin temporizador (p. ej. mientras se calcula la arquitectura)."""
        if self.playing:
            self.pause()
            self._resume_after_interrupt = True
        self._cancel(self._resume_id); self._resume_id = None
        self._held = True

    def release(self, immediate=False):
        self._held = False
        if self._resume_after_interrupt:
            self._cancel(self._resume_id)
            self._resume_id = self.app.after(1 if immediate else RESUME_DELAY_MS, self._resume)

    def _resume(self):
        self._resume_id = None
        if self._resume_after_interrupt:
            self._resume_after_interrupt = False
            self.play()

    def _cancel(self, after_id):
        if after_id:
            try: self.app.after_cancel(after_id)
            except Exception: pass

    def _tick(self):
        self._tick_id = None
        if not self.playing or not self.ready: return
        start = time.perf_counter()
        dt = start - (self._last_wall or start)
        self._last_wall = start

        # Buffering: si algún vídeo aún no tiene decodificado el frame de t, el reloj espera
        self.buffering = not all(self._reader(p, self.t) is not None and self._reader(p, self.t).has(self.t) for p in self.escena.videos)
        if not self.buffering:
            self.t += dt
            if self.t >= self.duration:
                if self.loop:
                    self.t %= self.duration
                else:
                    self.t = self.duration
                    self.render()
                    self.pause()
                    return
        self._gc_readers()
        self.render()
        self.app.player_state_changed()
        elapsed = time.perf_counter() - start
        delay = max(5, int((1.0 / PLAYER_FPS - elapsed) * 1000))
        self._tick_id = self.app.after(delay, self._tick)

    # ---------- Calidad completa en pausa ----------
    def _cancelar_hq(self):
        """v1.11: descarta la petición de frames a resolución completa pendiente. Antes, cada clic en la línea de
        tiempo dejaba en cola un ffmpeg por vídeo a resolución completa (ProRes, a veces desde el NAS) que nadie iba
        a mirar ya; con varios clics seguidos la cola crecía y todo iba cada vez más lento."""
        self._cancel(self._hq_id); self._hq_id = None
        futs, self._hq_futures = getattr(self, "_hq_futures", None), None
        if futs:
            try:
                FRAME_CACHE.cancelar([f for k, f in list(futs.items()) if k != "__listo__"])
            except Exception:
                pass

    def _schedule_hq(self, delay=150):
        self._cancel(self._hq_id)
        self._hq_id = self.app.after(delay, self._start_hq)

    def _start_hq(self):
        self._hq_id = None
        self._cancelar_hq()
        if self.playing or not self.ready or not self.engaged: return
        if self.proxy_h is not None and self.proxy_h >= self.escena.h_total: return
        t = self.t
        h = self.escena.h_total
        paths = list(self.escena.videos)
        escena = self.escena
        futures = {}
        self._hq_futures = futures

        # v1.11: las peticiones se hacen en un hilo. FRAME_CACHE.request consulta el fichero (firma, duración) y,
        # con los ELEMENTS en el NAS ocupado, eso podía tener la ventana 3-4 s sin responder.
        def pedir():
            try:
                for path in paths:
                    if self._hq_futures is not futures: return   # ya se ha pedido otro punto
                    futures[path] = FRAME_CACHE.request(path, escena.t_fuente(path, t), h)   # v1.16
            except Exception as e:
                debug(f"Reproductor: HQ no disponible ({e})")
                futures.clear()
            finally:
                futures["__listo__"] = True
        threading.Thread(target=pedir, daemon=True, name="hq").start()
        self._hq_id = self.app.after(40, self._poll_hq, t, futures)

    def _poll_hq(self, t, futures):
        if self.playing or abs(t - self.t) > 1e-6 or not self.ready: return
        if self._hq_futures is not futures: return
        pendientes = [f for k, f in list(futures.items()) if k != "__listo__"]
        if not futures.get("__listo__") or not all(f.done() for f in pendientes):
            self._hq_id = self.app.after(40, self._poll_hq, t, futures)
            return
        self._hq_id = None
        self._hq_futures = None
        if not pendientes: return
        frames = {}
        for path, f in list(futures.items()):
            if path == "__listo__": continue
            try: frames[path] = f.result()
            except BaseException: pass   # v1.11: también CancelledError
        self._hq = (t, frames)
        self.render()
        self.app.player_state_changed()

    # ---------- Pintado ----------
    def _source(self, src, t):
        if not isinstance(src, str):
            return src, True                                  # imagen estática
        if self._hq is not None and abs(self._hq[0] - t) < 1e-6 and src in self._hq[1]:
            return self._hq[1][src], True
        ts = self.escena.t_fuente(src, t) if self.escena is not None else t   # v1.16: remap de tiempo
        r = self._reader(src, ts)
        if r is not None:
            img = r.image(ts)
            if img is not None:
                return img, False
        return None, False

    def compose(self, view, t, vista=None):
        vista = vista or self.vista
        if vista.prepare(view) and self.engaged and self.ready:
            self._ensure_readers()
            self._gc_readers()
        return vista.compose(view, t, self._source)

    def render(self, rapido=False):
        if not self.ready or not self.engaged: return
        t0 = time.perf_counter()
        for vista in self._vistas_activas():
            if rapido and vista.pesada: continue
            view = vista.view_fn()
            if view is None: continue
            vista.show_fn(self.compose(view, self.t, vista))
        self.last_render_ms = (time.perf_counter() - t0) * 1000.0


class PhotoTarget:
    """PhotoImage persistente: cada frame se copia encima (photo.paste) sin crear objetos Tk nuevos."""

    def __init__(self):
        self.photo = None
        self.size = None

    def show(self, tk_label, img):
        if self.photo is None or self.size != img.size:
            self.photo = ImageTk.PhotoImage(img)
            self.size = img.size
            tk_label.configure(image=self.photo)
        else:
            self.photo.paste(img)
            if str(tk_label.cget("image")) != str(self.photo):
                tk_label.configure(image=self.photo)
