import json
import math
import numpy as np
import os
import traceback
from PIL import Image
from moviepy import VideoFileClip, ImageClip, ColorClip, CompositeVideoClip, VideoClip, concatenate_videoclips
from proglog import ProgressBarLogger
from log_utils import debug, log_error
from edge_cases import edge_de, filas_system, logos_bajo_anims
from amplify import caja, rects_sin_led, filas_sistema, bandas_fondo, mosaico  # v0.95: AMPLIFY / v0.96: fondo por fila
from render_rapido import args_rec709, fps_de  # v0.55: color Rec.709 · v0.57: fps del perfil del estadio
from render_rapido import H264_MAX_LADO, _args_x265  # v1.15: MEGA STRIP en H.265

class UILogger(ProgressBarLogger):
    def __init__(self, ui_callback, cancel_check=None):
        super().__init__()
        self.ui_callback = ui_callback
        self.cancel_check = cancel_check
        self.last_percent = -1
        self.active_bar = None

    def callback(self, **kwargs):
        if self.cancel_check and self.cancel_check(): raise Exception("RENDER_CANCELLED")
        if "message" in kwargs: debug(f"[Motor] {kwargs['message']}")

    def bars_callback(self, bar, attr, value, old_value):
        if self.cancel_check and self.cancel_check(): raise Exception("RENDER_CANCELLED")
        total = self.bars[bar].get('total', 0)
        if total > 0:
            percent = value / total
            if self.active_bar != bar or percent < self.last_percent:
                self.active_bar = bar
                self.last_percent = -1
            if percent - self.last_percent >= 0.01 or percent >= 1.0:
                self.last_percent = percent
                if self.ui_callback: self.ui_callback(percent)

def es_video(archivo):
    if not archivo: return False
    ext = os.path.splitext(archivo)[1].lower()
    return ext in ['.mov', '.mp4', '.m4v', '.avi']

def aplicar_letterbox_pil(img, target_w, target_h, resample_method):
    if target_w <= 0 or target_h <= 0:
        return Image.new("RGBA", (max(1, target_w), max(1, target_h)), (0, 0, 0, 255))
    ratio = min(target_w / float(img.width), target_h / float(img.height))
    new_w = max(1, int(img.width * ratio))
    new_h = max(1, int(img.height * ratio))
    resized = img.resize((new_w, new_h), resample_method)
    canvas = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 255))
    paste_x = (target_w - new_w) // 2
    paste_y = (target_h - new_h) // 2
    canvas.paste(resized, (paste_x, paste_y), resized if resized.mode == "RGBA" else None)
    return canvas

def detectar_movimiento_video(clip, threshold=1.0):
    """
    Muestrea 3 frames del vídeo (inicio, mitad y fin). Si la diferencia 
    de píxeles es prácticamente cero, determina que es un vídeo estático.
    """
    try:
        if clip.duration <= 0.1: 
            return False
        
        f0 = clip.get_frame(0)
        f_mid = clip.get_frame(clip.duration / 2.0)
        f_end = clip.get_frame(max(0, clip.duration - 0.1))
        
        # Calculamos la diferencia media absoluta (MAD) entre frames
        diff1 = np.mean(np.abs(f0.astype(float) - f_mid.astype(float)))
        diff2 = np.mean(np.abs(f0.astype(float) - f_end.astype(float)))
        
        return (diff1 > threshold) or (diff2 > threshold)
    except Exception as e:
        log_error(f"Fallo en detección de movimiento, asumiendo estático: {e}")
        return False

def obtener_clip_fondo_inteligente(bg_path, w_total, h_total, duracion_objetivo):
    """
    Evalúa el fondo y devuelve un ImageClip (si es estático) o un VideoClip 
    animado optimizado con repetición horizontal (np.tile) si tiene movimiento.
    """
    if not bg_path:
        return ColorClip(size=(w_total, h_total), color=(0,0,0), duration=duracion_objetivo)

    try:
        if es_video(bg_path):
            clip_orig = VideoFileClip(bg_path).resized(height=h_total)
            tiene_movimiento = detectar_movimiento_video(clip_orig)
            
            if not tiene_movimiento:
                debug(f"Fondo optimizado: Vídeo SIN movimiento detectado ({os.path.basename(bg_path)}). Congelando frame 0.")
                pil_bg = Image.fromarray(clip_orig.get_frame(0)).convert("RGB")
                clip_orig.close()
            else:
                debug(f"Fondo animado DETECTADO ({os.path.basename(bg_path)}). Renderizando stream dinámico.")
                new_bg_w = max(1, int(h_total * (clip_orig.w / max(1, clip_orig.h))))
                clip_orig = clip_orig.resized(width=new_bg_w, height=h_total)
                repeats = int(math.ceil(w_total / float(new_bg_w)))
                dur_orig = clip_orig.duration

                # Generador dinámico de frames con repetición ultra-rápida (np.tile)
                def make_tiled_bg(t):
                    fr = clip_orig.get_frame(t % dur_orig)
                    tiled = np.tile(fr, (1, repeats, 1))
                    return tiled[:, :w_total, :] 

                return VideoClip(make_tiled_bg, duration=duracion_objetivo)
        else:
            pil_bg = Image.open(bg_path).convert("RGB")
            
        # --- RUTA ESTÁTICA (Imágenes o Vídeos sin movimiento) ---
        aspect_ratio = pil_bg.width / max(1, pil_bg.height)
        new_bg_w = max(1, int(h_total * aspect_ratio))
        pil_bg = pil_bg.resize((new_bg_w, h_total), Image.Resampling.LANCZOS)
        
        canvas = Image.new("RGB", (w_total, h_total))
        for x in range(0, w_total, new_bg_w): 
            canvas.paste(pil_bg, (x, 0))
            
        return ImageClip(np.array(canvas)).with_duration(duracion_objetivo)

    except Exception as e:
        traceback.print_exc()
        log_error(f"Error generando fondo, aplicando negro: {e}")
        return ColorClip(size=(w_total, h_total), color=(0,0,0), duration=duracion_objetivo)

def _despremultiplicar_clip(clip, ruta):
    """v1.14: MoviePy compone el alfa como recto. Si el ELEMENT está premultiplicado (ProRes 4444 de AE) el color se
    divide por el alfa, como en render_rapido / FRAME_CACHE; si no, los bordes con feather / blur salen oscuros."""
    try:
        from alpha_utils import es_premultiplicado
        mask = clip.mask
        if mask is None or not es_premultiplicado(ruta):
            return clip
    except Exception as e:
        log_error(f"No se pudo comprobar el alfa de '{os.path.basename(ruta)}': {e}")
        return clip

    def recto(get_frame, t):
        rgb = get_frame(t)
        a = np.asarray(mask.get_frame(t), dtype=np.float32)[..., None]
        semi = (a > 0) & (a < 1)
        if not semi.any():
            return rgb
        out = np.where(semi, np.minimum(255.0, rgb.astype(np.float32) / np.maximum(a, 1e-6) + 0.5), rgb)
        return out.astype(np.uint8)
    return clip.transform(recto)


def obtener_clip_fuente(ruta, h_total, duracion=None, velocidad=None):
    if not ruta: return None
    debug(f"Cargando clip para render: {ruta}")
    try:
        if es_video(ruta):
            clip = _despremultiplicar_clip(VideoFileClip(ruta, has_mask=True), ruta).resized(height=h_total)
            if velocidad and abs(float(velocidad) - 1.0) > 1e-6:   # v1.16: remap (versiones de duración)
                clip = clip.with_speed_scaled(factor=float(velocidad))
            if duracion:
                if clip.duration < duracion:
                    repeticiones = int(math.ceil(duracion / clip.duration))
                    clip = concatenate_videoclips([clip] * repeticiones).with_duration(duracion)
                else:
                    clip = clip.with_duration(duracion)
            return clip
        else:
            clip = ImageClip(ruta).resized(height=h_total)
            if duracion: clip = clip.with_duration(duracion)
            return clip
    except Exception as e:
        traceback.print_exc()
        log_error(f"Error al cargar clip {ruta}: {e}")
        return None

def construir_mega_strip(datos):
    debug("Iniciando construcción visual de Mega Strip...")
    w_total = datos["dimensiones_globales"]["width"]
    h_total = datos["dimensiones_globales"]["height"]
    archivos = datos["archivos_fuente"]

    bg_path = archivos.get("background")
    logo_path = archivos.get("static_logo")
    
    valid_anims = [f for f in archivos.get("anim_zones", []) if f is not None]
    if not valid_anims and archivos.get("anim_zone"): valid_anims = [archivos["anim_zone"]]

    duracion_video = 1.0
    anim_clips_base = []
    
    for path in valid_anims:
        if es_video(path):
            try:
                temp_clip = VideoFileClip(path)
                if temp_clip.duration > duracion_video: duracion_video = temp_clip.duration
                temp_clip.close()
            except Exception as e:
                log_error(f"Error obteniendo duración de {path}: {e}")
            
    if datos.get("duracion_forzada"):   # v1.16 / v1.12: dura lo que pide el estadio / strip
        duracion_video = float(datos["duracion_forzada"])
    velocidad = datos.get("velocidad") or {}
    for path in valid_anims:
        anim_clips_base.append(obtener_clip_fuente(path, h_total, duracion_video, velocidad.get(path)))

    # 1. Obtención del fondo mediante motor inteligente (animado o estático según detección)
    bandas = bandas_fondo(datos, w_total, h_total)
    if len(bandas) > 1:
        # v0.96: 2 rows -> cada tramo del fondo al alto de su fila (AMPLIFY: a 1st + 2nd solo en la zona amplificada)
        fondo_base = ColorClip(size=(w_total, h_total), color=(0, 0, 0), duration=duracion_video)
        lista_composicion = [fondo_base] + [
            obtener_clip_fondo_inteligente(bg_path, x1 - x0, alto, duracion_video).with_position((x0, y))
            for x0, x1, y, alto in bandas]
    else:
        fondo_base = obtener_clip_fondo_inteligente(bg_path, w_total, h_total, duracion_video)
        lista_composicion = [fondo_base]

    clip_logo_base = obtener_clip_fuente(logo_path, h_total, duracion_video, velocidad.get(logo_path))
    # v0.61: en Logo Under los logos se pintan antes que las ANIM ZONES (quedan debajo)
    logos_debajo = logos_bajo_anims(datos)
    capas_anim = []

    for nombre_zona, datos_zona in datos["zonas"].items():
        for elemento in datos_zona["elementos"]:
            tipo = elemento["tipo"]
            pos_x = elemento["x_absoluta"]
            w_elem = max(1, elemento["width"])
            pos_y, h_elem = caja(elemento, h_total)   # v0.95: AMPLIFY (GL a 1 fila, TL a 1st + 2nd)

            if tipo == "center_board" and w_elem > 0:
                cb_path = archivos.get("center_board")
                mostrar_cb = datos.get("config", {}).get("show_cb", True)
                if cb_path and mostrar_cb:
                    try:
                        if es_video(cb_path):
                            with VideoFileClip(cb_path) as cl:
                                frame_0 = cl.get_frame(0)
                                pil_cb = Image.fromarray(frame_0).convert("RGBA")
                        else:
                            pil_cb = Image.open(cb_path).convert("RGBA")
                        
                        cb_encuadrado = aplicar_letterbox_pil(pil_cb, w_elem, h_elem, Image.Resampling.LANCZOS)
                        clip_cb = ImageClip(np.array(cb_encuadrado)).with_duration(duracion_video).with_position((pos_x, pos_y))
                        lista_composicion.append(clip_cb)
                    except Exception as e:
                        log_error(f"Error procesando Center Board en render, aplicando negro: {e}")
                        clip = ColorClip(size=(w_elem, h_elem), color=(0, 0, 0), duration=duracion_video).with_position((pos_x, pos_y))
                        lista_composicion.append(clip)
                else:
                    clip = ColorClip(size=(w_elem, h_elem), color=(0, 0, 0), duration=duracion_video).with_position((pos_x, pos_y))
                    lista_composicion.append(clip)
            elif tipo == "anim_zone" and anim_clips_base:
                a_idx = elemento.get("anim_idx", 0) % len(anim_clips_base)
                if anim_clips_base[a_idx]:
                    clip = anim_clips_base[a_idx].resized((w_elem, h_elem)).with_position((pos_x, pos_y))
                    (capas_anim if logos_debajo else lista_composicion).append(clip)
                
    for nombre_zona, datos_zona in datos["zonas"].items():
        for elemento in datos_zona["elementos"]:
            tipo = elemento["tipo"]
            pos_x = elemento["x_absoluta"]
            w_elem = max(1, elemento["width"])
            pos_y, h_elem = caja(elemento, h_total)

            if tipo == "static_logo" and clip_logo_base:
                if elemento.get("logo_under_type") == "frozen":
                    frame_0 = clip_logo_base.get_frame(0)
                    clip = ImageClip(frame_0).with_duration(duracion_video).resized((w_elem, h_elem)).with_position((pos_x, pos_y))
                    if getattr(clip_logo_base, 'mask', None):
                        mask_frame_0 = clip_logo_base.mask.get_frame(0)
                        mask_clip = ImageClip(mask_frame_0, is_mask=True).with_duration(duracion_video)
                        clip = clip.with_mask(mask_clip)
                else:
                    clip = clip_logo_base.resized((w_elem, h_elem)).with_position((pos_x, pos_y))

                lista_composicion.append(clip)

    lista_composicion.extend(capas_anim)  # v0.61: Logo Under -> ANIM ZONES encima de los logos

    # v0.52: zonas negras del edge case (brands reservados), encima de todo
    for a, b in (edge_de(datos).get("zonas_negras") or []):
        a, b = max(0, a), min(w_total, b)
        if b > a:
            lista_composicion.append(ColorClip(size=(b - a, h_total), color=(0, 0, 0), duration=duracion_video).with_position((a, 0)))
    for x0, y0, x1, y1 in rects_sin_led(datos):   # v0.95: AMPLIFY, sin pantalla encima de las Goal Lines
        lista_composicion.append(ColorClip(size=(x1 - x0, y1 - y0), color=(0, 0, 0), duration=duracion_video).with_position((x0, y0)))

    mega_strip_clip = CompositeVideoClip(lista_composicion, size=(w_total, h_total))
    debug("Composición base de Mega Strip finalizada.")
    return mega_strip_clip, w_total, h_total, duracion_video

def renderizar_megastrip(json_path, output_filename="resultado_megastrip.mov", progress_callback=None, cancel_check=None):
    with open(json_path, 'r', encoding='utf-8') as f: datos = json.load(f)
    mega_strip_clip, w_total, h_total, duracion = construir_mega_strip(datos)
    logger = UILogger(progress_callback, cancel_check) if progress_callback else "bar"

    debug("Iniciando MoviePy write_videofile (MEGASTRIP)...")
    mega_strip_clip.write_videofile(
        output_filename, fps=fps_de(datos), codec="libx264", audio=False, ffmpeg_params=["-pix_fmt", "yuv420p", *args_rec709()], logger=logger
    )
    mega_strip_clip.close()
    debug("Render MEGASTRIP finalizado.")

def renderizar_system_file_moviepy(json_path, output_filename="resultado_system.mp4", progress_callback=None, cancel_check=None, row_target=None):
    with open(json_path, 'r', encoding='utf-8') as f: datos = json.load(f)
    mega_strip_clip, w_total, h_total, duracion = construir_mega_strip(datos)
    
    sys_data = datos.get("system_setup", {})
    sys_in = {"canvas_width": sys_data.get("canvas_width", 3840), "canvas_height": sys_data.get("canvas_height", 2160),
              "canvas_mask": sys_data.get("canvas_mask", 96), "offset_x": sys_data.get("offset_x", 0),
              "offset_y": sys_data.get("offset_y", 0),
              "mega_strip": bool(sys_data.get("mega_strip"))}   # v1.15
    # v0.52: filas estándar o tramos explícitos del edge case
    # v0.95: AMPLIFY -> 1st row / 2nd row (ver amplify.filas_sistema)
    filas, (src_y_start, src_y_end), sys_fila = filas_sistema(datos, row_target, w_total, h_total, sys_in)
    sys_w, sys_h = sys_fila["canvas_width"], sys_fila["canvas_height"]
    h_slice = src_y_end - src_y_start
    
    def make_system_frame(t):
        mega_frame = mega_strip_clip.get_frame(t)
        sys_frame = np.zeros((sys_h, sys_w, 3), dtype=np.uint8)
        
        for crop_x1, crop_x2, x_canvas, paste_y in filas:
            crop_x2 = min(crop_x2, crop_x1 + max(0, sys_w - x_canvas))
            if crop_x1 >= crop_x2: continue 
            
            y1, y2 = paste_y, paste_y + h_slice
            cur_src_y1, cur_src_y2 = src_y_start, src_y_end
            
            if y1 < 0: 
                cur_src_y1 = src_y_start - y1
                y1 = 0
            if y2 > sys_h: 
                cur_src_y2 = src_y_end - (y2 - sys_h)
                y2 = sys_h
            if y1 >= y2: continue
            
            width_to_paste = crop_x2 - crop_x1
            sys_frame[y1:y2, x_canvas:x_canvas+width_to_paste] = mega_frame[cur_src_y1:cur_src_y2, crop_x1:crop_x2]
            
        return sys_frame
        
    system_clip_final = VideoClip(make_system_frame).with_duration(duracion)
    logger = UILogger(progress_callback, cancel_check) if progress_callback else "bar"

    debug(f"Iniciando MoviePy write_videofile (SYSTEM - {row_target or 'FULL'})...")
    if max(sys_w, sys_h) > H264_MAX_LADO:
        # v1.15: MEGA STRIP (p. ej. 24960x90): libx264 no admite más de 16384 px -> H.265 CBR con libx265
        args = _args_x265(sys_w, sys_h)
        system_clip_final.write_videofile(
            output_filename, fps=fps_de(datos), codec="libx265", bitrate="15000k", audio=False,
            ffmpeg_params=args[args.index("-minrate"):], logger=logger
        )
    else:
        system_clip_final.write_videofile(
            output_filename, fps=fps_de(datos), codec="libx264", bitrate="15000k", audio=False, 
            ffmpeg_params=["-minrate", "15000k", "-maxrate", "15000k", "-bufsize", "30000k", "-pix_fmt", "yuv420p", *args_rec709()], logger=logger
        )
    
    system_clip_final.close()
    mega_strip_clip.close()
    debug("Render SYSTEM finalizado.")

# ---------------------------------------------------------------- Entrada pública
# System File con el motor rápido (render_rapido.py, ffmpeg directo). Si falla por cualquier motivo que no sea una cancelación,
# se repite con el motor MoviePy de siempre para que el render no se pierda.
def renderizar_system_file(json_path, output_filename="resultado_system.mp4", progress_callback=None, cancel_check=None, row_target=None):
    try:
        import render_rapido
        return render_rapido.renderizar_system_file(json_path, output_filename, progress_callback, cancel_check, row_target)
    except Exception as e:
        if "RENDER_CANCELLED" in str(e): raise
        traceback.print_exc()
        log_error(f"Render rápido falló, usando motor MoviePy: {e}")
    return renderizar_system_file_moviepy(json_path, output_filename, progress_callback, cancel_check, row_target)
