"""
Motor de render rápido de ARCHIE para el System File.

Sustituye la composición de MoviePy por ffmpeg directo, con la misma idea que el reproductor de la preview:
- Cada vídeo único se decodifica UNA sola vez con un proceso ffmpeg propio, ya escalado en C a todos los anchos
  en los que aparece (split + scale + hstack). MoviePy redimensionaba con LANCZOS en Python cada hueco en cada frame.
- Lo estático (fondo imagen, center boards, logos congelados) se prepara una vez; lo que queda por debajo de todo
  lo animado se funde en una capa base.
- Cada frame se compone con PIL (paste con alfa, en C) y se envía en crudo a un ffmpeg codificador.
- Decodificadores, composición y codificador trabajan en paralelo (procesos ffmpeg + hilos con colas).
- Codificador: GPU si el equipo la tiene (NVIDIA / Intel Quick Sync / AMD) y si no libx264 'veryfast'.

Ajustes: RENDER_FPS, ENCODER, X264_PRESET.
"""
import itertools
import json
import math
import os
import queue
import re
import subprocess
import tempfile
import threading

import numpy as np
from PIL import Image

import compat_ffmpeg  # noqa: F401  v0.78: MoviePy con ffmpeg 8 ('Stream group')
from moviepy.config import FFMPEG_BINARY
from moviepy.tools import cross_platform_popen_params
from moviepy.video.io.ffmpeg_reader import ffmpeg_parse_infos

from log_utils import debug, log_error
from edge_cases import edge_de, filas_system, logos_bajo_anims
from amplify import caja, rects_sin_led, filas_sistema, bandas_fondo, mosaico  # v0.95: AMPLIFY / v0.96: fondo por fila
from alpha_utils import es_premultiplicado, despremultiplicar  # v0.87: rebaba negra en alfas premultiplicados

RENDER_FPS = 25        # v0.57: solo para JSON antiguos sin "fps"; el fps sale del perfil del estadio (columna FPS de la hoja)
ENCODER = "auto"        # "auto": GPU si hay y funciona, si no CPU · "cpu": siempre libx264 · o un codec concreto ("h264_nvenc"...)
X264_PRESET = "veryfast"

SYSTEM_BITRATE = "15000k"
SYSTEM_BUFSIZE = "30000k"

# v0.55: color Rec.709 explícito (SDR, rango limitado 16-235).
# Sin esto ffmpeg convierte RGB->YUV con la matriz BT.601 por defecto y no etiqueta el archivo: los players
# "adivinan" la matriz por resolución y en lienzos raros (ultra-wide) el color se desplaza.
VF_REC709 = "scale=out_color_matrix=bt709:out_range=tv:flags=accurate_rnd+full_chroma_int"
# v0.56: con ffmpeg 7.1 (el de Archie) las opciones -color_primaries/-color_trc se pierden: el encoder toma esos
# valores de los frames filtrados (que llegan "unspecified") y el átomo colr del MP4 salía 2/2/1. setparams los
# fija en los frames, así coinciden SPS (VUI), codecpar y colr.
SETPARAMS_REC709 = "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
TAGS_REC709 = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv"]
# Reescribe el VUI del SPS H.264 (por si un encoder por GPU no lo hace) y fuerza el átomo 'colr' del MP4
BSF_REC709 = ["-bsf:v", "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0",
              "-movflags", "+write_colr"]


def args_rec709(pix_fmt="yuv420p"):
    """Argumentos de salida de ffmpeg para un H.264 Rec.709 limpio (entrada rgb24)."""
    return ["-vf", f"{VF_REC709},format={pix_fmt},{SETPARAMS_REC709}", *TAGS_REC709, *BSF_REC709]


VIDEO_EXTS = (".mov", ".mp4", ".m4v", ".avi")
_ALPHA_PIX = re.compile(r"Video:.*?\b(yuva\w*|rgba\w*|argb\w*|bgra\w*|abgr\w*|gbrap\w*|ya8|ya16\w*|pal8)\b")
_VIDEO_LINE = re.compile(r"Stream #\S+.*?Video:\s*(.*)")
_MATRICES = ("bt709", "bt470bg", "smpte170m", "bt2020nc", "bt2020c", "smpte240m", "fcc")


class RenderCancelled(Exception):
    def __init__(self):
        super().__init__("RENDER_CANCELLED")


def es_video(path):
    return bool(path) and os.path.splitext(path)[1].lower() in VIDEO_EXTS


def _popen(cmd, **kw):
    params = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "stdin": subprocess.DEVNULL}
    params.update(kw)
    return subprocess.Popen(cmd, **cross_platform_popen_params(params))


# ---------------------------------------------------------------- Metadatos
_info_cache = {}
_yuv_cache = {}


def _scale_in(path):
    """Sufijo para scale=...: matriz y rango del fuente (solo afecta a fuentes YUV; RGB/PNG lo ignoran)."""
    if os.path.abspath(path) not in _yuv_cache:
        try:
            _info(path)
        except Exception:
            return ":in_color_matrix=bt709:in_range=tv"
    return _yuv_cache.get(os.path.abspath(path), ":in_color_matrix=bt709:in_range=tv")

def _yuv_in(err):
    """Opciones de entrada para el scale (YUV->RGB) según las etiquetas del vídeo fuente.
    Si el fuente no trae matriz/rango se asume Rec.709 limitado (ffmpeg asumiría BT.601)."""
    m = _VIDEO_LINE.search(err)
    line = m.group(1) if m else ""
    paren = re.search(r",\s*\w+\(([^)]*)\)", line)  # el paréntesis del pix_fmt: "yuv420p(tv, bt709, progressive)"
    tags = [t.strip() for t in paren.group(1).split(",")] if paren else []
    matrix = next((t.split("/")[0] for t in tags if t.split("/")[0] in _MATRICES), "bt709")
    rng = "pc" if "pc" in tags else "tv"
    return f":in_color_matrix={matrix}:in_range={rng}"


def _info(path):
    """(duración, (w, h), tiene_alfa) de un vídeo. Las opciones YUV de entrada quedan en _yuv_cache."""
    st = os.stat(path)
    key = (os.path.abspath(path), st.st_size, int(st.st_mtime))
    if key not in _info_cache:
        raw = ffmpeg_parse_infos(path, decode_file=False)
        dur = float(raw.get("video_duration") or raw.get("duration") or 0.0)
        size = tuple(raw.get("video_size") or (0, 0))
        proc = _popen([FFMPEG_BINARY, "-hide_banner", "-i", path])
        _, err = proc.communicate()
        txt = err.decode("utf8", "ignore")
        alpha = bool(_ALPHA_PIX.search(txt))
        _info_cache[key] = (dur, size, alpha)
        _yuv_cache[os.path.abspath(path)] = _yuv_in(txt)
    return _info_cache[key]


def _frame(path, t, w, h, alpha):
    """Un frame suelto de un vídeo, escalado a (w, h), como PIL RGBA o RGB."""
    pix, mode, bpp = ("rgba", "RGBA", 4) if alpha else ("rgb24", "RGB", 3)
    cmd = [FFMPEG_BINARY, "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", path, "-frames:v", "1",
           "-vf", f"scale={w}:{h}:flags=lanczos{_scale_in(path)},format={pix}", "-f", "rawvideo", "-pix_fmt", pix, "-"]
    out, err = _popen(cmd).communicate()
    if len(out) < w * h * bpp:
        raise RuntimeError(f"ffmpeg no devolvió frame de {os.path.basename(path)} @ {t:.2f}s: {err.decode('utf8', 'ignore')[-200:]}")
    out = out[:w * h * bpp]
    if alpha and es_premultiplicado(path):
        out = bytes(despremultiplicar(out, w, h))
    return Image.frombytes(mode, (w, h), out)


# ---------------------------------------------------------------- Decodificador (1 proceso ffmpeg por vídeo)
class _Decoder:
    """Decodifica un vídeo una vez, en bucle hasta n_frames, escalado a cada ancho de `widths` (misma altura)."""

    def __init__(self, path, widths, h, n_frames, alpha, fps, velocidad=1.0):
        self.path, self.widths, self.h, self.n, self.alpha = path, list(widths), h, n_frames, alpha
        self.mode, pix, self.bpp = ("RGBA", "rgba", 4) if alpha else ("RGB", "rgb24", 3)
        self.total_w = sum(self.widths)
        self.frame_size = self.total_w * h * self.bpp
        self.offsets = np.cumsum([0] + self.widths[:-1]).tolist()
        self.premult = bool(alpha) and es_premultiplicado(path)  # v0.87

        dur = _info(path)[0]
        # v1.16: remap de tiempo (versión de 10 s en un strip de 8 s -> x1.25). setpts escala el tiempo y el filtro
        # fps quita / repite frames a la cadencia de salida (sin mezclar frames).
        vel = float(velocidad or 1.0)
        remap = f"setpts=PTS/{vel:.6f}," if abs(vel - 1.0) > 1e-6 else ""
        loop = ["-stream_loop", "-1"] if dur and dur / vel < n_frames / fps else []
        k = len(self.widths)
        cin = _scale_in(path)  # v0.55: YUV->RGB con la matriz real del fuente (Rec.709 si no viene etiquetado)
        if k == 1:
            graph = f"[0:v]{remap}fps={fps},scale={self.widths[0]}:{h}:flags=lanczos{cin},format={pix}[out]"
        else:
            parts = [f"[0:v]{remap}fps={fps},split={k}" + "".join(f"[s{i}]" for i in range(k))]
            parts += [f"[s{i}]scale={w}:{h}:flags=lanczos{cin},format={pix}[r{i}]" for i, w in enumerate(self.widths)]
            parts.append("".join(f"[r{i}]" for i in range(k)) + f"hstack=inputs={k},format={pix}[out]")
            graph = ";".join(parts)
        cmd = [FFMPEG_BINARY, "-v", "error", *loop, "-i", path, "-an", "-sn", "-filter_complex", graph,
               "-map", "[out]", "-frames:v", str(n_frames), "-f", "rawvideo", "-pix_fmt", pix, "-"]
        self.proc = _popen(cmd, stderr=subprocess.DEVNULL, bufsize=self.frame_size * 2)
        self.q = queue.Queue(maxsize=6)
        self.last = None
        self.failed = None
        threading.Thread(target=self._run, daemon=True, name=f"dec:{os.path.basename(path)}").start()

    def _run(self):
        got = 0
        try:
            while got < self.n:
                buf = self.proc.stdout.read(self.frame_size)
                if not buf or len(buf) < self.frame_size:
                    break
                if self.premult:  # v0.87: en el hilo del decodificador, en paralelo a la composición
                    buf = despremultiplicar(buf, self.total_w, self.h)
                self.q.put(buf)
                got += 1
        except Exception as e:
            self.failed = e
        finally:
            self.q.put(None)

    def next_frame(self):
        """Lista de PIL.Image, una por ancho. Si el vídeo se queda corto repite el último frame."""
        if self.last is not None and self.last[0] is None:
            return self.last[1]
        buf = self.q.get()
        if buf is None:
            if self.last is None:
                raise RuntimeError(f"ffmpeg no pudo decodificar {os.path.basename(self.path)}")
            self.last = (None, self.last[1])
            return self.last[1]
        img = Image.frombuffer(self.mode, (self.total_w, self.h), buf, "raw", self.mode, 0, 1)
        if len(self.widths) == 1:
            imgs = [img]
        else:
            imgs = [img.crop((x, 0, x + w, self.h)) for x, w in zip(self.offsets, self.widths)]
        self.last = (buf, imgs)
        return imgs

    def close(self):
        try:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait(timeout=5)
        except Exception:
            pass
        while True:  # libera el hilo lector si estaba esperando hueco en la cola
            try:
                self.q.get_nowait()
            except queue.Empty:
                break


# ---------------------------------------------------------------- Escena
class _Escena:
    """Capas en el mismo orden que construir_mega_strip (fondo, center boards + anims, logos)."""

    def __init__(self, datos, fps):
        from renderizador import aplicar_letterbox_pil  # import tardío, evita el ciclo con renderizador.py
        self.datos = datos
        self.fps = fps
        self.w = datos["dimensiones_globales"]["width"]
        self.h = datos["dimensiones_globales"]["height"]
        # v0.52: zonas negras del edge case (brands reservados), se pintan encima de todo en cada frame
        self.negras = [(max(0, a), min(self.w, b)) for a, b in (edge_de(datos).get("zonas_negras") or []) if b > a]
        self.sin_led = rects_sin_led(datos)   # v0.95: AMPLIFY, sin pantalla encima de las Goal Lines
        archivos = datos["archivos_fuente"]
        h = self.h
        self.velocidad = datos.get("velocidad") or {}   # v1.16: {ruta: factor} (versiones de duración)

        anims = [f for f in archivos.get("anim_zones", []) if f is not None]
        if not anims and archivos.get("anim_zone"):
            anims = [archivos["anim_zone"]]
        dur = 1.0
        for p in anims:
            if es_video(p):
                try:
                    dur = max(dur, _info(p)[0])
                except Exception as e:
                    log_error(f"Error obteniendo duración de {p}: {e}")
        self.duracion = dur
        self.n_frames = int(dur * fps)
        if datos.get("duracion_forzada"):   # v1.12 STRIPS: dura lo que manda el sheet (las ANIMs hacen loop)
            self.duracion = float(datos["duracion_forzada"])
            self.n_frames = max(1, int(round(self.duracion * fps)))

        self.layers = []          # (tipo, payload, (x, y)) ; tipo 'static' -> (img, mask) ; 'video' -> (key, slot)
        self._uses = {}           # key -> {"path", "alpha", "widths": [..]}

        self._fondo(archivos.get("background"))

        # v0.61: en Logo Under los logos van debajo de las ANIM ZONES (se añaden antes)
        logos_debajo = logos_bajo_anims(datos)

        def capas_anims():
            for zona in datos["zonas"].values():
                for e in zona["elementos"]:
                    if e["tipo"] == "anim_zone" and anims:
                        self._fuente(anims[e.get("anim_idx", 0) % len(anims)], e["x_absoluta"], max(1, e["width"]),
                                     frozen=bool(e.get("frozen")), caja=caja(e, h))   # v1.12: FREEZE FRAME 0

        for zona in datos["zonas"].values():
            for e in zona["elementos"]:
                x, w = e["x_absoluta"], max(1, e["width"])
                if e["tipo"] == "center_board":
                    self._center_board(archivos.get("center_board"), datos.get("config", {}).get("show_cb", True), x, w,
                                       aplicar_letterbox_pil, caja=caja(e, h))
        if not logos_debajo:
            capas_anims()
        logo = archivos.get("static_logo")
        if logo:
            for zona in datos["zonas"].values():
                for e in zona["elementos"]:
                    if e["tipo"] == "static_logo":
                        self._fuente(logo, e["x_absoluta"], max(1, e["width"]),
                                     frozen=e.get("logo_under_type") == "frozen" or bool(e.get("frozen")),
                                     caja=caja(e, h))
        if logos_debajo:
            capas_anims()

        # Capa base: todo lo estático que queda por debajo de la primera capa animada
        self.base = Image.new("RGB", (self.w, h), (0, 0, 0))
        i = 0
        while i < len(self.layers) and self.layers[i][0] == "static":
            self._paste(self.base, self.layers[i])
            i += 1
        self.layers = self.layers[i:]

        self.decoders = {}
        for key, u in self._uses.items():
            self.decoders[key] = _Decoder(u["path"], u["widths"], u.get("h") or h, self.n_frames, u["alpha"], fps,
                                          u.get("vel", 1.0))
        n_vid = sum(1 for l in self.layers if l[0] == "video")
        debug(f"[Render rápido] {self.w}x{h}, {self.n_frames} frames, {len(self.decoders)} decodificadores, "
              f"{n_vid} instancias de vídeo, {len(self.layers) - n_vid} capas estáticas por frame")

    # ----- construcción
    def _video_slot(self, key, path, alpha, w, h=None):
        u = self._uses.setdefault(key, {"path": path, "alpha": alpha, "widths": [], "h": h,
                                        "vel": float(self.velocidad.get(path, 1.0) or 1.0)})
        if w not in u["widths"]:
            u["widths"].append(w)
        return u["widths"].index(w)

    def _fondo(self, bg):
        if not bg:
            return
        # v0.96: 2 rows -> cada tramo del fondo al alto de su fila (AMPLIFY: a 1st + 2nd solo en la zona amplificada)
        bandas = bandas_fondo(self.datos, self.w, self.h)
        canvas = None
        for x0, x1, y, h in bandas:
            canvas = self._fondo_banda(bg, x0, x1, y, h, len(bandas) > 1, canvas)
        if canvas is not None:
            self.layers.append(("static", (canvas, None), (0, 0)))

    def _fondo_banda(self, bg, x0, x1, y, h, por_alto, canvas):
        try:
            if es_video(bg):
                dur, (sw, sh), _ = _info(bg)
                bw = max(1, int(h * (sw / max(1, sh))))
                if self.datos.get("bg_fit") == "comp":   # v1.19 STRIPS · BG SMALL: FIT TO COMP (squeeze en X)
                    bw = max(1, int(x1 - x0))
                f0 = _frame(bg, 0, bw, h, False)
                moving = False
                if dur > 0.1:
                    fm = _frame(bg, dur / 2.0, bw, h, False)
                    fe = _frame(bg, max(0.0, dur - 0.1), bw, h, False)
                    a0 = np.asarray(f0, dtype=np.float32)
                    moving = (np.mean(np.abs(a0 - np.asarray(fm, dtype=np.float32))) > 1.0 or
                              np.mean(np.abs(a0 - np.asarray(fe, dtype=np.float32))) > 1.0)
                if moving and self.datos.get("bg_frozen"):   # v1.12 STRIPS: FREEZE FRAME 0 del BG
                    moving = False
                if moving:
                    debug(f"[Render rápido] Fondo animado ({os.path.basename(bg)}), tile {bw}px")
                    key = ("bg", bg, h) if por_alto else ("bg", bg)
                    slot = self._video_slot(key, bg, False, bw, h if por_alto else None)
                    self.layers.append(("bg", (key, slot, bw, x0, x1), (0, y)))
                    return canvas
                debug(f"[Render rápido] Fondo sin movimiento ({os.path.basename(bg)}), congelado")
                pil_bg = f0
            else:
                pil_bg = Image.open(bg).convert("RGB")
                bw = max(1, int(h * (pil_bg.width / max(1, pil_bg.height))))
                if self.datos.get("bg_fit") == "comp":   # v1.19: FIT TO COMP
                    bw = max(1, int(x1 - x0))
                pil_bg = pil_bg.resize((bw, h), Image.Resampling.LANCZOS)
            if canvas is None:
                canvas = Image.new("RGB", (self.w, self.h))
            mosaico(canvas, pil_bg, x0, x1, y)
        except Exception as e:
            log_error(f"[Render rápido] Error generando fondo, aplicando negro: {e}")
        return canvas

    def _center_board(self, cb, mostrar, x, w, letterbox, caja=None):
        y, h = caja or (0, self.h)
        img = None
        if cb and mostrar:
            try:
                if es_video(cb):
                    _, (sw, sh), alpha = _info(cb)
                    src = _frame(cb, 0, sw, sh, alpha).convert("RGBA")
                else:
                    src = Image.open(cb).convert("RGBA")
                img = letterbox(src, w, h, Image.Resampling.LANCZOS).convert("RGB")
            except Exception as e:
                log_error(f"[Render rápido] Error en Center Board, aplicando negro: {e}")
        if img is None:
            img = Image.new("RGB", (w, h), (0, 0, 0))
        self.layers.append(("static", (img, None), (x, y)))

    def _fuente(self, path, x, w, frozen, caja=None):
        y, h = caja or (0, self.h)   # v0.95: alto y posición propios (AMPLIFY)
        try:
            if es_video(path):
                _, (sw, sh), alpha = _info(path)
                if frozen:
                    img = _frame(path, 0, w, h, alpha)
                    self.layers.append(("static", (img, img if alpha else None), (x, y)))
                else:
                    key = ("v", path, alpha) if h == self.h else ("v", path, alpha, h)
                    slot = self._video_slot(key, path, alpha, w, h)
                    self.layers.append(("video", (key, slot, alpha), (x, y)))
            else:
                img = Image.open(path)
                img = img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") else "RGB").resize((w, h), Image.Resampling.LANCZOS)
                self.layers.append(("static", (img, img if img.mode == "RGBA" else None), (x, y)))
        except Exception as e:
            log_error(f"[Render rápido] Error cargando {path}: {e}")

    # ----- composición
    @staticmethod
    def _paste(dst, layer):
        _, (img, mask), pos = layer
        dst.paste(img, pos, mask)

    def frames(self):
        """Generador de frames del Mega Strip como PIL RGB (se reutiliza el mismo objeto)."""
        strip = self.base.copy()
        for _ in range(self.n_frames):
            imgs = {k: d.next_frame() for k, d in self.decoders.items()}
            strip.paste(self.base)
            for tipo, payload, pos in self.layers:
                if tipo == "static":
                    strip.paste(payload[0], pos, payload[1])
                elif tipo == "video":
                    key, slot, alpha = payload
                    im = imgs[key][slot]
                    strip.paste(im, pos, im if alpha else None)
                else:  # fondo animado en mosaico
                    key, slot, bw, x0, x1 = payload
                    im = imgs[key][slot]
                    for bx in range(x0, x1, bw):
                        strip.paste(im, (bx, pos[1]))
            for a, b in self.negras:
                strip.paste((0, 0, 0), (a, 0, b, self.h))
            for x0, y0, x1, y1 in self.sin_led:
                strip.paste((0, 0, 0), (x0, y0, x1, y1))
            yield strip

    def close(self):
        for d in self.decoders.values():
            d.close()


# ---------------------------------------------------------------- Codificador
_hw_cache = {}

def _probar_encoder(codec, args):
    # Se prueba con la misma cadena de color que el render real (incluido el bsf h264_metadata)
    # (a un .mp4 temporal: el muxer mp4 necesita poder hacer seek, con NUL fallaría siempre)
    tmp = os.path.join(tempfile.gettempdir(), f"archie_probe_{codec}_{os.getpid()}.mp4")
    cmd = [FFMPEG_BINARY, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=3840x2160:r=25:d=0.2,format=rgb24",
           "-c:v", codec, *args, tmp]
    try:
        proc = _popen(cmd)
        proc.communicate(timeout=20)
        return proc.returncode == 0
    except Exception:
        return False
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _hw_args(codec, bitrate=SYSTEM_BITRATE, bufsize=SYSTEM_BUFSIZE):
    rate = ["-b:v", bitrate, "-minrate", bitrate, "-maxrate", bitrate, "-bufsize", bufsize]
    if codec == "h264_nvenc":
        return ["-preset", "p4", "-rc", "cbr", *rate, "-pix_fmt", "yuv420p", *args_rec709("yuv420p")]
    if codec == "h264_qsv":
        return ["-preset", "veryfast", *rate, "-pix_fmt", "nv12", *args_rec709("nv12")]
    if codec == "h264_amf":
        return ["-quality", "speed", "-rc", "cbr", *rate, "-pix_fmt", "yuv420p", *args_rec709("yuv420p")]
    return [*rate, "-pix_fmt", "yuv420p", *args_rec709("yuv420p")]


def elegir_encoder():
    """Devuelve el codec H.264 a usar ('libx264' o uno por GPU). Se prueba una vez por sesión."""
    if ENCODER == "cpu":
        return "libx264"
    if ENCODER != "auto":
        return ENCODER
    if "auto" not in _hw_cache:
        elegido = "libx264"
        for codec in ("h264_nvenc", "h264_qsv", "h264_amf"):
            if _probar_encoder(codec, _hw_args(codec)):
                elegido = codec
                break
        _hw_cache["auto"] = elegido
        debug(f"[Render rápido] Codificador elegido: {elegido}")
    return _hw_cache["auto"]


# v1.15: límites de tamaño de los encoders. libx264 no admite más de 16384 px por lado ("invalid width x height");
# los H.264 por GPU (NVENC / QSV / AMF) no pasan de 4096. Un MEGA STRIP (p. ej. 24960x90) va en H.265 con libx265.
H264_MAX_LADO = 16384
H264_GPU_MAX_LADO = 4096
HEVC_BSF_MAX_LADO = 16888
BSF_HEVC_REC709 = ["-bsf:v", "hevc_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:"
                             "video_full_range_flag=0"]


def codecs_para(w, h):
    """Encoders a probar por orden para un lienzo w x h. Con lienzos estándar (<= 4096) es lo de siempre:
    GPU si la hay y libx264 de respaldo."""
    lado = max(int(w), int(h))
    if lado > H264_MAX_LADO:
        return ["libx265"]
    if lado > H264_GPU_MAX_LADO:
        return ["libx264"]
    codecs = [elegir_encoder()]
    if codecs[0] != "libx264":
        codecs.append("libx264")
    return codecs


# v1.18: un MEGA STRIP mide solo ~112 px de alto: con el CTU de 64 de veryfast libx265 tiene 2 filas de CTU y no pasa
# de ~2,5 hilos (63 s para 1200 frames de 30880x112). Con superfast (CTU 32 -> el doble de filas en paralelo) y 16
# frame-threads tarda ~33 s con el mismo códec / perfil / bitrate CBR y SSIM 0.9997 contra el render anterior.
# Para volver a lo de antes: X265_PRESET = "veryfast" y X265_PARAMS_EXTRA = "".
X265_PRESET = "superfast"
X265_PARAMS_EXTRA = "ctu=32:frame-threads=16"


def _args_x265(w, h, bitrate=SYSTEM_BITRATE, bufsize=SYSTEM_BUFSIZE):
    """v1.15: H.265 CBR (mismos ajustes que strips_render: strict-cbr, VUI Rec.709 y tag hvc1)."""
    pix_fmt = "yuv444p" if (w % 2 or h % 2) else "yuv420p"   # 4:2:0 necesita medidas pares
    rate = ["-b:v", bitrate, "-minrate", bitrate, "-maxrate", bitrate, "-bufsize", bufsize]
    # El bsf hevc_metadata no acepta más de 16888 px de ancho ("pic_width_in_luma_samples out of range"): ahí el
    # VUI Rec.709 lo escribe libx265 con las -color_* (comprobado: hevc Main, yuv420p(tv, bt709)).
    bsf = BSF_HEVC_REC709 if max(w, h) <= HEVC_BSF_MAX_LADO else []
    extra = f"{X265_PARAMS_EXTRA}:" if X265_PARAMS_EXTRA else ""
    return ["-c:v", "libx265", "-preset", X265_PRESET, *rate,
            "-x265-params", f"{extra}strict-cbr=1:vbv-maxrate={bitrate[:-1]}:vbv-bufsize={bufsize[:-1]}:log-level=error",
            "-vf", f"{VF_REC709},format={pix_fmt},{SETPARAMS_REC709}", *TAGS_REC709,
            *bsf, "-tag:v", "hvc1", "-movflags", "+write_colr"]


def _cmd_encoder(codec, w, h, fps, out, bitrate=SYSTEM_BITRATE, bufsize=SYSTEM_BUFSIZE, x264_preset=X264_PRESET):
    head = [FFMPEG_BINARY, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps),
            "-i", "-", "-an"]
    if codec == "libx265":
        return head + _args_x265(w, h, bitrate, bufsize) + [out]
    if codec == "libx264":
        enc = ["-c:v", "libx264", "-preset", x264_preset, "-b:v", bitrate, "-minrate", bitrate,
               "-maxrate", bitrate, "-bufsize", bufsize, "-pix_fmt", "yuv420p", *args_rec709("yuv420p")]
    else:
        enc = ["-c:v", codec, *_hw_args(codec, bitrate, bufsize)]
    return head + enc + [out]


_CLAVES_ERROR = ("invalid", "out of range", "error", "not supported", "unsupported", "failed", "cannot", "unable")


def primera_linea_error(texto, maximo=160):
    """Primera línea con un error real de ffmpeg (sin las genéricas 'Error while opening encoder…'), recortada."""
    lineas = [l.strip() for l in (texto or "").splitlines() if l.strip()]
    if not lineas:
        return "(ffmpeg no dio detalles)"
    genericas = ("error while opening encoder", "error sending frames", "conversion failed", "nothing was written")
    elegida = next((l for l in lineas if any(k in l.lower() for k in _CLAVES_ERROR)
                    and not any(g in l.lower() for g in genericas)), None)
    elegida = elegida or next((l for l in lineas if any(k in l.lower() for k in _CLAVES_ERROR)), lineas[-1])
    return elegida if len(elegida) <= maximo else elegida[:maximo - 1] + "…"


class _Encoder:
    def __init__(self, cmd):
        debug(f"[Render rápido] Encoder: {' '.join(cmd[cmd.index('-c:v'):-1])}")
        self.proc = _popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        self.q = queue.Queue(maxsize=4)
        self.error = None
        self._err = []
        self._t_err = threading.Thread(target=lambda: self._err.append(self.proc.stderr.read()), daemon=True)
        self._t_err.start()
        self.t = threading.Thread(target=self._run, daemon=True, name="encoder")
        self.t.start()

    def _run(self):
        while True:
            buf = self.q.get()
            if buf is None:
                break
            if self.error:
                continue  # ffmpeg ya cayó: se vacía la cola para que write() no se quede bloqueado
            try:
                self.proc.stdin.write(buf)
            except Exception as e:
                self.error = e

    def write(self, buf):
        if self.error:
            raise RuntimeError(f"ffmpeg (encoder) se cerró: {self.stderr()}")
        self.q.put(buf)

    def stderr(self):
        """v1.15: la PRIMERA línea útil del error de ffmpeg (p. ej. "[libx264 @ …] invalid width x height
        (17856x144)"), no la cola cortada del stderr. El stderr completo va al log."""
        try:
            self.proc.wait(timeout=3)           # ffmpeg está saliendo: que termine de escribir el stderr
            self._t_err.join(timeout=2)
        except Exception:
            pass
        texto = (self._err[0] if self._err else b"").decode("utf8", "ignore").strip()
        if texto:
            log_error(f"[Render rápido] stderr de ffmpeg: {texto[-4000:]}")
        return primera_linea_error(texto)

    def finish(self):
        self.q.put(None)
        self.t.join()
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        self.proc.wait()
        if self.error or self.proc.returncode != 0:
            raise RuntimeError(f"ffmpeg (encoder) falló: {self.stderr()}")

    def kill(self):
        try:
            self.proc.kill()
        except Exception:
            pass


# ---------------------------------------------------------------- Render
def _render(escena, out, w, h, make_frame, progress_callback, cancel_check, **enc_kw):
    codecs = codecs_para(w, h)   # v1.15: lienzos > 4096 sin GPU H.264; > 16384 (MEGA STRIP) en H.265 libx265
    n = escena.n_frames
    frames = escena.frames()
    for intento, codec in enumerate(codecs):
        enc = _Encoder(_cmd_encoder(codec, w, h, escena.fps, out, **enc_kw))
        last_pct = -1.0
        try:
            for i in range(n):
                if cancel_check and cancel_check():
                    raise RenderCancelled()
                enc.write(make_frame(next(frames)))
                pct = (i + 1) / n
                if progress_callback and (pct - last_pct >= 0.01 or i + 1 == n):
                    last_pct = pct
                    progress_callback(pct)
            enc.finish()
            return codec
        except RenderCancelled:
            enc.kill()
            raise
        except Exception as e:
            enc.kill()
            # Si la GPU falla se repite el render entero con libx264 (los decodificadores se reinician)
            if intento + 1 < len(codecs):
                log_error(f"[Render rápido] {codec} falló ({e}); repitiendo con libx264")
                _hw_cache["auto"] = "libx264"
                escena.close()
                escena.__init__(escena.datos, escena.fps)
                frames = escena.frames()
                continue
            raise


def fps_de(datos):
    """v0.57: fps del render = columna FPS de la hoja (datos["fps"]). JSON antiguos o valor raro -> RENDER_FPS."""
    try:
        fps = float(datos.get("fps") or 0)
    except (TypeError, ValueError):
        fps = 0
    if not 1 <= fps <= 120:
        return RENDER_FPS
    return int(fps) if fps == int(fps) else fps


def _cargar(json_path):
    with open(json_path, "r", encoding="utf-8") as f:
        datos = json.load(f)
    fps = fps_de(datos)
    debug(f"[Render rápido] {fps} fps")
    return datos, _Escena(datos, fps)


def renderizar_system_file(json_path, output_filename, progress_callback=None, cancel_check=None, row_target=None):
    datos, escena = _cargar(json_path)
    try:
        w_total, h_total = escena.w, escena.h
        sys_data = datos.get("system_setup", {})
        sys_in = {"canvas_width": sys_data.get("canvas_width", 3840), "canvas_height": sys_data.get("canvas_height", 2160),
                  "canvas_mask": sys_data.get("canvas_mask", 96), "offset_x": sys_data.get("offset_x", 0),
                  "offset_y": sys_data.get("offset_y", 0),
                  "mega_strip": bool(sys_data.get("mega_strip"))}   # v1.15
        # v0.95: AMPLIFY -> 1st row (abajo, todo el perímetro) / 2nd row (arriba, solo el TL, canvas de la fila "- 2nd")
        filas, (src_y_start, src_y_end), sys_fila = filas_sistema(datos, row_target, w_total, h_total, sys_in)
        sys_w, sys_h = sys_fila["canvas_width"], sys_fila["canvas_height"]
        h_slice = src_y_end - src_y_start

        # Recortes precalculados (misma geometría que el motor MoviePy)
        # v0.52: filas estándar o tramos explícitos del edge case (edge_cases.filas_system)
        cortes = []
        for crop_x1, crop_x2, x_canvas, y1 in filas:
            crop_x2 = min(crop_x2, crop_x1 + max(0, sys_w - x_canvas))  # nada fuera del lienzo por la derecha
            if crop_x1 >= crop_x2:
                continue
            y2 = y1 + h_slice
            s1, s2 = src_y_start, src_y_end
            if y1 < 0:
                s1, y1 = src_y_start - y1, 0
            if y2 > sys_h:
                s2, y2 = src_y_end - (y2 - sys_h), sys_h
            if y1 >= y2:
                continue
            cortes.append((y1, y2, x_canvas, x_canvas + crop_x2 - crop_x1, s1, s2, crop_x1, crop_x2))

        # Buffers reutilizables: las zonas fuera de los recortes quedan siempre en negro. Hay más buffers que
        # huecos en la cola del encoder (4) + el que se escribe + el que se rellena, así nunca se pisa uno en uso.
        buffers = [np.zeros((sys_h, sys_w, 3), dtype=np.uint8) for _ in range(7)]
        contador = [0]

        def make_frame(strip):
            src = np.frombuffer(strip.tobytes(), dtype=np.uint8).reshape(h_total, w_total, 3)
            sys_frame = buffers[contador[0] % len(buffers)]
            contador[0] += 1
            for y1, y2, cx1, cx2, s1, s2, x1, x2 in cortes:
                sys_frame[y1:y2, cx1:cx2] = src[s1:s2, x1:x2]
            return sys_frame.data

        debug(f"[Render rápido] SYSTEM {sys_w}x{sys_h} ({row_target or 'FULL'}), {len(cortes)} filas")
        codec = _render(escena, output_filename, sys_w, sys_h, make_frame, progress_callback, cancel_check)
        debug(f"[Render rápido] SYSTEM finalizado con {codec}")
    finally:
        escena.close()



# ---------------------------------------------------------------- v0.58: previsualización 3D (campañas)
PREVIEW3D_SIZE = (1920, 1080)
PREVIEW3D_FPS = 25
# v0.77: la preview es solo para validar: algo más de compresión y el preset más rápido de x264
PREVIEW3D_BITRATE = "8000k"
PREVIEW3D_BUFSIZE = "16000k"
PREVIEW3D_X264_PRESET = "superfast"

# v0.78: intro y outro de AIM. Cada archivo lleva el color arriba y el alfa (en grises) abajo, en un H.264 normal
# (1920x2160): se decodifica en cualquier equipo y pesa ~11 MB (los .mov ProRes 4444 originales pesan >100 MB).
PREVIEW_INTRO = "AIM_Intro_Preview.mp4"
PREVIEW_OUTRO = "AIM_Outro_Preview.mp4"
INTRO_FPS_ORIGEN = 30.0       # fps de los .mov originales (los frames de abajo se cuentan a este ritmo)
INTRO_CONTENIDO_DESDE = 50    # la intro es opaca hasta el frame 50 (01:20): ahí empieza el contenido
OUTRO_OPACO_EN = 18           # el outro tapa todo en su frame 18: ahí termina el contenido


def _ruta_asset(nombre):
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for cand in (os.path.join(base, "Assets", nombre),
                 os.path.join(os.path.dirname(os.path.dirname(base)), "Assets", nombre)):
        if os.path.isfile(cand):
            return cand
    return None


_LUT_ALFA = [0 if v <= 8 else 255 if v >= 247 else v for v in range(256)]   # limpia el ruido del H.264


class _Superpuesto:
    """Lee una intro / outro (color arriba + alfa abajo) frame a frame, ya al tamaño y fps de la preview."""

    def __init__(self, path, size, fps):
        self.w, self.h = size
        cmd = [FFMPEG_BINARY, "-v", "error", "-i", path, "-vf", f"fps={fps},scale={self.w}:{self.h * 2}",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        self.proc = _popen(cmd, stderr=subprocess.DEVNULL)
        self.bytes = self.w * self.h * 2 * 3
        self.frames = []          # se lee entero (~60 frames): así se sabe cuánto dura
        while True:
            buf = self.proc.stdout.read(self.bytes)
            if len(buf) < self.bytes:
                break
            img = Image.frombytes("RGB", (self.w, self.h * 2), buf)
            color = img.crop((0, 0, self.w, self.h))
            alfa = img.crop((0, self.h, self.w, self.h * 2)).convert("L").point(_LUT_ALFA)
            self.frames.append((color, alfa))
        self.close()

    def __len__(self):
        return len(self.frames)

    def close(self):
        try:
            self.proc.kill()
        except Exception:
            pass


class _EscenaPreview(_Escena):
    """La escena del strip con intro y outro: frames() da dicts {strip, k, capas} (k = frame del contenido)."""

    def __init__(self, datos, fps):
        super().__init__(datos, fps)
        self.n_contenido = max(1, self.n_frames)
        size = tuple(datos.get("_preview_size") or PREVIEW3D_SIZE)
        self.intro = self.outro = None
        self.n_pre = self.n_ov = 0
        if datos.get("_preview_intro_outro", True):
            for attr, nombre in (("intro", PREVIEW_INTRO), ("outro", PREVIEW_OUTRO)):
                path = _ruta_asset(nombre)
                if not path:
                    debug(f"[Render rápido] PREVIEW: sin {nombre} en Assets, se omite")
                    continue
                try:
                    sup = _Superpuesto(path, size, fps)
                    if len(sup):
                        setattr(self, attr, sup)
                except Exception as e:
                    log_error(f"[Render rápido] PREVIEW: no se pudo leer {nombre}: {e}")
        if self.intro:
            self.n_pre = min(len(self.intro), int(round(INTRO_CONTENIDO_DESDE / INTRO_FPS_ORIGEN * fps)))
        if self.outro:
            self.n_ov = min(len(self.outro), self.n_contenido, int(round(OUTRO_OPACO_EN / INTRO_FPS_ORIGEN * fps)))
        n_post = (len(self.outro) - self.n_ov) if self.outro else 0
        self.n_frames = self.n_pre + self.n_contenido + n_post

    def frames(self):
        intro, outro = (self.intro.frames if self.intro else []), (self.outro.frames if self.outro else [])
        for i in range(self.n_pre):
            yield {"strip": None, "k": -1, "capas": [intro[i]]}
        inicio_outro = self.n_contenido - self.n_ov
        # _Escena.frames() cuenta con self.n_frames (ahora el total): se corta en los frames del contenido
        for k, strip in enumerate(itertools.islice(super().frames(), self.n_contenido)):
            capas = []
            if self.n_pre + k < len(intro):
                capas.append(intro[self.n_pre + k])
            if outro and k >= inicio_outro:
                capas.append(outro[k - inicio_outro])
            yield {"strip": strip, "k": k, "capas": capas}
        for j in range(self.n_ov, len(outro)):
            yield {"strip": None, "k": -1, "capas": [outro[j]]}


def renderizar_preview_3d(json_path, output_filename, progress_callback=None, cancel_check=None,
                          size=PREVIEW3D_SIZE, titulo=None, filas_planas=None, intro_outro=True):
    """Vídeo MP4 de validación de una campaña (v0.77: distribución de la preview de referencia "Single Row"):
    3D PREVIEW con una cámara que panea del centro al lado derecho y vuelve, a su derecha CORNER y GOAL,
    debajo DETAIL (la ANIM ZONE justo a la derecha del CB) y abajo la arquitectura (GOALLINE LEFT, TOUCHLINE,
    GOALLINE RIGHT) con sus rótulos. La composición está en preview_layout.ComposicionPreview.
    v0.78: empieza con la intro de AIM y termina con el outro (Assets/AIM_Intro_Preview.mp4 y AIM_Outro_Preview.mp4).

    Usa la misma escena que el System File (mismos decodificadores y composición) y vista_3d.Escena3D
    (PIL puro, sin ventana) para proyectar cada frame. Se renderiza a 25 fps: es solo para validar.
    `filas_planas` ya no se usa (se mantiene por compatibilidad).
    """
    from preview_layout import ComposicionPreview

    with open(json_path, "r", encoding="utf-8") as f:
        datos = json.load(f)
    W_out, H_out = size
    datos["_preview_size"] = [W_out, H_out]
    datos["_preview_intro_outro"] = bool(intro_outro)
    escena = _EscenaPreview(datos, PREVIEW3D_FPS)
    comp = None
    try:
        comp = ComposicionPreview(datos, escena.w, escena.h, size=(W_out, H_out), titulo=titulo)

        def make_frame(item):
            capas = item["capas"]
            if item["strip"] is None:            # solo intro / outro (opacos)
                return capas[-1][0].tobytes()
            n = escena.n_contenido
            img = comp.frame(item["strip"], (item["k"] % n) / float(n))
            for color, alfa in capas:            # la intro se va y el outro entra por encima del contenido
                img = Image.composite(color, img, alfa)
            return img.tobytes()

        debug(f"[Render rápido] PREVIEW 3D {W_out}x{H_out} @ {PREVIEW3D_FPS} fps, textura {comp.tex_size}, "
              f"{escena.n_contenido} frames de contenido, {escena.n_frames} en total")
        _render(escena, output_filename, W_out, H_out, make_frame, progress_callback, cancel_check,
                bitrate=PREVIEW3D_BITRATE, bufsize=PREVIEW3D_BUFSIZE, x264_preset=PREVIEW3D_X264_PRESET)
    finally:
        if comp is not None:
            comp.close()
        escena.close()
