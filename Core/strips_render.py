"""
strips_render.py (v1.12, modo STRIPS)
Render de un strip con el motor rápido (render_rapido._Escena: mismos decodificadores, fondo en mosaico y
composición que el System File) y el codec que pide el sheet:

  H.265  -> CBR 15 Mbps (GPU si hay: hevc_nvenc / hevc_qsv / hevc_amf; si no libx265)   · por defecto
  H.264  -> CBR 15 Mbps (GPU si hay; si no libx264)
  v1.15: límites por tamaño (como render_rapido.codecs_para): GPU H.264 solo hasta 4096 px, GPU HEVC hasta 8192 px;
  H.264 con un lado > 16384 px es imposible -> H.265 (libx265, MP4); hevc_metadata solo hasta 16888 px (por encima
  el VUI Rec.709 lo escribe libx265 con -color_*).
  ProRes 422 HQ / 422 / 422 LT (prores_ks) · Animation (qtrle)

Duración = la del sheet (las ANIMs hacen loop). FPS = los del sheet.
H.264 / H.265 en 4:2:0 necesitan ancho y alto pares: con medidas impares (p. ej. 3465 px) se codifica en 4:4:4
para respetar la medida exacta del sheet.
"""
import json
import os
import tempfile

from log_utils import debug, log_error
from render_rapido import (_Escena, _Encoder, _popen, RenderCancelled, FFMPEG_BINARY, VF_REC709, SETPARAMS_REC709,
                           TAGS_REC709, X264_PRESET, H264_MAX_LADO, H264_GPU_MAX_LADO, HEVC_BSF_MAX_LADO)

HEVC_GPU_MAX_LADO = 8192   # NVENC / QSV / AMF en HEVC

BITRATE = "15000k"      # CBR, target 15 Mbps
BUFSIZE = "30000k"

_BSF = {
    "H.264": ["-bsf:v", "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:"
                        "video_full_range_flag=0"],
    "H.265": ["-bsf:v", "hevc_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:"
                        "video_full_range_flag=0"],
}
_GPU = {"H.264": ("h264_nvenc", "h264_qsv", "h264_amf"), "H.265": ("hevc_nvenc", "hevc_qsv", "hevc_amf")}
_CPU = {"H.264": "libx264", "H.265": "libx265"}
_probados = {}


def _color(pix_fmt):
    return ["-vf", f"{VF_REC709},format={pix_fmt},{SETPARAMS_REC709}", *TAGS_REC709]


def _rate():
    return ["-b:v", BITRATE, "-minrate", BITRATE, "-maxrate", BITRATE, "-bufsize", BUFSIZE]


def codec_efectivo(codec, w, h):
    """El codec con el que se puede codificar de verdad: H.264 > 16384 px -> H.265."""
    if codec == "H.264" and max(w, h) > H264_MAX_LADO:
        return "H.265"
    return codec


def _args(codec, encoder, pix_fmt, ext, lado=0):
    """Argumentos de salida (sin -i) para un encoder concreto."""
    if codec in ("PRORES_HQ", "PRORES_422", "PRORES_LT"):
        perfil = {"PRORES_HQ": "3", "PRORES_422": "2", "PRORES_LT": "1"}[codec]
        return ["-c:v", "prores_ks", "-profile:v", perfil, "-vendor", "apl0", *_color("yuv422p10le")]
    if codec == "ANIMATION":
        return ["-c:v", "qtrle", "-pix_fmt", "rgb24"]
    out = ["-c:v", encoder]
    if encoder in ("h264_nvenc", "hevc_nvenc"):
        out += ["-preset", "p4", "-rc", "cbr", *_rate()]
    elif encoder in ("h264_qsv", "hevc_qsv"):
        out += ["-preset", "veryfast", *_rate()]
    elif encoder in ("h264_amf", "hevc_amf"):
        out += ["-quality", "speed", "-rc", "cbr", *_rate()]
    elif encoder == "libx264":
        out += ["-preset", X264_PRESET, *_rate(), "-x264-params", "nal-hrd=cbr"]
    elif encoder == "libx265":
        out += ["-preset", "veryfast", *_rate(),
                "-x265-params", f"strict-cbr=1:vbv-maxrate={BITRATE[:-1]}:vbv-bufsize={BUFSIZE[:-1]}:log-level=error"]
    out += _color(pix_fmt)
    if not (codec == "H.265" and lado > HEVC_BSF_MAX_LADO):   # hevc_metadata: "pic_width … out of range" > 16888
        out += _BSF[codec]
    if codec == "H.265":
        out += ["-tag:v", "hvc1"]          # QuickTime / players de Apple
    return out + ["-movflags", "+write_colr"]


def _cmd(codec, encoder, w, h, fps, out, pix_fmt):
    head = [FFMPEG_BINARY, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}",
            "-r", str(fps), "-i", "-", "-an"]
    return head + _args(codec, encoder, pix_fmt, os.path.splitext(out)[1], max(w, h)) + [out]


def _probar(codec, encoder):
    """True si el encoder funciona en este equipo (una vez por sesión)."""
    clave = (codec, encoder)
    if clave not in _probados:
        tmp = os.path.join(tempfile.gettempdir(), f"archie_probe_{encoder}_{os.getpid()}.mp4")
        cmd = [FFMPEG_BINARY, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=1920x288:r=25:d=0.2,format=rgb24",
               *_args(codec, encoder, "yuv420p", ".mp4"), tmp]
        try:
            proc = _popen(cmd)
            proc.communicate(timeout=20)
            _probados[clave] = proc.returncode == 0
        except Exception:
            _probados[clave] = False
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        debug(f"[Strips] encoder {encoder}: {'OK' if _probados[clave] else 'no disponible'}")
    return _probados[clave]


def encoders(codec, w, h):
    """[(encoder, pix_fmt)] por orden de preferencia."""
    if codec not in _GPU:
        return [(None, None)]
    impar = (w % 2) or (h % 2)
    if impar:   # 4:2:0 no admite medidas impares: 4:4:4 en CPU, medida exacta del sheet
        return [(_CPU[codec], "yuv444p")]
    tope = H264_GPU_MAX_LADO if codec == "H.264" else HEVC_GPU_MAX_LADO
    if max(w, h) > tope:   # las GPU no codifican tan ancho: directo a CPU (sin intentos fallidos)
        return [(_CPU[codec], "yuv420p")]
    lista = [(e, "yuv420p") for e in _GPU[codec] if _probar(codec, e)]
    return lista + [(_CPU[codec], "yuv420p")]


def renderizar_strip(json_path, output_filename, progress_callback=None, cancel_check=None):
    """Renderiza el strip descrito en json_path (strips_motor.datos_render) a output_filename."""
    with open(json_path, "r", encoding="utf-8") as f:
        datos = json.load(f)
    fps = datos.get("fps") or 25
    fps = int(fps) if float(fps) == int(fps) else float(fps)
    codec = (datos.get("strip") or {}).get("codec") or "H.265"
    escena = _Escena(datos, fps)
    try:
        w, h, n = escena.w, escena.h, escena.n_frames
        efectivo = codec_efectivo(codec, w, h)
        if efectivo != codec:
            log_error(f"[Strips] {os.path.basename(output_filename)}: {w}x{h} no cabe en H.264 (máx. "
                      f"{H264_MAX_LADO} px) -> se codifica en H.265")
            codec = efectivo
        opciones = encoders(codec, w, h)
        frames = escena.frames()
        for intento, (encoder, pix_fmt) in enumerate(opciones):
            enc = _Encoder(_cmd(codec, encoder, w, h, fps, output_filename, pix_fmt))
            last = -1.0
            try:
                for i in range(n):
                    if cancel_check and cancel_check():
                        raise RenderCancelled()
                    enc.write(next(frames).tobytes())
                    pct = (i + 1) / float(n)
                    if progress_callback and (pct - last >= 0.01 or i + 1 == n):
                        last = pct
                        progress_callback(pct)
                enc.finish()
                debug(f"[Strips] {os.path.basename(output_filename)}: {w}x{h} @ {fps} fps, {n} frames, "
                      f"{encoder or codec}")
                return encoder or codec
            except RenderCancelled:
                enc.kill()
                raise
            except Exception as e:
                enc.kill()
                if intento + 1 < len(opciones):
                    log_error(f"[Strips] {encoder} falló ({e}); se repite con {opciones[intento + 1][0]}")
                    _probados[(codec, encoder)] = False
                    escena.close()
                    escena.__init__(datos, fps)
                    frames = escena.frames()
                    continue
                raise
    finally:
        escena.close()
