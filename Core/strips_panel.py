"""
strips_panel.py (v1.12, modo STRIPS)
Interfaz del modo STRIPS: se activa con el selector "System Files / Strips" de la cabecera.

  - El selector de estadio lista los estadios de la pestaña MASTER ATLAS (Strips).
  - STRIPS (abajo a la izquierda, donde estaban MANUAL EDIT / AI ASSISTANT): checkboxes por estadio, agrupados por
    proveedor / set. Todos marcados por defecto. Gris = faltan specs (no se puede marcar), rojo = alto > 288
    (no se renderiza), REVIEW (amarillo) = ELEMENT ajustado al ancho (se renderiza igualmente).
  - STRIPS PREVIEW (derecha, sustituye a SYSTEM FILE / 3D / ARCHITECTURE PREVIEW): una pestaña por trabajo
    (estadio × campaña, Roll Out), arriba el strip activo a escala grande (editor) y debajo todos los strips
    seleccionados del trabajo, nombrados con su código.
  - Editor: los gaps se recalculan solos. Botón derecho sobre un ELEMENT: Delete / Duplicate / Freeze frame 0 /
    Add LOGO / Add ANIM / Replace with. Botón derecho sobre el fondo: Freeze BG frame 0 / Add LOGO / Add ANIM.
    v1.19: USE BG SMALL (en los dos menús): fondo BG SMALL en el strip (automático si no cabe una ANIM completa).
    Selector de layouts alternativos y "Suggested layout".
  - Cola: "Add active job to Queue" y "Add ALL to Queue" -> Output\\<Estadio>\\<Estadio>_<código>_<campaña>.<ext>

La selección de strips es por estadio (todas las campañas de un estadio comparten la misma selección).
"""
import copy
import json
import math
import os
import tempfile
import threading
import time
import tkinter as tk

import customtkinter as ctk
from PIL import Image, ImageDraw, ImageTk

import strips_motor as sm
import popup_pos as pp  # v1.15: desplegables en el monitor correcto
import strips_json as sj  # v1.15: JSON del trabajo (AE / importar en ARCHIE)
from strips_loader import cargar_strips, nombre_archivo, ST_OK, ST_MISSING, ST_TOO_TALL
from frame_cache import FRAME_CACHE, is_video
from log_utils import debug, log_error

MODO_SYSTEM, MODO_STRIPS = "System Files", "Strips"
ELEGIR = "▸ SELECT STADIUM"

C_BG = "#0c0c0c"
C_STRIP = "#1c1c24"
C_YELLOW = "#FFC400"
C_RED = "#FF3B3B"
C_GREY_TXT = "#A0A0A0"
C_OK = "#27AE60"
C_MAGENTA = "#FF099A"   # magenta AIM (recuadro de la lupa)
LUPA_W = 680            # ancho del cuadro flotante de la lupa (px)
LUPA_H_MAX = 140        # alto máximo del strip dentro de la lupa (px)
LUPA_TOLERANCIA = 12    # px alrededor de un strip en los que también salta la lupa
VECINA_MAX = 1.0        # v1.18: strips TILE -> hasta una pantalla vecina entera a cada lado (fracción del strip)
VECINA_MIN = 0.35       # v1.18: ... y como mínimo este tramo, aunque el strip tenga que verse más pequeño
VECINA_OSCURO = 0.45    # v1.18: cuánto se oscurece la vecina

PREVIEW_FRAME_H = 64   # alto al que se decodifican los vídeos para la vista general
PREVIEW_FPS = 20       # pasos de la reproducción en la preview
STRIP_X0 = 10          # margen izquierdo de los strips en la vista general (el rótulo va encima)
ROTULO_H = 21          # alto de la línea del rótulo encima de cada strip
ROW_GAP = 12
MAX_HISTORIA = 40


class Trabajo:
    """Un trabajo del Roll Out: estadio + campaña (ELEMENTS) + el layout de cada strip."""
    _n = 0

    def __init__(self, stadium, archivos, campaign):
        Trabajo._n += 1
        self.uid = Trabajo._n
        self.stadium = stadium
        self.archivos = copy.deepcopy(archivos)
        self.campaign = campaign or ""
        self.medidas = None            # strips_motor.Medidas (se leen en segundo plano)
        self.layouts = {}              # strip id -> {"items": [...], "bg_frozen": bool, "custom": bool,
        #                                             "bg_small": None | bool}  (v1.19: None = automático)
        self.undo, self.redo = [], []
        self.firma = None              # ELEMENTS con los que se calcularon los layouts
        self.sin_logos = False         # v1.14: No logos between anim zones
        self.logo_encima = False       # v1.14: Logo under over Anim Zones (solo con LOGO UNDER)

    def titulo(self):
        camp = self.campaign or "no campaign"
        return f"{self.stadium} · {camp}" if self.stadium else f"(no stadium) · {camp}"


def _firma_archivos(a):
    anims = [x for x in (a.get("anim_zones") or []) if x]
    return (a.get("background"), a.get("static_logo"), tuple(anims))


class StripsMode:
    def __init__(self, app, config_dir):
        self.app = app
        self.config_dir = config_dir
        self.activo = False
        self.estadios = None           # {estadio: [strips]} (se carga al entrar en el modo)
        self.fuente = None
        self.jobs = []
        self.ij = -1                   # trabajo activo
        self.seleccion = {}            # estadio -> set(ids)
        self.strip_activo = {}         # uid trabajo -> id strip en el editor
        self._selector = None          # desplegable de estadios con casillas
        self._timer_carga = None       # carga de las pestañas no activas, de una en una
        self._clic_fuera_instalado = False
        self.t = 0.0                   # instante de la preview (s): barra de reproducción
        self.playing = False
        self._tick_id = None
        self._t_last = None
        self._ed_ocupado = False
        self._gen = 0                  # id del pintado en curso (descarta resultados obsoletos)
        self._timer_media = None
        self._timer_pintar = None
        self._fotos = []
        self._filas = []               # vista general: [(y0, y1, strip, escala, x0)]
        self._sys_estado = None
        self._suspender_traza = False
        self._construir()

    # ================================================================ construcción
    def _construir(self):
        app = self.app
        # ---- panel de checkboxes (en lugar de MANUAL EDIT / AI ASSISTANT)
        self.lista = ctk.CTkFrame(app.left_panel, fg_color=app.c_white, corner_radius=10)
        cab = ctk.CTkFrame(self.lista, fg_color="transparent")
        cab.pack(fill="x", padx=14, pady=(10, 2))
        self.lbl_lista = ctk.CTkLabel(cab, text="STRIPS", font=app.font_t2, text_color=app.c_text_dark, anchor="w")
        self.lbl_lista.pack(side="left")
        for txt, fn in (("None", lambda: self._marcar_todos(False)), ("All", lambda: self._marcar_todos(True))):
            ctk.CTkButton(cab, text=txt, width=40, height=20, fg_color=app.c_light_grey, hover_color="#E0E0E0",
                          text_color=app.c_text_dark, font=ctk.CTkFont(size=11), command=fn).pack(side="right", padx=2)
        # (sin textvariable: con ella CTkEntry no enseña el placeholder)
        self.filtro = ctk.CTkEntry(self.lista, placeholder_text="🔍 Filter (e.g. Touchline, 2GL)…",
                                   height=26, font=ctk.CTkFont(size=11), fg_color=app.c_light_grey, border_width=0,
                                   text_color=app.c_text_dark)
        self.filtro.pack(fill="x", padx=14, pady=(2, 4))
        self.filtro.bind("<KeyRelease>", lambda e: self._pintar_lista())
        # v1.14: las mismas casillas que en Manual Edit (System Files), por trabajo (estadio + campaña)
        # v1.18: en su propia tarjeta (JOB OPTIONS), separada de la lista de strips para no confundirlas con ellos
        self.opciones = ctk.CTkFrame(app.left_panel, fg_color=app.c_white, corner_radius=10)
        cab_opc = ctk.CTkFrame(self.opciones, fg_color="transparent")
        cab_opc.pack(fill="x", padx=14, pady=(8, 2))
        ctk.CTkLabel(cab_opc, text="JOB OPTIONS", font=app.font_t2, text_color=app.c_text_dark,
                     anchor="w").pack(side="left")
        ctk.CTkLabel(cab_opc, text="apply to every strip of the active job", font=ctk.CTkFont(size=10),
                     text_color=app.c_text_muted).pack(side="left", padx=(8, 0))
        opc = ctk.CTkFrame(self.opciones, fg_color=app.c_light_grey, corner_radius=6)
        opc.pack(fill="x", padx=10, pady=(0, 10))
        self.sin_logos_var = ctk.BooleanVar(value=False)
        self.chk_sin_logos = ctk.CTkCheckBox(opc, text="No logos between anim zones", variable=self.sin_logos_var,
                                             command=self.on_sin_logos, checkbox_width=16, checkbox_height=16,
                                             font=ctk.CTkFont(size=11), fg_color=app.c_magenta,
                                             text_color=app.c_text_dark)
        self.chk_sin_logos.pack(anchor="w", padx=8, pady=(6, 2))
        self.logo_encima_var = ctk.BooleanVar(value=False)
        self.chk_logo_encima = ctk.CTkCheckBox(opc, text="Logo under over Anim Zones", variable=self.logo_encima_var,
                                               command=self.on_logo_encima, checkbox_width=16, checkbox_height=16,
                                               font=ctk.CTkFont(size=11), fg_color=app.c_magenta,
                                               text_color=app.c_text_dark, state="disabled")
        self.chk_logo_encima.pack(anchor="w", padx=8, pady=(0, 6))
        self.scroll = ctk.CTkScrollableFrame(self.lista, fg_color="transparent")
        self.scroll.pack(fill="both", expand=True, padx=6, pady=(0, 4))
        ley = ctk.CTkFrame(self.lista, fg_color="transparent")
        ley.pack(fill="x", padx=14, pady=(0, 8))
        for txt, col in (("REVIEW = fitted to width (renders)", "#B98900"), ("HEIGHT > 288 = not rendered", C_RED),
                         ("grey = missing specs", C_GREY_TXT)):
            ctk.CTkLabel(ley, text=txt, font=ctk.CTkFont(size=10), text_color=col).pack(side="left", padx=(0, 8))

        # ---- preview única (en lugar de SYSTEM FILE / 3D / ARCHITECTURE PREVIEW)
        self.preview = ctk.CTkFrame(app.preview_area, fg_color="transparent")
        self.tabs_bar = ctk.CTkFrame(self.preview, fg_color="transparent")
        self.tabs_bar.pack(fill="x", pady=(0, 5))
        self._tabs_w = 0
        self.tabs_bar.bind("<Configure>", self._tabs_resize)
        caja = ctk.CTkFrame(self.preview, corner_radius=10, border_width=2, border_color=app.c_magenta, fg_color=C_BG)
        caja.pack(fill="both", expand=True)
        cab = ctk.CTkFrame(caja, fg_color="transparent")
        cab.pack(fill="x", padx=10, pady=(6, 2))
        self.lbl_titulo = ctk.CTkLabel(cab, text="STRIPS PREVIEW", font=ctk.CTkFont(size=14, weight="bold"),
                                       text_color=app.c_magenta)
        self.lbl_titulo.pack(side="left")
        self.hover_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(cab, text="HOVER zoom", width=90, checkbox_width=16, checkbox_height=16,
                        font=ctk.CTkFont(size=11), text_color="#DDDDDD", fg_color=app.c_magenta,
                        hover_color="#D1007A", variable=self.hover_var,
                        command=self._lupa_toggle).pack(side="left", padx=(14, 0))
        ctk.CTkButton(cab, text="↺ Suggested layout", width=120, height=20, fg_color="#2b2b2b", hover_color="#3a3a3a",
                      border_width=1, border_color="gray", command=self.layout_sugerido).pack(side="right", padx=4)
        self.layout_var = ctk.StringVar(value="")
        self.menu_layout = ctk.CTkOptionMenu(cab, values=[""], variable=self.layout_var, command=self._elegir_layout,
                                             width=230, height=20, fg_color="#2b2b2b", button_color="#1a1a1a",
                                             button_hover_color=app.c_magenta, font=ctk.CTkFont(size=11),
                                             dynamic_resizing=False)
        self.menu_layout.pack(side="right", padx=4)
        self.lbl_layout = ctk.CTkLabel(cab, text="Layout:", text_color="gray", font=ctk.CTkFont(size=11))
        self.lbl_layout.pack(side="right")

        # strip seleccionado (clic en la vista general): su info y su layout en el desplegable de arriba
        self.lbl_editor = ctk.CTkLabel(caja, text="", text_color="#DDDDDD", font=ctk.CTkFont(size=11), anchor="w")
        self.lbl_editor.pack(fill="x", padx=14)
        # barra de reproducción (como en la ARCHITECTURE PREVIEW del modo System Files)
        barra = ctk.CTkFrame(caja, fg_color="transparent")
        barra.grid_columnconfigure(3, weight=1)
        self.btn_play = ctk.CTkButton(barra, text="▶", width=34, height=24, fg_color=app.c_magenta,
                                      hover_color="#d1077e", font=ctk.CTkFont(size=13, weight="bold"),
                                      command=self.play_pausa)
        self.btn_play.grid(row=0, column=0, padx=(0, 6))
        self.loop_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(barra, text="Loop", width=60, checkbox_width=16, checkbox_height=16, font=ctk.CTkFont(size=11),
                        text_color="gray", fg_color=app.c_magenta, variable=self.loop_var).grid(row=0, column=1,
                                                                                                padx=(0, 4))
        self.lbl_tiempo = ctk.CTkLabel(barra, text="00:00.0 / 00:00.0", text_color="gray", width=120,
                                       font=ctk.CTkFont(family="Consolas", size=11))
        self.lbl_tiempo.grid(row=0, column=2, padx=(0, 8))
        self.slider = ctk.CTkSlider(barra, from_=0, to=1, number_of_steps=1000, height=14,
                                    button_color=app.c_magenta, button_hover_color="#d1077e",
                                    progress_color=app.c_magenta, command=self._scrub)
        self.slider.set(0)
        self.slider.grid(row=0, column=3, sticky="ew")
        ctk.CTkLabel(caja, text="Click a strip to select it (Layout menu above)  —  Right-click an element: Delete · Duplicate · Freeze frame 0 · Add LOGO / ANIM · "
                                "Replace  —  right-click the background: Freeze BG",
                     text_color="gray", font=ctk.CTkFont(size=10)).pack(fill="x", padx=14)
        self.lbl_aviso = ctk.CTkLabel(caja, text="", text_color=C_YELLOW, font=ctk.CTkFont(size=12, weight="bold"),
                                      anchor="w")
        self.lbl_aviso.pack(fill="x", padx=14)

        # barra de reproducción abajo del todo: mueve todos los strips a la vez
        barra.pack(side="bottom", fill="x", padx=12, pady=(2, 10))
        # vista general (todos los strips seleccionados del trabajo)
        gen = tk.Frame(caja, bg=C_BG)
        gen.pack(fill="both", expand=True, padx=12, pady=(4, 2))
        self.canvas = tk.Canvas(gen, bg=C_BG, highlightthickness=0)
        sb = ctk.CTkScrollbar(gen, command=self.canvas.yview)
        sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.bind("<Button-1>", self._clic_general)
        self.canvas.bind("<Button-3>", self._menu_general)
        self.canvas.bind("<Button-2>", self._menu_general)
        self.canvas.bind("<MouseWheel>", lambda e: self.canvas.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        self.canvas.bind("<Configure>", lambda e: self.pintar(retardo=150))
        # HOVER: lupa flotante con el detalle del strip bajo el cursor
        self.canvas.bind("<Motion>", self._lupa_mover)
        self.canvas.bind("<Leave>", lambda e: self._lupa_quitar())
        self._lupa_pos = None          # (x, y) del cursor en coordenadas del canvas
        self._lupa_ocupada = False
        self._lupa_pend = False
        self._lupa_foto = None
        self._zonas_lupa = []

        # ---- botones de abajo (en lugar de Generate AE Import / Batch / SYSTEM FILE / Render Preview)
        self.botones = ctk.CTkFrame(app.export_controls_frame, fg_color="transparent")
        for i in range(3):
            self.botones.grid_columnconfigure(i, weight=1)
        ctk.CTkButton(self.botones, text="Render active strip", font=ctk.CTkFont(size=13, weight="bold"), height=35,
                      fg_color="#E0E0E0", hover_color="#D0D0D0", text_color=app.c_text_dark,
                      command=self.render_strip_activo).grid(row=0, column=0, sticky="ew", padx=(0, 5))
        self.btn_cola_job = ctk.CTkButton(self.botones, text="Add active job to Queue", height=35,
                                          font=ctk.CTkFont(size=13, weight="bold"), fg_color="#2b2b2b",
                                          hover_color="#404040", text_color=app.c_white,
                                          command=lambda: self.a_cola(solo_activo=True))
        self.btn_cola_job.grid(row=0, column=1, sticky="ew", padx=5)
        self.btn_cola_todo = ctk.CTkButton(self.botones, text="Add ALL to Queue", height=35,
                                           font=ctk.CTkFont(size=13, weight="bold"), fg_color=app.c_magenta,
                                           hover_color="#D1007A", command=lambda: self.a_cola(solo_activo=False))
        self.btn_cola_todo.grid(row=0, column=2, sticky="ew", padx=(5, 0))
        # v1.15: JSON del trabajo (todos los strips del estadio) para After Effects o para volver a abrirlo en ARCHIE
        ctk.CTkButton(self.botones, text="💾 JSON", width=78, height=35, font=ctk.CTkFont(size=13, weight="bold"),
                      fg_color="#2b2b2b", hover_color="#404040", text_color=app.c_white,
                      command=self.exportar_json).grid(row=0, column=3, sticky="ew", padx=(5, 0))
        ctk.CTkButton(self.botones, text="📂", width=40, height=35, font=ctk.CTkFont(size=15),
                      fg_color="#2b2b2b", hover_color="#404040", text_color=app.c_white,
                      command=self.importar_json).grid(row=0, column=4, sticky="ew", padx=(5, 0))

        app.output_filename_var.trace_add("write", self._on_campana_escrita)

    # ================================================================ entrar / salir del modo
    def cambiar_modo(self, modo):
        if modo == MODO_STRIPS and not self.activo:
            self._entrar()
        elif modo == MODO_SYSTEM and self.activo:
            self._salir()

    def _entrar(self):
        app = self.app
        self.activo = True
        app.modo_strips = True
        # lo que había en System Files, para dejarlo igual al volver
        self._sys_estado = {
            "archivos": copy.deepcopy(app.archivos_cargados),
            "stadium": app.stadium_selector_global.get(),
            "filename": app.output_filename_var.get(),
            "elegido": app.estadio_elegido,
        }
        try:
            app.player.interrupt()
        except Exception:
            pass
        # izquierda: STRIPS en lugar de MANUAL EDIT / AI ASSISTANT; sin Center Board ni ★
        app.tabs_container.pack_forget()
        self.opciones.pack(fill="x", padx=5, pady=(5, 0))   # v1.18: casillas del trabajo, aparte
        self.lista.pack(fill="both", expand=True, padx=5, pady=(5, 0))
        app.cb_drop_col.grid_remove()
        if getattr(app, "bg_small_drop_col", None) is not None:   # v1.19: BG SMALL en el hueco del Center Board
            app.bg_small_drop_col.grid()
        app.btn_ref.grid_remove()
        app.btn_create_arch.configure(text="✨ Auto-distribute", command=self.auto_distribuir)
        app.btn_reset_arch.configure(command=self.reset)
        app.btn_undo.configure(command=self.deshacer)
        app.btn_redo.configure(command=self.rehacer)
        # derecha: preview única
        app.preview_tabs.grid_remove()
        app.preview_container.grid_remove()
        self.preview.grid(row=1, column=0, rowspan=2, sticky="nsew")
        app.btn_frame.pack_forget()
        self.botones.pack(fill="x", pady=(2, 0))
        app.lbl_base_filename.configure(text="Campaign:")
        app.lbl_warning.configure(text="")
        # selector de estadios: los del sheet de strips
        app.stadium_selector_global.configure(command=self.on_estadio)
        # desplegable de estadios con casillas (varios a la vez -> una pestaña por estadio)
        app.stadium_selector_global._open_dropdown_menu = self.abrir_selector
        if self.estadios is None:
            app.stadium_selector_global.configure(values=["Loading strips…"])
            app.stadium_selector_global.set("Loading strips…")
            threading.Thread(target=self._cargar, daemon=True).start()
        else:
            self._aplicar_estadios()
        self._restaurar_trabajo()

    def _salir(self):
        app = self.app
        self.parar()
        self._guardar_media()
        self.activo = False
        app.modo_strips = False
        self.lista.pack_forget()
        self.opciones.pack_forget()
        app.tabs_container.pack(fill="both", expand=True, padx=5, pady=(5, 0))
        if getattr(app, "bg_small_drop_col", None) is not None:
            app.bg_small_drop_col.grid_remove()
        app.cb_drop_col.grid()
        app.btn_ref.grid()
        app.btn_create_arch.configure(text="✨ Create Architecture", command=app.on_create_architecture)
        app.btn_reset_arch.configure(command=app.reset_layout_to_defaults)
        app.btn_undo.configure(command=app.undo_action)
        app.btn_redo.configure(command=app.redo_action)
        self.preview.grid_remove()
        app.preview_tabs.grid()
        app.preview_container.grid()
        self.botones.pack_forget()
        app.btn_frame.pack(fill="x", pady=(2, 0))
        app.lbl_base_filename.configure(text="Base Filename:")
        self.cerrar_selector()
        app.stadium_selector_global.__dict__.pop("_open_dropdown_menu", None)
        app.stadium_selector_global.configure(command=app.on_stadium_change, values=list(app.stadium_data.keys()))
        st = self._sys_estado or {}
        self._suspender_traza = True
        try:
            app.output_filename_var.set(st.get("filename", app.output_filename_var.get()))
        finally:
            self._suspender_traza = False
        self._poner_archivos(st.get("archivos") or app.archivos_cargados)
        app.estadio_elegido = st.get("elegido", app.estadio_elegido)
        app.stadium_selector_global.set(st.get("stadium") or ELEGIR)
        app.stadium_selector_global.configure(
            fg_color="#2b2b2b" if app.estadio_elegido else app.c_magenta,
            button_color="#1a1a1a" if app.estadio_elegido else "#D1007A")
        app._update_undo_redo_buttons()
        app.trigger_update()

    # ================================================================ datos del sheet
    def _cargar(self):
        datos, fuente = cargar_strips(self.config_dir)
        self.app.after(0, lambda: self._cargado(datos, fuente))

    def _cargado(self, datos, fuente):
        self.estadios, self.fuente = datos, fuente
        for est, lista in datos.items():
            self.seleccion.setdefault(est, {s["id"] for s in lista if s["estado"] == ST_OK})
        if self.activo:
            self._aplicar_estadios()
            self._restaurar_trabajo()
        pendiente, self._import_pendiente = getattr(self, "_import_pendiente", None), None
        if pendiente:   # v1.15: JSON importado mientras se cargaba el sheet de strips
            self.importar_doc(*pendiente)

    def recargar(self):
        """↺ de la cabecera en modo STRIPS: vuelve a leer el sheet."""
        threading.Thread(target=self._cargar, daemon=True).start()

    def _aplicar_estadios(self):
        app = self.app
        nombres = list((self.estadios or {}).keys()) or ["No strips (check the sheet)"]
        app.stadium_selector_global.configure(values=nombres)
        job = self.job
        if job and job.stadium:
            app.stadium_selector_global.set(job.stadium)
            app.stadium_selector_global.configure(fg_color="#2b2b2b", button_color="#1a1a1a")
        else:
            app.stadium_selector_global.set(ELEGIR)
            app.stadium_selector_global.configure(fg_color=app.c_magenta, button_color="#D1007A")

    def filtrar_estadios(self, query):
        nombres = list((self.estadios or {}).keys())
        q = (query or "").lower().strip()
        filtrados = [n for n in nombres if q in n.lower()] if q else nombres
        self.app.stadium_selector_global.configure(values=filtrados or ["No matches found"])
        if self.activo and self.estadios:
            if self._selector is None and q:
                self.abrir_selector()
            self._pintar_selector()
        return filtrados

    # ---------------------------------------------------------------- selector de estadios con casillas
    def _filtro(self):
        try:
            return (self.app.stadium_search_var.get() or "").lower().strip()
        except Exception:
            return ""

    def abrir_selector(self):
        """Desplegable propio del modo STRIPS: una casilla por estadio. Cada estadio marcado es una pestaña del
        Roll Out; desmarcarlo cierra su pestaña."""
        if self._selector is not None:
            self.cerrar_selector()
            return
        if not self.estadios:
            return
        app = self.app
        sel = app.stadium_selector_global
        top = tk.Toplevel(app)
        top.withdraw()                      # v1.15: se coloca antes de mostrarse (sin parpadeo en otro monitor)
        top.overrideredirect(True)
        try:
            top.transient(app)
        except Exception:
            pass
        top.configure(bg=app.c_magenta)
        try:
            top.attributes("-topmost", True)
        except Exception:
            pass
        caja = ctk.CTkFrame(top, fg_color="#1f1f1f", corner_radius=0)
        caja.pack(fill="both", expand=True, padx=2, pady=2)
        cab = ctk.CTkFrame(caja, fg_color="transparent")
        cab.pack(fill="x", padx=8, pady=(6, 2))
        self._sel_titulo = ctk.CTkLabel(cab, text="", text_color="#DDDDDD", font=ctk.CTkFont(size=11, weight="bold"))
        self._sel_titulo.pack(side="left")
        ctk.CTkButton(cab, text="Done", width=54, height=22, fg_color=app.c_magenta, hover_color="#D1007A",
                      font=ctk.CTkFont(size=11, weight="bold"), command=self.cerrar_selector).pack(side="right")
        ctk.CTkButton(cab, text="None", width=46, height=22, fg_color="#2b2b2b", hover_color="#3a3a3a",
                      font=ctk.CTkFont(size=11), command=self._selector_ninguno).pack(side="right", padx=4)
        n = len(self.estadios)
        self._sel_lista = ctk.CTkScrollableFrame(caja, fg_color="transparent", height=min(380, 30 * n + 4),
                                                 scrollbar_button_color="#444", scrollbar_button_hover_color="#666")
        self._sel_lista.pack(fill="both", expand=True, padx=4, pady=(0, 6))
        self._selector = top
        self._pintar_selector()
        top.update_idletasks()
        # ancho: el que pidan los nombres más largos (+ contador de strips), nunca menos de 460 px a escala 1.
        # En Windows con escalado (125 %, 150 %...) los widgets de CTk crecen: se multiplica por ese factor.
        try:
            escala = ctk.ScalingTracker.get_widget_scaling(sel)
        except Exception:
            escala = 1.0
        filas = self._sel_lista.winfo_children()
        req = max([f.winfo_reqwidth() for f in filas] or [0]) + int(40 * escala)   # + scrollbar y márgenes
        ancho = int(max(sel.winfo_width(), req, 460 * escala))
        # v1.15: justo debajo del desplegable y en SU monitor (antes se recortaba con max(0, …) y el ancho del
        # monitor principal: con ARCHIE en un monitor a la izquierda, x negativa -> el panel salía en el otro).
        x, y = pp.colocar_bajo(top, sel, ancho, top.winfo_reqheight())
        debug(f"[STRIPS] selector en {x},{y} (desplegable en {sel.winfo_rootx()},{sel.winfo_rooty()})")
        top.deiconify()
        top.lift()
        self._pos_app = (app.winfo_rootx(), app.winfo_rooty())
        if not getattr(self, "_mover_instalado", False):
            app.bind("<Configure>", self._app_movida, add="+")
            self._mover_instalado = True
        top.bind("<Escape>", lambda e: self.cerrar_selector())
        if not self._clic_fuera_instalado:
            app.bind_all("<Button-1>", self._clic_fuera, add="+")
            self._clic_fuera_instalado = True

    def cerrar_selector(self):
        if self._selector is not None:
            try:
                self._selector.destroy()
            except Exception:
                pass
        self._selector = None

    def _app_movida(self, event=None):
        """Si la ventana principal se mueve con el desplegable abierto, se cierra (no se queda flotando)."""
        if self._selector is None or event is None or event.widget is not self.app:
            return
        if (self.app.winfo_rootx(), self.app.winfo_rooty()) != getattr(self, "_pos_app", None):
            self.cerrar_selector()

    def _clic_fuera(self, event):
        top = self._selector
        if top is None:
            return
        try:
            w = event.widget
            dentro = str(w).startswith(str(top)) or w is self.app.stadium_search_entry or \
                str(w).startswith(str(self.app.stadium_search_entry)) or str(w).startswith(str(self.app.stadium_selector_global))
        except Exception:
            dentro = False
        if not dentro:
            self.cerrar_selector()

    def _pintar_selector(self):
        if self._selector is None:
            return
        for w in self._sel_lista.winfo_children():
            w.destroy()
        marcados = {j.stadium for j in self.jobs if j.stadium}
        q = self._filtro()
        nombres = [n for n in self.estadios if not q or q in n.lower()]
        app = self.app
        for nombre in nombres:
            fila = ctk.CTkFrame(self._sel_lista, fg_color="transparent")
            fila.pack(fill="x")
            var = ctk.BooleanVar(value=nombre in marcados)
            ctk.CTkCheckBox(fila, text=nombre, variable=var, checkbox_width=16, checkbox_height=16,
                            font=ctk.CTkFont(size=12), text_color="#FFFFFF", fg_color=app.c_magenta,
                            hover_color="#D1007A", border_color="#888888",
                            command=lambda n=nombre, v=var: self._marcar_estadio(n, v.get())).pack(side="left",
                                                                                                    pady=3)
            ok = sum(1 for x in self.strips_de(nombre) if x["estado"] == ST_OK)
            ctk.CTkLabel(fila, text=f"{ok} strips", text_color="#8A8A8A", width=60, anchor="e",
                         font=ctk.CTkFont(size=10)).pack(side="right", padx=(12, 6))
        if not nombres:
            ctk.CTkLabel(self._sel_lista, text="No matches found", text_color="#8A8A8A").pack(pady=8)
        self._sel_titulo.configure(text=f"STADIUMS · {len(marcados)} selected")

    def _selector_ninguno(self):
        for nombre in list({j.stadium for j in self.jobs if j.stadium}):
            self._marcar_estadio(nombre, False, repintar=False)
        self._pintar_selector()

    def _marcar_estadio(self, nombre, valor, repintar=True):
        if valor:
            self.anadir_estadio(nombre)
        else:
            for i in range(len(self.jobs) - 1, -1, -1):
                if self.jobs[i].stadium == nombre:
                    self.cerrar_trabajo(i)
        if repintar:
            self._pintar_selector()

    def anadir_estadio(self, nombre):
        """Abre una pestaña para el estadio (con los ELEMENTS y la campaña de la pestaña activa) o, si ya la tiene,
        la activa."""
        if nombre not in (self.estadios or {}):
            return
        i = next((k for k, j in enumerate(self.jobs) if j.stadium == nombre), None)
        if i is not None:
            self.activar_trabajo(i)
            return
        job = self.job
        if job is None or not job.stadium:
            self.on_estadio(nombre)      # primera pestaña (o una vacía de "+ Add stadium")
            return
        self._guardar_media()
        nuevo = Trabajo(nombre, job.archivos, job.campaign)
        nuevo.medidas = job.medidas
        nuevo.firma = job.firma
        self.jobs.append(nuevo)
        self.activar_trabajo(len(self.jobs) - 1)
        self._cargar_pendientes()

    def strips_de(self, stadium):
        return (self.estadios or {}).get(stadium, [])

    def spec(self, sid):
        est = sid.split("::", 1)[0]
        return next((s for s in self.strips_de(est) if s["id"] == sid), None)

    # ================================================================ trabajos (Roll Out)
    @property
    def job(self):
        return self.jobs[self.ij] if 0 <= self.ij < len(self.jobs) else None

    def on_estadio(self, nombre):
        if nombre not in (self.estadios or {}):
            return
        app = self.app
        app._quitar_candado_media()
        if app.stadium_search_var.get():
            app.stadium_search_var.set("")
        app.stadium_selector_global.configure(fg_color="#2b2b2b", button_color="#1a1a1a")
        job = self.job
        if job is None:
            job = Trabajo(nombre, app.archivos_cargados, app.output_filename_var.get().strip())
            self.jobs.append(job)
            self.ij = 0
        elif job.stadium != nombre:
            self._historia(job)
            job.stadium = nombre
            job.layouts = {}
        app.stadium_selector_global.set(nombre)
        self._recalcular(job)
        self._pintar_tabs()
        self._pintar_lista()
        self.pintar()

    def nuevo_trabajo(self):
        """+ Add: copia del trabajo activo (mismo estadio y ELEMENTS). Después se cambia el estadio (una campaña ->
        varios estadios) o se carga otra campaña (un estadio -> varias campañas)."""
        job = self.job
        if job is None:
            return
        self._guardar_media()
        nuevo = Trabajo(job.stadium, job.archivos, job.campaign)
        nuevo.medidas = job.medidas
        nuevo.layouts = copy.deepcopy(job.layouts)
        nuevo.firma = job.firma
        self.jobs.append(nuevo)
        self.activar_trabajo(len(self.jobs) - 1)
        self.aviso("New tab: pick the stadium for it in the stadium selector.", "#DDDDDD")

    def cerrar_trabajo(self, i):
        if not (0 <= i < len(self.jobs)):
            return
        del self.jobs[i]
        if not self.jobs:
            self.ij = -1
            self._pintar_tabs()
            self._pintar_lista()
            self.pintar()
            self._aplicar_estadios()
            return
        self.activar_trabajo(min(i, len(self.jobs) - 1) if i <= self.ij else self.ij)

    def activar_trabajo(self, i):
        self.parar()
        self._guardar_media()
        self.ij = i
        self._restaurar_trabajo()

    def _restaurar_trabajo(self):
        """Pone en MEDIA ASSETS y en el selector lo del trabajo activo."""
        job = self.job
        app = self.app
        if job is not None:
            self._poner_archivos(job.archivos)
            self._suspender_traza = True
            try:
                app.output_filename_var.set(job.campaign)
            finally:
                self._suspender_traza = False
            if self.estadios is not None and job.stadium in self.estadios:
                app.stadium_selector_global.set(job.stadium)
                app._quitar_candado_media()
            self._recalcular(job)
        self._pintar_tabs()
        self._pintar_lista()
        self.pintar()

    def _poner_archivos(self, archivos):
        """Carga unos ELEMENTS en las zonas de FILES (etiquetas incluidas) sin disparar recálculos."""
        app = self.app
        a = copy.deepcopy(archivos or {})
        anims = [x for x in (a.get("anim_zones") or []) if x]
        app.archivos_cargados = {
            "background": a.get("background"), "center_board": a.get("center_board"),
            "static_logo": a.get("static_logo"), "anim_zone": anims[0] if anims else None,
            "anim_zones": list(anims) or [None],
            "background_small": a.get("background_small"),   # v1.19
        }
        for key in ("background", "center_board", "static_logo", "background_small"):
            ruta = app.archivos_cargados[key]
            lbl = app.drop_labels.get(key)
            if lbl is None:
                continue
            if ruta:
                lbl.configure(text=f"Loaded:\n{os.path.basename(ruta)}", text_color="#2CC985")
            else:
                lbl.configure(text="Drop file here", text_color="gray")
        app.refresh_anim_zones_ui()

    def _guardar_media(self):
        job = self.job
        if job is not None and self.activo:
            job.archivos = copy.deepcopy(self.app.archivos_cargados)

    def on_media_change(self):
        """Lo llama app.trigger_update en modo STRIPS: cambiaron los ELEMENTS del trabajo activo."""
        if self._timer_media:
            try:
                self.app.after_cancel(self._timer_media)
            except Exception:
                pass
        self._timer_media = self.app.after(250, self._media_cambiada)

    def campana_cargada(self, code):
        """CAMPAIGNS: se ha abierto una campaña (sus ELEMENTS ya están en MEDIA ASSETS)."""
        job = self.job
        if job is not None:
            job.campaign = code
        self._media_cambiada()

    def _media_cambiada(self):
        self._timer_media = None
        job = self.job
        if job is None:
            if not self.app.estadio_elegido:
                return
            return
        antes, camp_antes = job.archivos, job.campaign
        job.archivos = copy.deepcopy(self.app.archivos_cargados)
        nueva = self.app.output_filename_var.get().strip()
        if nueva:
            job.campaign = nueva
        self._propagar(job, antes, camp_antes)
        self._recalcular(job)
        self._pintar_tabs()
        self._cargar_pendientes()
        if (antes or {}).get("background_small") != job.archivos.get("background_small"):
            self._pintar_lista()   # v1.19: el BG SMALL no cambia los layouts, solo el fondo y el chip
            self.pintar()

    # ---------------------------------------------------------------- resto de pestañas
    @staticmethod
    def _tiene_elements(archivos):
        _, logo, anims = _firma_archivos(archivos or {})
        return bool(logo or anims)

    def _propagar(self, job, antes, camp_antes):
        """Los ELEMENTS / la campaña de la pestaña activa pasan a las pestañas que iban con ella (los mismos
        ELEMENTS que tenía antes) y a las que aún no tienen ninguno. Una pestaña con otra campaña distinta no se
        toca."""
        firma_antes = _firma_archivos(antes or {})
        for j in self.jobs:
            if j is job:
                continue
            if not self._tiene_elements(j.archivos) or _firma_archivos(j.archivos) == firma_antes:
                j.archivos = copy.deepcopy(job.archivos)
                j.campaign = job.campaign

    def _pendiente(self, j):
        if not j.stadium or not self._tiene_elements(j.archivos):
            return False
        firma = _firma_archivos(j.archivos) + (self._logo_under(j.archivos),)
        if j.medidas is None or j.firma != firma:
            return True
        return any(s["estado"] == ST_OK and s["id"] not in j.layouts for s in self.strips_de(j.stadium))

    def _cargar_pendientes(self):
        """Prepara las pestañas que no son la activa de una en una, de izquierda a derecha (sin bloquear)."""
        if self._timer_carga is None and self.activo:
            self._timer_carga = self.app.after(40, self._cargar_siguiente)

    def _cargar_siguiente(self):
        self._timer_carga = None
        if not self.activo:
            return
        activo = self.job
        for j in self.jobs:
            if j is activo or not self._pendiente(j):
                continue
            firma = _firma_archivos(j.archivos) + (self._logo_under(j.archivos),)
            if activo is not None and activo.firma == firma and activo.medidas is not None:
                # mismos ELEMENTS que la activa: se reutilizan sus medidas, solo se calculan los layouts
                if j.firma != firma:
                    j.layouts = {}
                j.firma, j.medidas = firma, activo.medidas
                self._completar_layouts(j)
                self._pintar_tabs()
                self._cargar_pendientes()          # la siguiente, en otra vuelta del bucle de la ventana
            elif activo is not None and activo.firma == firma:
                return                             # la activa aún está leyendo sus ELEMENTS: se sigue al acabar
            else:
                self._recalcular(j)                # otros ELEMENTS: se leen en segundo plano y se sigue al acabar
            return

    def _on_campana_escrita(self, *a):
        if self._suspender_traza or not self.activo:
            return
        job = self.job
        if job is not None:
            antes = job.campaign
            job.campaign = self.app.output_filename_var.get().strip()
            # las pestañas con los mismos ELEMENTS y la misma campaña siguen a la activa
            f = _firma_archivos(job.archivos or {})
            for j in self.jobs:
                if j is not job and j.campaign == antes and _firma_archivos(j.archivos or {}) == f:
                    j.campaign = job.campaign
            self._pintar_tabs()

    # ================================================================ layouts
    def _recalcular(self, job, forzar=False):
        """Lee las medidas de los ELEMENTS (en segundo plano) y calcula el layout sugerido de los strips que aún
        no lo tienen. Si cambiaron los ELEMENTS se rehacen todos."""
        firma = _firma_archivos(job.archivos) + (self._logo_under(job.archivos),)
        if firma != job.firma or forzar:
            if job.firma is not None and job.layouts:
                self._historia(job)
            job.layouts = {}
        if firma == job.firma and job.medidas is not None:
            self._completar_layouts(job)
            return
        job.firma = firma
        bg, logo, anims, under = firma
        if not logo and not anims:
            job.medidas = None
            self.pintar()
            return
        self.aviso("Reading ELEMENTS…", "#DDDDDD")

        def leer():
            try:
                dl = FRAME_CACHE.dimensions(logo) if logo else None
                da = [FRAME_CACHE.dimensions(a) for a in anims]
                med = sm.Medidas(dl, da, under=under)
            except Exception as e:
                log_error(f"Strips: no se pudieron leer los ELEMENTS: {e}")
                med = None
            self.app.after(0, lambda: self._medidas_listas(job, firma, med))

        threading.Thread(target=leer, daemon=True, name="strips-medidas").start()

    def _medidas_listas(self, job, firma, med):
        if job.firma != firma:
            return
        if med is not None:
            med.sin_logos = job.sin_logos   # v1.14
        job.medidas = med
        pendientes = getattr(job, "layouts_importados", None)
        if med is not None and pendientes:   # v1.15: layouts de un JSON de STRIPS importado, tal cual
            job.layouts.update(copy.deepcopy(pendientes))
            job.layouts_importados = None
        self.aviso("" if med else "Couldn't read the ELEMENTS (check the files).", C_RED if not med else None)
        self._completar_layouts(job)
        if getattr(job, "exportar_al_leer", False):   # v1.19: 💾 JSON pulsado mientras se leían los ELEMENTS
            job.exportar_al_leer = False
            if job is self.job:
                self.app.after(0, self.exportar_json) if med is not None else self._fallo_json(
                    "Couldn't read the ELEMENTS, so the JSON can't be exported.\n\nCheck that the files open "
                    "(a file still copying to the NAS can't be read yet) and press 💾 JSON again.")
        if job is self.job:
            self._pintar_lista()
            self.pintar()
        self._pintar_tabs()
        self._cargar_pendientes()

    def _completar_layouts(self, job):
        if job.medidas is None:
            return
        for s in self.strips_de(job.stadium):
            if s["estado"] != ST_OK or s["id"] in job.layouts:
                continue
            try:
                items = sm.sugerido(int(s["width"]), int(s["height"]), job.medidas, **self._tile_kw(job, s))
            except Exception as e:
                log_error(f"Strips: layout de {s['label']}: {e}")
                items = []
            job.layouts[s["id"]] = {"items": items, "bg_frozen": False, "custom": False}

    # ---------------------------------------------------------------- v1.14: casillas del trabajo
    def _encima(self, job):
        """Logo under over Anim Zones: solo cuenta con LOGO UNDER."""
        return bool(job and job.logo_encima and self._logo_under(job.archivos))

    def _sync_casillas(self):
        """Las casillas enseñan lo del trabajo activo; "Logo under over Anim Zones" solo se puede marcar con LOGO
        UNDER (sin él se desmarca)."""
        job = self.job
        under = bool(job and self._logo_under(job.archivos))
        if job and not under:
            job.logo_encima = False
        self.sin_logos_var.set(bool(job and job.sin_logos))
        self.logo_encima_var.set(bool(job and job.logo_encima))
        self.chk_sin_logos.configure(state="normal" if job else "disabled")
        self.chk_logo_encima.configure(state="normal" if under else "disabled")

    def on_sin_logos(self):
        job = self.job
        if not job:
            self.sin_logos_var.set(False)
            return
        job.sin_logos = bool(self.sin_logos_var.get())
        if job.medidas is not None:
            if job.layouts:
                self._historia(job)
            job.medidas.sin_logos = job.sin_logos
            job.layouts = {}
            self._completar_layouts(job)
        self.aviso("No logos between anim zones: ANIMs fill every strip, equally spaced." if job.sin_logos
                   else "Standard layouts restored.", "#DDDDDD")
        self._pintar_lista()
        self.pintar()

    def on_logo_encima(self):
        job = self.job
        if not job or not self._logo_under(job.archivos):
            self.logo_encima_var.set(False)
            return
        job.logo_encima = bool(self.logo_encima_var.get())
        self.pintar()

    def _tile_kw(self, job, s):
        """v1.18: TILE (columna Tile = Y) y ANIM de partida para el motor. Si en un strip TILE no caben A / B
        alternadas, cada pantalla TILE del estadio usa una ANIM: A, B, A... en el orden del sheet."""
        if not s.get("tile"):
            return {"tile": False, "src0": 0}
        tiles = [x["id"] for x in self.strips_de(job.stadium) if x.get("tile") and x["estado"] == ST_OK]
        idx = tiles.index(s["id"]) if s["id"] in tiles else 0
        return {"tile": True, "src0": idx}

    def geo(self, job, s):
        lay = job.layouts.get(s["id"])
        if not lay or job.medidas is None:
            return None
        return sm.geometria(int(s["width"]), int(s["height"]), lay["items"], job.medidas)

    def auto_distribuir(self):
        job = self.job
        if not job:
            return self.aviso("Select a stadium first.", C_RED)
        if job.medidas is None:
            return self.aviso("Load the ELEMENTS (LOGO / ANIM) first.", C_RED)
        self._historia(job)
        job.layouts = {}
        self._completar_layouts(job)
        self.aviso("Suggested layouts applied to every strip.", "#DDDDDD")
        self._pintar_lista()
        self.pintar()

    def reset(self):
        self.auto_distribuir()

    def layout_sugerido(self):
        job, s = self.job, self._strip_editor()
        if not job or not s or job.medidas is None:
            return
        self._historia(job)
        job.layouts[s["id"]] = {"items": sm.sugerido(int(s["width"]), int(s["height"]), job.medidas,
                                                     **self._tile_kw(job, s)),
                                "bg_frozen": job.layouts.get(s["id"], {}).get("bg_frozen", False), "custom": False,
                                "bg_small": job.layouts.get(s["id"], {}).get("bg_small")}   # v1.19
        self.aviso("")
        self.pintar()

    def _elegir_layout(self, texto):
        job, s = self.job, self._strip_editor()
        if not job or not s or job.medidas is None:
            return
        for etiqueta, items in getattr(self, "_cands", []):
            if etiqueta == texto:
                self._historia(job)
                lay = job.layouts.setdefault(s["id"], {"bg_frozen": False})
                lay["items"] = copy.deepcopy(items)
                lay["custom"] = False
                self.aviso("")
                self.pintar()
                return

    # ---------------------------------------------------------------- historia (UNDO / REDO)
    def _historia(self, job):
        job.undo.append(copy.deepcopy((job.stadium, job.layouts)))
        del job.undo[:-MAX_HISTORIA]
        job.redo.clear()
        self._botones_historia()

    def deshacer(self):
        job = self.job
        if job and job.undo:
            job.redo.append(copy.deepcopy((job.stadium, job.layouts)))
            job.stadium, job.layouts = job.undo.pop()
            self._tras_historia(job)

    def rehacer(self):
        job = self.job
        if job and job.redo:
            job.undo.append(copy.deepcopy((job.stadium, job.layouts)))
            job.stadium, job.layouts = job.redo.pop()
            self._tras_historia(job)

    def _tras_historia(self, job):
        self.app.stadium_selector_global.set(job.stadium)
        self._completar_layouts(job)
        self._botones_historia()
        self._pintar_tabs()
        self._pintar_lista()
        self.pintar()

    def _botones_historia(self):
        job = self.job
        self.app.btn_undo.configure(state="normal" if job and job.undo else "disabled")
        self.app.btn_redo.configure(state="normal" if job and job.redo else "disabled")

    # ================================================================ edición (botón derecho)
    def _editar(self, s, fn, *args):
        job = self.job
        lay = job.layouts.get(s["id"])
        try:
            nuevo = fn(int(s["width"]), int(s["height"]), lay["items"], *args, job.medidas, s["label"],
                       tile=bool(s.get("tile")))
        except sm.StripsError as e:
            self.aviso(f"⚠ {e}", C_YELLOW)
            return
        self._historia(job)
        lay["items"] = nuevo
        lay["custom"] = True
        self.aviso("")
        self._pintar_lista()
        self.pintar()

    def _congelar(self, s, i):
        job = self.job
        self._historia(job)
        lay = job.layouts[s["id"]]
        lay["items"] = sm.congelar(lay["items"], i)
        lay["custom"] = True
        self.pintar()

    def _congelar_bg(self, s):
        job = self.job
        self._historia(job)
        lay = job.layouts[s["id"]]
        lay["bg_frozen"] = not lay.get("bg_frozen", False)
        self.pintar()

    def usa_bg_small(self, job, s, lay=None):
        """v1.19: ¿el strip s usa el BG SMALL? (automático o elegido a mano en su layout)."""
        lay = lay if lay is not None else (job.layouts.get(s["id"]) or {}) if job else {}
        return bool(job) and sm.usa_bg_small(s, job.medidas, job.archivos, lay.get("bg_small"))

    def _archivos_strip(self, job_medidas, archivos, s, lay):
        """v1.19: los ELEMENTS que pinta el strip (con BG SMALL, como fondo)."""
        return sm.archivos_strip(s, job_medidas, archivos, (lay or {}).get("bg_small"))

    def _toggle_bg_small(self, s):
        """v1.19: USE BG SMALL. Invierte lo que se ve ahora (sea automático o manual) y lo deja fijado a mano."""
        job = self.job
        if not job or not job.archivos.get(sm.BG_SMALL):
            return
        self._historia(job)
        lay = job.layouts[s["id"]]
        lay["bg_small"] = not self.usa_bg_small(job, s, lay)
        self._pintar_lista()
        self.pintar()

    def _item_bg_small(self, m, s, lay):
        """v1.19: entrada USE BG SMALL del menú (deshabilitada si la campaña no tiene BG SMALL)."""
        job = self.job
        hay = bool(job and job.archivos.get(sm.BG_SMALL))
        activo = hay and self.usa_bg_small(job, s, lay)
        modo = "" if not hay else (" (auto)" if lay.get("bg_small") is None else " (manual)")
        m.add_command(label=("✓ " if activo else "") + "▭  USE BG SMALL" + modo
                            + ("" if hay else "  ·  no BG SMALL file"),
                      command=lambda: self._toggle_bg_small(s), state="normal" if hay else "disabled")

    def _menu(self, event, s, x_strip):
        job = self.job
        if not job or not s or s["id"] not in job.layouts or job.medidas is None:
            return
        self._activar_strip(s)
        geo = self.geo(job, s)
        lay = job.layouts[s["id"]]
        i = sm.indice_en(geo, x_strip)
        m = tk.Menu(self.app, tearoff=0)
        anims = [a for a in (job.archivos.get("anim_zones") or []) if a]
        if sm.es_under(lay["items"]):
            # LOGO UNDER: el reparto se cambia en el selector de Layout (logos entre ANIMs); aquí solo FREEZE
            if i is not None:
                it = lay["items"][i]
                nombre = "LOGO" if it["tipo"] == sm.LOGO else f"ANIM {chr(65 + it.get('src', 0) % 26)}"
                m.add_command(label=f"{nombre} · LOGO UNDER", state="disabled")
                m.add_separator()
                if it["tipo"] == sm.ANIM:
                    m.add_command(label=("✓ " if it.get("frozen") else "") + "❄  Freeze frame 0",
                                  command=lambda: self._congelar(s, i))
            m.add_command(label=("✓ " if lay.get("bg_frozen") else "") + "❄  Freeze BG frame 0",
                          command=lambda: self._congelar_bg(s))
            self._item_bg_small(m, s, lay)   # v1.19
            m.add_command(label="Logos between ANIMs: use the Layout menu", state="disabled")
        elif i is not None:
            it = lay["items"][i]
            nombre = "LOGO" if it["tipo"] == sm.LOGO else f"ANIM {chr(65 + it.get('src', 0) % 26)}"
            m.add_command(label=f"{nombre}", state="disabled")
            m.add_separator()
            m.add_command(label="🗑  Delete", command=lambda: self._editar(s, sm.borrar, i))
            m.add_command(label="⧉  Duplicate", command=lambda: self._editar(s, sm.duplicar, i))
            m.add_command(label=("✓ " if it.get("frozen") else "") + "❄  Freeze frame 0",
                          command=lambda: self._congelar(s, i))
            m.add_separator()
            m.add_command(label="＋  Add LOGO after", command=lambda: self._editar(s, self._add_logo, i))
            m.add_command(label="＋  Add ANIM after", command=lambda: self._editar(s, self._add_anim, i))
            sub = tk.Menu(m, tearoff=0)
            if it["tipo"] == sm.ANIM:
                sub.add_command(label="LOGO", command=lambda: self._editar(s, self._repl, i, sm.LOGO, 0))
            for k, a in enumerate(anims):
                if it["tipo"] == sm.ANIM and it.get("src", 0) == k:
                    continue
                sub.add_command(label=f"ANIM {chr(65 + k)} · {os.path.basename(a)}",
                                command=lambda k=k: self._editar(s, self._repl, i, sm.ANIM, k))
            m.add_cascade(label="⇄  Replace with", menu=sub)
        else:
            pos = sm.insercion_en(geo, x_strip)
            m.add_command(label="BACKGROUND", state="disabled")
            m.add_separator()
            m.add_command(label=("✓ " if lay.get("bg_frozen") else "") + "❄  Freeze BG frame 0",
                          command=lambda: self._congelar_bg(s))
            self._item_bg_small(m, s, lay)   # v1.19
            m.add_separator()
            m.add_command(label="＋  Add LOGO here", command=lambda: self._editar(s, self._add_logo, pos))
            m.add_command(label="＋  Add ANIM here", command=lambda: self._editar(s, self._add_anim, pos))
        m.add_separator()
        m.add_command(label="↺  Suggested layout", command=self.layout_sugerido)
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    @staticmethod
    def _add_logo(w, h, items, i, medidas, label, tile=False):
        return sm.anadir(w, h, items, i, sm.LOGO, medidas, label, tile=tile)

    @staticmethod
    def _add_anim(w, h, items, i, medidas, label, tile=False):
        return sm.anadir(w, h, items, i, sm.ANIM, medidas, label, tile=tile)

    @staticmethod
    def _repl(w, h, items, i, tipo, src, medidas, label, tile=False):
        return sm.reemplazar(w, h, items, i, tipo, medidas, label, src=src, tile=tile)

    def _fila_en(self, event):
        y = self.canvas.canvasy(event.y)
        x = self.canvas.canvasx(event.x)
        for y0, y1, s, esc, x0 in self._filas:
            if y0 <= y <= y1:
                return s, (x - x0) / esc if esc else None
        return None, None

    def _clic_general(self, event):
        s, _ = self._fila_en(event)
        if s and s["estado"] == ST_OK:
            self._activar_strip(s)
            self.pintar()

    def _menu_general(self, event):
        s, x = self._fila_en(event)
        if s and s["estado"] == ST_OK and x is not None:
            self._menu(event, s, x)

    def _activar_strip(self, s):
        job = self.job
        if job:
            self.strip_activo[job.uid] = s["id"]

    def _strip_editor(self):
        job = self.job
        if not job:
            return None
        sel = self._seleccionados(job)
        sid = self.strip_activo.get(job.uid)
        s = next((x for x in sel if x["id"] == sid), None)
        if s is None and sel:
            s = sel[0]
            self.strip_activo[job.uid] = s["id"]
        return s

    # ================================================================ panel de checkboxes
    def _seleccionados(self, job):
        sel = self.seleccion.get(job.stadium, set())
        return [s for s in self.strips_de(job.stadium) if s["estado"] == ST_OK and s["id"] in sel]

    def _marcar(self, s, valor):
        job = self.job
        if not job:
            return
        sel = self.seleccion.setdefault(job.stadium, set())
        (sel.add if valor else sel.discard)(s["id"])
        self._cabecera_lista()
        self.pintar(retardo=120)
        self._pintar_tabs()

    def _marcar_todos(self, valor, grupo=None):
        job = self.job
        if not job:
            return
        sel = self.seleccion.setdefault(job.stadium, set())
        for s in self.strips_de(job.stadium):
            if s["estado"] == ST_OK and (grupo is None or s["group"] == grupo):
                (sel.add if valor else sel.discard)(s["id"])
        self._pintar_lista()
        self.pintar()
        self._pintar_tabs()

    def _cabecera_lista(self):
        job = self.job
        if not job or not job.stadium:
            self.lbl_lista.configure(text="STRIPS · select a stadium")
            return
        todos = self.strips_de(job.stadium)
        n = len(self._seleccionados(job))
        self.lbl_lista.configure(text=f"STRIPS · {job.stadium.upper()}   {n} / {len(todos)} selected")

    def _pintar_lista(self):
        for w in self.scroll.winfo_children():
            w.destroy()
        self._cabecera_lista()
        job = self.job
        if self.estadios is None:
            ctk.CTkLabel(self.scroll, text="Loading strips from the sheet…", text_color="gray").pack(pady=10)
            return
        if not job or not job.stadium:
            ctk.CTkLabel(self.scroll, text="Select a stadium in the selector above.", text_color="gray").pack(pady=10)
            return
        app = self.app
        q = self.filtro.get().lower().strip()
        sel = self.seleccion.setdefault(job.stadium, set())
        strips = [s for s in self.strips_de(job.stadium)
                  if not q or q in s["display"].lower() or q in (s["code"] or "").lower()]
        grupo_actual = None
        f_peq = ctk.CTkFont(size=11)
        for s in strips:
            if s["group"] != grupo_actual:
                grupo_actual = s["group"]
                if grupo_actual:
                    g = ctk.CTkFrame(self.scroll, fg_color=app.c_light_grey, corner_radius=4, height=22)
                    g.pack(fill="x", pady=(4, 1))
                    ctk.CTkLabel(g, text=grupo_actual, font=ctk.CTkFont(size=11, weight="bold"),
                                 text_color=app.c_text_dark).pack(side="left", padx=6)
                    for txt, val in (("none", False), ("all", True)):
                        ctk.CTkButton(g, text=txt, width=30, height=16, fg_color="transparent", hover_color="#E0E0E0",
                                      text_color=app.c_text_muted, font=ctk.CTkFont(size=10),
                                      command=lambda gr=grupo_actual, v=val: self._marcar_todos(v, gr)
                                      ).pack(side="right", padx=1)
            fila = ctk.CTkFrame(self.scroll, fg_color="transparent", height=22)
            fila.pack(fill="x", padx=(14 if s["group"] else 0, 0))
            ok = s["estado"] == ST_OK
            texto = _texto_fila(s)
            color = app.c_text_dark
            if s["estado"] == ST_MISSING:
                texto += f"  (missing: {', '.join(s['faltan'])})"
                color = C_GREY_TXT
            elif s["estado"] == ST_TOO_TALL:
                color = "#C0392B"
            var = tk.BooleanVar(value=ok and s["id"] in sel)
            cb = ctk.CTkCheckBox(fila, text=texto, variable=var, font=f_peq, text_color=color,
                                 text_color_disabled=color, checkbox_width=15, checkbox_height=15,
                                 fg_color=app.c_magenta, hover_color="#D1007A", border_width=2,
                                 state="normal" if ok else "disabled",
                                 command=lambda s=s, v=var: self._marcar(s, v.get()))
            cb.pack(side="left")
            dims = f"{s['width'] or '?'}×{s['height'] or '?'}"
            ctk.CTkLabel(fila, text=dims, font=ctk.CTkFont(family="Consolas", size=10),
                         text_color=color if not ok else app.c_text_muted).pack(side="right", padx=(4, 6))
            if ok and s.get("yuv444"):
                ctk.CTkLabel(fila, text="4:4:4 → rename .mp4", font=ctk.CTkFont(size=9, weight="bold"),
                             text_color="white", fg_color="#2F80ED", corner_radius=6, height=16
                             ).pack(side="right", padx=2)
            if ok and job and s["id"] in job.layouts and self.usa_bg_small(job, s):   # v1.19
                ctk.CTkLabel(fila, text="BG SMALL", font=ctk.CTkFont(size=9, weight="bold"), text_color="white",
                             fg_color="#6C5CE7", corner_radius=6, height=16).pack(side="right", padx=2)
            if s.get("tile"):   # v1.18: se repite contigua por el estadio
                ctk.CTkLabel(fila, text="TILE", font=ctk.CTkFont(size=9, weight="bold"), text_color="white",
                             fg_color="#2F80ED", corner_radius=6, height=16).pack(side="right", padx=2)
            chip = None
            if s["estado"] == ST_TOO_TALL:
                chip = ("HEIGHT > 288", "#C0392B")
            elif ok:
                geo = self.geo(job, s)
                if geo and geo["fit"]:
                    chip = ("REVIEW", "#E0A400")
                elif s.get("tile") and _gap_justo(geo, int(s["height"])):
                    chip = ("TIGHT GAP", "#E0A400")
            if chip:
                ctk.CTkLabel(fila, text=chip[0], font=ctk.CTkFont(size=9, weight="bold"), text_color="white",
                             fg_color=chip[1], corner_radius=6, height=16).pack(side="right", padx=2)

    # ================================================================ pestañas de trabajos
    def _pintar_tabs(self):
        """Pestañas del Roll Out: solo el estadio (la campaña va en el campo Campaign). Fluyen en varias filas:
        al llegar al margen derecho se abre una fila nueva debajo."""
        for w in self.tabs_bar.winfo_children():
            w.destroy()
        app = self.app
        ancho = self.tabs_bar.winfo_width()
        self._tabs_w = ancho

        def etiqueta(p):
            return ctk.CTkLabel(p, text="ROLL OUT", text_color="gray", font=ctk.CTkFont(size=11))

        def pestana(i, job):
            def crear(p):
                on = i == self.ij
                n = len(self._seleccionados(job)) if job.stadium else 0
                f = ctk.CTkFrame(p, fg_color=app.c_magenta if on else "#E4E4EA", corner_radius=6)
                col = app.c_white if on else app.c_text_dark
                ctk.CTkButton(f, text=f"{job.stadium or '(no stadium)'} ({n})", height=22, fg_color="transparent",
                              hover_color="#D1007A" if on else "#D6D6DE", text_color=col,
                              font=ctk.CTkFont(size=11, weight="bold"), width=40,
                              command=lambda: self.activar_trabajo(i)).pack(side="left")
                ctk.CTkButton(f, text="✕", width=18, height=22, fg_color="transparent",
                              hover_color="#D1007A" if on else "#D6D6DE", text_color=col, font=ctk.CTkFont(size=11),
                              command=lambda: self.cerrar_trabajo(i)).pack(side="left")
                return f
            return crear

        def boton_add(p):
            return ctk.CTkButton(p, text="+ Add stadium", height=22, width=60, fg_color="transparent",
                                 hover_color="#E4E4EA", text_color=app.c_magenta,
                                 font=ctk.CTkFont(size=11, weight="bold"), command=self.nuevo_trabajo,
                                 state="normal" if self.job else "disabled")

        piezas = [(etiqueta, (4, 6))] + [(pestana(i, j), 2) for i, j in enumerate(self.jobs)] + [(boton_add, 6)]
        fila = None
        for crear, padx in piezas:
            if fila is None:
                fila = ctk.CTkFrame(self.tabs_bar, fg_color="transparent")
                fila.pack(fill="x", anchor="w", pady=(0, 2))
            w = crear(fila)
            w.pack(side="left", padx=padx)
            if ancho > 50 and len(fila.winfo_children()) > 1:
                fila.update_idletasks()
                if fila.winfo_reqwidth() > ancho:      # no cabe: a la fila siguiente
                    w.destroy()
                    fila = ctk.CTkFrame(self.tabs_bar, fg_color="transparent")
                    fila.pack(fill="x", anchor="w", pady=(0, 2))
                    crear(fila).pack(side="left", padx=padx)
        total = sum(len(self._seleccionados(j)) for j in self.jobs if j.stadium)
        self.btn_cola_todo.configure(text=f"Add ALL to Queue · {len(self.jobs)} jobs · {total} strips"
                                     if self.jobs else "Add ALL to Queue")
        job = self.job
        self.btn_cola_job.configure(text=f"Add active job to Queue ({len(self._seleccionados(job))})"
                                    if job and job.stadium else "Add active job to Queue")
        self._botones_historia()

    def _tabs_resize(self, e):
        if self.activo and abs(e.width - self._tabs_w) > 4:
            self._tabs_w = e.width
            if getattr(self, "_tabs_timer", None):
                try:
                    self.app.after_cancel(self._tabs_timer)
                except Exception:
                    pass
            self._tabs_timer = self.app.after(120, self._pintar_tabs_solo)

    def _pintar_tabs_solo(self):
        self._tabs_timer = None
        self._pintar_tabs()

    # ================================================================ preview
    def aviso(self, texto, color=None):
        self.lbl_aviso.configure(text=texto or "", text_color=color or C_YELLOW)

    def pintar(self, retardo=0):
        if not self.activo:
            return
        if self._timer_pintar:
            try:
                self.app.after_cancel(self._timer_pintar)
            except Exception:
                pass
        self._timer_pintar = self.app.after(retardo, self._pintar)

    def _pintar(self):
        self._timer_pintar = None
        job = self.job
        self._sync_casillas()   # v1.14
        self._gen += 1
        gen = self._gen
        self.lbl_titulo.configure(text=_recortar(f"STRIPS PREVIEW · {job.titulo().upper()}", 48)
                                  if job and job.stadium else "STRIPS PREVIEW")
        cw = max(300, self.canvas.winfo_width())
        if not job or not job.stadium:
            self._vacio("Select a stadium (and load a campaign or ELEMENTS) to see its strips.")
            return
        if job.medidas is None:
            self._vacio("Load the ELEMENTS (LOGO / ANIM / BG) in MEDIA ASSETS or open a campaign.")
            return
        s_ed = self._strip_editor()
        # selector de layouts del strip activo
        if s_ed:
            W, H = int(s_ed["width"]), int(s_ed["height"])
            self._cands = sm.candidatos(W, H, job.medidas, **self._tile_kw(job, s_ed))
            lay = job.layouts.get(s_ed["id"]) or {}
            actual = sm.etiqueta(lay.get("items") or [], bool(s_ed.get("tile")))
            valores = [c[0] for c in self._cands]
            if lay.get("custom"):
                actual = f"Custom · {actual}"
                valores = [actual] + valores
            self.menu_layout.configure(values=valores)
            self.layout_var.set(actual)
            geo = self.geo(job, s_ed)
            gap = f"gap {geo['gap']:.0f} px · margins {geo['gap'] / 2:.0f} px" if geo else ""
            if s_ed.get("tile"):   # v1.18
                gap = "⇆ TILE · " + gap + (" · ⚠ TIGHT GAP" if _gap_justo(geo, H) else "")
            self.lbl_layout.configure(text=f"Layout · {_recortar(s_ed.get('code') or s_ed['label'], 12)}:")
            r = self._remap(s_ed)   # v1.16
            remap = f"     {'⚠ REVIEW · ' if r['review'] else ''}{r['resumen']}" if r and r.get("resumen") else ""
            self.lbl_editor.configure(text=f"Selected: {s_ed['display']} · {W}×{H} · {s_ed['duration']} s · "
                                           f"{s_ed['fps']} fps · {s_ed['codec_desc']}     {gap}{remap}")
        else:
            self.lbl_editor.configure(text="No strips selected for this stadium.")
            self.menu_layout.configure(values=[""])
            self.layout_var.set("")
        filas = [s for s in self.strips_de(job.stadium) if s["estado"] in (ST_OK, ST_TOO_TALL)
                 and (s["estado"] == ST_TOO_TALL or s["id"] in self.seleccion.get(job.stadium, set()))]
        self._filas_vista = filas
        self._ajustar_tiempo()
        args = (gen, copy.deepcopy(job.archivos), job.medidas, copy.deepcopy(job.layouts), filas, s_ed, cw, self.t,
                self._encima(job))
        threading.Thread(target=self._componer, args=args, daemon=True, name="strips-preview").start()

    def _vacio(self, texto):
        self.parar()
        self.canvas.delete("all")
        self._filas = []
        self._fotos = []
        self._filas_vista = []
        self.canvas.create_text(max(300, self.canvas.winfo_width()) // 2, 60, text=texto, fill="gray",
                                font=("Figtree", 11))
        self.lbl_editor.configure(text="")
        self.lbl_layout.configure(text="Layout:")
        self.menu_layout.configure(values=[""])
        self.layout_var.set("")

    # ---------------------------------------------------------------- composición (hilo aparte)
    def _componer(self, gen, archivos, medidas, layouts, filas, s_ed, cw, t=0.0, encima=False):
        try:
            # pide en paralelo los frames de cada vídeo (BG y ANIMs) para este instante
            for path in ([archivos.get("background"), archivos.get("static_logo"), archivos.get("background_small")]
                         + list(archivos.get("anim_zones") or [])):
                if path and is_video(path):
                    try:
                        FRAME_CACHE.request(path, self._t_preview(t), PREVIEW_FRAME_H)
                    except Exception:
                        pass
            res = {"filas": [], "sel": s_ed["id"] if s_ed else None}
            disp_w = max(100, cw - 2 * STRIP_X0 - 6)
            for s in filas:
                if gen != self._gen:
                    return
                W, H = int(s["width"]), int(s["height"])
                tile = bool(s.get("tile")) and s["estado"] != ST_TOO_TALL
                # v1.18: strips TILE -> tramo de la pantalla vecina a cada lado: todo el ancho libre que deje el strip
                # (hasta una vecina entera), y como mínimo VECINA_MIN
                esc = min(disp_w / float(W), 60.0 / H)
                frac = 0.0
                if tile:
                    libre = (disp_w / (W * esc) - 1.0) / 2.0
                    frac = min(VECINA_MAX, max(VECINA_MIN, libre))
                    esc = min(disp_w / (1.0 + 2 * frac) / float(W), 60.0 / H)
                if s["estado"] == ST_TOO_TALL:
                    res["filas"].append((s, None, esc, None))
                    continue
                lay = layouts.get(s["id"])
                if not lay:
                    continue
                geo = sm.geometria(W, H, lay["items"], medidas)
                dur = self._duracion(s)
                ts = (t % dur) if dur else t      # cada strip en bucle sobre su propia duración
                img = self._imagen_strip(W, H, geo, self._archivos_strip(medidas, archivos, s, lay), esc,
                                         marcas=res["sel"] == s["id"],
                                         logo_under=self._logo_under(archivos),
                                         bg_frozen=lay.get("bg_frozen"), t=ts, encima=encima, spec=s)
                pw = 0
                if tile:
                    img, pw = _con_vecinas(img, frac)
                res["filas"].append((s, img, esc, geo, lay, pw))
            self.app.after(0, lambda: self._mostrar(gen, res))
        except Exception as e:
            log_error(f"Strips preview: {e}")

    # ---------------------------------------------------------------- reproducción
    def _duracion(self, s=None):
        """Duración de un strip; sin argumento, la del más largo de la vista (la línea de tiempo es común)."""
        if s is None:
            return max([self._duracion(x) for x in getattr(self, "_filas_vista", []) if x["estado"] == ST_OK]
                       or [0.0])
        try:
            return max(0.1, float(s["duration"]))
        except (TypeError, ValueError, KeyError):
            return 0.0

    @staticmethod
    def _fmt(t):
        m, sec = divmod(max(0.0, t), 60)
        return f"{int(m):02d}:{sec:04.1f}"

    def _ajustar_tiempo(self):
        dur = self._duracion()
        if dur <= 0:
            self.t = 0.0
        elif self.t > dur:
            self.t = self.t % dur
        self.lbl_tiempo.configure(text=f"{self._fmt(self.t)} / {self._fmt(dur)}")
        self.slider.set(self.t / dur if dur else 0)

    def play_pausa(self):
        if self.playing:
            self.parar()
            return
        dur = self._duracion()
        if not dur:
            return
        if dur and self.t >= dur - 0.05:
            self.t = 0.0
        self.playing = True
        self.btn_play.configure(text="❚❚")
        self._t_last = time.monotonic()
        self._tick()

    def parar(self):
        self.playing = False
        self.btn_play.configure(text="▶")
        if self._tick_id:
            try:
                self.app.after_cancel(self._tick_id)
            except Exception:
                pass
            self._tick_id = None

    def _tick(self):
        self._tick_id = None
        if not self.playing or not self.activo:
            return
        ahora = time.monotonic()
        self.t += ahora - (self._t_last or ahora)
        self._t_last = ahora
        dur = self._duracion()
        if dur and self.t >= dur:
            if self.loop_var.get():
                self.t %= dur
            else:
                self.t = dur
                self._ajustar_tiempo()
                self.parar()
                self._pintar_rapido()
                return
        self._ajustar_tiempo()
        self._pintar_rapido()
        self._tick_id = self.app.after(40, self._tick)

    def _scrub(self, valor):
        dur = self._duracion()
        self.t = min(max(float(valor), 0.0), 1.0) * dur if dur else 0.0
        self.lbl_tiempo.configure(text=f"{self._fmt(self.t)} / {self._fmt(dur)}")
        if self.playing:
            self._t_last = time.monotonic()
        else:
            self._pintar_rapido()

    def _pintar_rapido(self):
        """Todos los strips de la vista en el instante self.t (reproducción / línea de tiempo). Si el fotograma
        anterior aún se está componiendo, este se salta."""
        job = self.job
        if self._ed_ocupado or not job or not job.stadium or job.medidas is None:
            return
        self._ed_ocupado = True
        self._gen += 1
        gen = self._gen
        args = (gen, copy.deepcopy(job.archivos), job.medidas, copy.deepcopy(job.layouts),
                list(getattr(self, "_filas_vista", [])), self._strip_editor(), max(300, self.canvas.winfo_width()),
                self.t)

        def trabajo():
            try:
                self._componer(*args)
            finally:
                self._ed_ocupado = False

        threading.Thread(target=trabajo, daemon=True, name="strips-play").start()

    def _frame(self, path, h, t=0.0, alto=None):
        """Frame de un ELEMENT (vídeo o imagen) en el instante t (en bucle) como RGBA, al alto h (aprox.).
        alto: alto de decodificación (la lupa pide más resolución que la vista general)."""
        if is_video(path) and alto:
            return FRAME_CACHE.frame(path, self._t_preview(t), height=alto)
        if is_video(path):
            # Todas las filas piden el frame al mismo alto y en pasos de 1/20 s: un solo decode por vídeo e
            # instante, que la caché reutiliza en todas las filas y en las vueltas siguientes del bucle.
            return FRAME_CACHE.frame(path, self._t_preview(t), height=PREVIEW_FRAME_H)
        return FRAME_CACHE.image(path)

    def _remap(self, s, archivos=None):
        """v1.16: versión de duración de cada ELEMENT y factor para el strip s (None si no hay versiones)."""
        try:
            if archivos is None:   # v1.19: con el fondo que usa el strip (BG o BG SMALL)
                job = self.job
                archivos = self._archivos_strip(job.medidas, job.archivos, s, job.layouts.get(s["id"])) if job else {}
            return sm.remap_strip(s, archivos)
        except Exception as e:
            debug(f"Strips duraciones: {e}")
            return None

    @staticmethod
    def _t_preview(t):
        return round(max(0.0, t) * PREVIEW_FPS) / float(PREVIEW_FPS)

    def _logo_under(self, archivos):
        """LOGO UNDER como en System Files: logo con 'LOGO UNDER' en el nombre o la casilla Logo Under activa."""
        nombre = os.path.basename((archivos or {}).get("static_logo") or "").lower()
        if "logounder" in nombre.replace(" ", "").replace("_", "").replace("-", ""):
            return True
        try:
            return bool(self.app.logo_under_var.get())
        except Exception:
            return False

    def _imagen_strip(self, W, H, geo, archivos, esc, marcas=False, bg_frozen=False, t=0.0, logo_under=False,
                      recorte=None, encima=False, spec=None):
        """Imagen del strip a escala esc. recorte=(x0, x1) en px del strip: solo ese tramo (lupa).
        spec: el strip (v1.16: versión de duración de cada ELEMENT y remap de tiempo, como en el render)."""
        vel = {}
        if spec is not None:
            try:
                r = sm.remap_strip(spec, archivos)
            except Exception as e:
                r = None
                debug(f"Strips preview duraciones: {e}")
            if r:
                archivos, vel = r["archivos"], r["velocidad"]
        rx0, rx1 = recorte if recorte else (0, W)
        off = int(round(rx0 * esc))
        w = max(2, int(round((rx1 - rx0) * esc)))
        h = max(2, int(round(H * esc)))
        alto = None
        if recorte:   # la lupa decodifica a más resolución (en pasos de 32 px para reaprovechar la caché)
            alto = min(320, max(PREVIEW_FRAME_H, int(math.ceil(h / 32.0)) * 32))
        img = Image.new("RGB", (w, h), C_STRIP)
        bg = archivos.get("background")
        if bg:
            try:
                tile = self._frame(bg, h, 0.0 if bg_frozen else t * vel.get(bg, 1.0), alto).convert("RGB")
                if archivos.get(sm.BG_FIT) == "comp":
                    # v1.19b · BG SMALL: FIT TO COMP -> una copia al ancho y alto del strip (squeeze / stretch en X).
                    # Con recorte (lupa) solo el tramo visible de la imagen.
                    full_w = max(1.0, W * esc)
                    sx0 = tile.width * off / full_w
                    sx1 = tile.width * (off + w) / full_w
                    pieza = tile.crop((int(sx0), 0, max(int(sx0) + 1, int(math.ceil(sx1))), tile.height))
                    img.paste(pieza.resize((w, h), Image.Resampling.BILINEAR), (0, 0))
                else:
                    tw = max(1, int(round(tile.width * h / float(tile.height))))
                    tile = tile.resize((tw, h), Image.Resampling.BILINEAR)
                    for x in range(-(off % tw), w, tw):
                        img.paste(tile, (x, 0))
            except Exception as e:
                debug(f"Strips preview BG: {e}")
        anims = [a for a in (archivos.get("anim_zones") or []) if a]
        logo = archivos.get("static_logo")
        draw = ImageDraw.Draw(img)
        mega = sm.es_mega(geo["elementos"])   # v1.14: No logos between anim zones -> ningún logo en el frame 0
        fijos = sm.logos_congelados_under(geo["elementos"]) if logo_under and not mega else set()
        orden = list(enumerate(geo["elementos"]))
        if encima:   # v1.14: Logo under over Anim Zones -> los logos se pintan después (encima) de las ANIMs
            orden.sort(key=lambda p: p[1]["tipo"] == sm.LOGO)
        for i_el, e in orden:
            x, ew_, y, eh = (int(round(e["x"] * esc)) - off, max(1, int(round(e["w"] * esc))),
                             int(round(e["y"] * esc)), max(1, int(round(e["h"] * esc))))
            if x + ew_ < 0 or x > w:
                continue
            path = logo if e["tipo"] == sm.LOGO else (anims[e.get("src", 0) % len(anims)] if anims else None)
            pegado = False
            if path:
                try:
                    fr = self._frame(path, eh, 0.0 if (e.get("frozen") or i_el in fijos) else t * vel.get(path, 1.0),
                                     alto).resize((ew_, eh),
                                                                                       Image.Resampling.BILINEAR)
                    img.paste(fr, (x, y), fr if fr.mode == "RGBA" else None)
                    pegado = True
                except Exception as ex:
                    debug(f"Strips preview element: {ex}")
            if not pegado:
                draw.rectangle((x, y, x + ew_ - 1, y + eh - 1), fill="#FF5FB0" if e["tipo"] == sm.LOGO else "#4A5BD6")
            if marcas:
                draw.rectangle((x, y, x + ew_ - 1, y + eh - 1), outline="#FF099A" if e["tipo"] == sm.LOGO
                               else "#6F8BFF", width=1)
        if geo.get("fit") and not recorte:
            draw.rectangle((0, 0, w - 1, h - 1), outline=C_YELLOW, width=2 if h > 8 else 1)
        return img

    # ---------------------------------------------------------------- pintado (hilo de la ventana)
    def _mostrar(self, gen, res):
        if gen != self._gen or not self.activo:
            return
        fotos = []
        c = self.canvas
        c.delete("all")
        self._filas = []
        self._zonas_lupa = []
        y = 6
        sid_ed = res.get("sel")
        for s, img, esc, geo, *resto in res["filas"]:
            W, H = int(s["width"]), int(s["height"])
            alto = max(2, int(round(H * esc)))
            x0 = STRIP_X0
            rojo = s["estado"] == ST_TOO_TALL
            sel = s["id"] == sid_ed
            col_cod = C_RED if rojo else ("#FFFFFF" if sel else C_MAGENTA)
            # rótulo arriba a la izquierda: código + nombre + medidas (+ avisos)
            y_rot = y
            # con código ("1GL"): código + nombre; sin código: solo el nombre (el label ya está dentro)
            cod = s.get("code")
            t1 = c.create_text(x0, y_rot, text=cod if cod else _recortar(s["display"], 80), anchor="nw",
                               fill=col_cod, font=("Figtree", 10, "bold"))
            extra = []
            if not rojo:
                if s.get("tile"):
                    extra.append("⇆ TILE" + (" · ⚠ TIGHT GAP" if _gap_justo(geo, H) else ""))
                if geo and geo.get("fit"):
                    extra.append("⚠ fitted to width · REVIEW")
                if resto and resto[0].get("bg_frozen"):
                    extra.append("❄ BG")
                if resto and self.usa_bg_small(self.job, s, resto[0]):   # v1.19
                    extra.append("BG SMALL" + ("" if resto[0].get("bg_small") is None else " (manual)"))
                r = self._remap(s)   # v1.16: versión de duración y factor ("ANIM A 10 s ×1.25 → 8 s")
                if r and r.get("resumen"):
                    extra.append(("⚠ REVIEW · " if r["review"] else "⏱ ") + r["resumen"])
            bx = (c.bbox(t1) or (x0, 0, x0 + 40, 0))[2] + 8
            t2 = c.create_text(bx, y_rot + 1, anchor="nw", fill="#FF7070" if rojo else "#BDBDBD",
                               font=("Figtree", 9),
                               text=(f"{_recortar(s['display'], 70)}  ·  " if cod else "·  ") + f"{W} × {H}"
                                    + (f"  ·  NOT RENDERED · height {H} > 288" if rojo else ""))
            if extra:
                bx2 = (c.bbox(t2) or (0, 0, bx + 200, 0))[2] + 10
                c.create_text(bx2, y_rot + 1, anchor="nw", fill=C_YELLOW, font=("Figtree", 9, "bold"),
                              text="   ".join(extra))
            y += ROTULO_H
            fila_h = alto
            if rojo:
                ww = min(140, int(W * esc))
                c.create_rectangle(x0, y, x0 + ww, y + alto, outline=C_RED, width=2, fill="#2a0909")
            else:
                ph = ImageTk.PhotoImage(img)
                fotos.append(ph)
                c.create_image(x0, y, image=ph, anchor="nw")
                # v1.18: strip TILE -> la imagen lleva un tramo de la vecina a cada lado (pw px); el strip va en medio
                pw = resto[1] if len(resto) > 1 else 0
                ancho = img.width - 2 * pw
                if pw:
                    for xs in (x0 + pw, x0 + pw + ancho):
                        c.create_line(xs, y - 3, xs, y + img.height + 3, fill="#6F8BFF", dash=(2, 2))
                    x0 += pw
                if resto:
                    self._zonas_lupa.append((x0, y, ancho, img.height, s, esc, geo, resto[0]))
                if sel:
                    c.create_rectangle(x0 - 3, y - 3, x0 + ancho + 2, y + img.height + 2, outline="#FFFFFF",
                                       width=2)
                congelados = [el for el in (geo or {}).get("elementos", []) if el.get("frozen")]
                for el in congelados:
                    c.create_text(x0 + int((el["x"] + el["w"] / 2.0) * esc), y + 2, text="❄", anchor="n",
                                  fill="#9FD3FF", font=("Figtree", 9, "bold"))
            self._filas.append((y_rot - ROW_GAP // 2, y + fila_h + ROW_GAP // 2, s, esc, x0))
            y += fila_h + ROW_GAP
        c.configure(scrollregion=(0, 0, max(1, c.winfo_width()), y + 6))

        self._fotos = fotos
        self._pintar_lista_chips()
        if self._lupa_pos:
            if getattr(self, "_lupa_ultima", None):
                self._lupa_dibujar(*self._lupa_ultima)   # la última al momento (sin parpadeo) ...
            self._lupa_pedir()      # ... y la del instante nuevo cuando esté lista

    # ---------------------------------------------------------------- HOVER (lupa)
    def _lupa_toggle(self):
        if not self.hover_var.get():
            self._lupa_quitar()

    def _lupa_quitar(self):
        self._lupa_pos = None
        self._lupa_ultima = None
        self.canvas.delete("lupa")
        self._lupa_foto = None

    def _lupa_zona(self, x, y):
        """Strip bajo el cursor o el más cercano (hasta LUPA_TOLERANCIA px): los strips finos se ven con 2-3 px de
        alto y costaba acertar encima."""
        mejor, d_mejor = None, None
        for z in self._zonas_lupa:
            x0, y0, w, h = z[:4]
            if not (x0 - LUPA_TOLERANCIA <= x <= x0 + w + LUPA_TOLERANCIA):
                continue
            d = 0 if y0 <= y <= y0 + h else min(abs(y - y0), abs(y - (y0 + h)))
            if d <= LUPA_TOLERANCIA and (d_mejor is None or d < d_mejor):
                mejor, d_mejor = z, d
        return mejor

    def _lupa_mover(self, event):
        if not self.hover_var.get() or not self.activo:
            return
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        if not self._lupa_zona(x, y):
            self._lupa_quitar()
            return
        self._lupa_pos = (x, y)
        self._lupa_pedir()

    def _lupa_pedir(self):
        """Compone el tramo ampliado en segundo plano; si ya hay uno en curso, se repite al acabar."""
        if self._lupa_ocupada:
            self._lupa_pend = True
            return
        job = self.job
        z = self._lupa_zona(*self._lupa_pos) if self._lupa_pos else None
        if not job or not z or job.medidas is None:
            self.canvas.delete("lupa")
            return
        x0, y0, w_img, h_img, s, esc, geo, lay = z
        W, H = int(s["width"]), int(s["height"])
        esc_z = min(1.0, LUPA_H_MAX / float(H))
        lupa_w = int(min(LUPA_W, max(200, self.canvas.winfo_width() * 0.6)))
        ancho_strip = min(W, lupa_w / esc_z)                  # px del strip que caben en la lupa
        cx = min(max(0.0, self._lupa_pos[0] - x0), w_img) / esc   # px del strip bajo el cursor
        a = int(round(min(max(0.0, cx - ancho_strip / 2.0), W - ancho_strip)))
        b = int(round(a + ancho_strip))
        args = (W, H, geo, self._archivos_strip(job.medidas, copy.deepcopy(job.archivos), s, lay), esc_z)
        kw = {"bg_frozen": lay.get("bg_frozen"), "t": self.t, "recorte": (a, b),
              "logo_under": self._logo_under(job.archivos) or sm.es_under(lay.get("items") or []),
              "encima": self._encima(job), "spec": s}
        self._lupa_ocupada = True

        def trabajo():
            img = None
            try:
                dur = self._duracion(s)
                kw["t"] = (kw["t"] % dur) if dur else kw["t"]
                img = self._imagen_strip(*args, **kw)
            except Exception as e:
                debug(f"Strips lupa: {e}")
            self.app.after(0, lambda: self._lupa_lista(img, z, a, b, esc_z))

        threading.Thread(target=trabajo, daemon=True, name="strips-lupa").start()

    def _lupa_lista(self, img, z, a, b, esc_z):
        self._lupa_ocupada = False
        if self._lupa_pend:
            self._lupa_pend = False
            if self._lupa_pos:
                self.app.after(0, self._lupa_pedir)
        if img is None or not self._lupa_pos or not self.hover_var.get():
            return
        self._lupa_ultima = (img, z, a, b, esc_z)
        self._lupa_dibujar(img, z, a, b, esc_z)

    def _lupa_dibujar(self, img, z, a, b, esc_z):
        c = self.canvas
        c.delete("lupa")
        x0, y0, w_img, h_img, s, esc = z[:6]
        W, H = int(s["width"]), int(s["height"])
        # recuadro sobre el strip: el tramo que se está ampliando
        c.create_rectangle(x0 + a * esc - 1, y0 - 2, x0 + b * esc + 1, y0 + h_img + 1, outline=C_MAGENTA,
                           width=2, tags="lupa")
        # cuadro flotante al lado del cursor (encima de la fila; debajo si no cabe)
        cab_h = 18
        cw = max(300, c.winfo_width())
        mx, my = self._lupa_pos
        bx = min(max(4, mx - img.width / 2.0), cw - img.width - 8)
        top = c.canvasy(0)
        by = y0 - img.height - cab_h - 14
        if by < top + 2:
            by = y0 + h_img + 14
        self._lupa_foto = ImageTk.PhotoImage(img)
        c.create_rectangle(bx - 2, by, bx + img.width + 2, by + cab_h + img.height + 2, fill=C_BG,
                           outline=C_MAGENTA, width=2, tags="lupa")
        c.create_rectangle(bx - 2, by, bx + img.width + 2, by + cab_h, fill=C_MAGENTA, outline=C_MAGENTA,
                           tags="lupa")
        c.create_text(bx + 4, by + cab_h / 2.0, anchor="w", fill="#FFFFFF", font=("Figtree", 9, "bold"),
                      text=f"{_recortar(s['display'], 60)}  ·  {W} × {H}  ·  x {a}–{b} px  ·  ×{esc_z:.2f}",
                      tags="lupa")
        c.create_image(bx, by + cab_h + 1, image=self._lupa_foto, anchor="nw", tags="lupa")
        c.tag_raise("lupa")

    def _pintar_lista_chips(self):
        """Los chips REVIEW dependen del layout: se refresca la lista si cambió algún amarillo."""
        job = self.job
        if not job:
            return
        firma = tuple(sorted(s["id"] for s in self.strips_de(job.stadium)
                             if s["estado"] == ST_OK and ((self.geo(job, s) or {}).get("fit")
                                                          or (s.get("tile") and _gap_justo(self.geo(job, s),
                                                                                            int(s["height"]))))))
        if firma != getattr(self, "_firma_amarillos", None):
            self._firma_amarillos = firma
            self._pintar_lista()

    # ================================================================ cola de render
    # ================================================================ v1.15: JSON del trabajo
    def _doc_trabajo(self, job, specs=None):
        """JSON (strips_json) de un trabajo: los strips marcados (o los que se pasen) con su layout."""
        self._completar_layouts(job)
        specs = specs if specs is not None else self._seleccionados(job)
        return sj.documento(job.stadium, job.campaign, job.archivos, specs, job.layouts, job.medidas,
                            sin_logos=job.sin_logos, logo_encima=self._encima(job),
                            logo_under=self._logo_under(job.archivos),
                            version=getattr(self.app, "current_version_str", ""))

    def exportar_json(self, abrir=True):
        """💾 JSON: el del trabajo activo, en la carpeta de salida del estadio (donde van sus renders).
        v1.19: si los ELEMENTS aún se están leyendo (o su lectura falló) se vuelven a leer y el JSON se exporta en
        cuanto estén; cualquier motivo para no exportar sale en una ventana (antes solo en la línea de avisos, fácil
        de no ver, y parecía que el botón no hacía nada). Al terminar se abre la carpeta, como Generate AE Import."""
        self._guardar_media()
        job = self.job
        if not job or not job.stadium:
            return self._fallo_json("Select a stadium first.")
        if job.medidas is None:
            if not self._tiene_elements(job.archivos):
                return self._fallo_json("Load the ELEMENTS first (the layouts need them).")
            job.exportar_al_leer = True
            self._recalcular(job)   # mismos ELEMENTS sin medidas -> se vuelven a leer
            if job.medidas is None:
                self.aviso("💾 Reading the ELEMENTS… the JSON will be exported as soon as they are ready.", "#DDDDDD")
                return None
            job.exportar_al_leer = False
        try:
            doc = self._doc_trabajo(job)
            if not doc["strips"]:
                return self._fallo_json("No strips selected: tick the strips to export in the STRIPS list.")
            carpeta = os.path.join(self.app.output_path_var.get(), nombre_archivo(job.stadium))
            path = sj.escribir(doc, carpeta)
            if not os.path.isfile(path):
                raise OSError(f"the file was not created: {path}")
        except Exception as e:
            log_error(f"Strips: export JSON: {e}")
            return self._fallo_json(f"Couldn't export the JSON:\n\n{e}")
        self.aviso(f"💾 JSON exported ({len(doc['strips'])} strips): {path}", "#2CC985")
        debug(f"[Strips] JSON exportado: {path}")
        if abrir:
            self._abrir_carpeta(os.path.dirname(path))
        return path

    def _fallo_json(self, texto):
        from tkinter import messagebox
        self.aviso("💾 " + texto.replace("\n\n", " "), C_RED)
        messagebox.showwarning("Export JSON", texto, parent=self.app)
        return None

    @staticmethod
    def _abrir_carpeta(carpeta):
        try:
            if os.name == "nt":
                os.startfile(carpeta)
        except Exception as e:
            debug(f"[Strips] no se pudo abrir {carpeta}: {e}")

    def importar_json(self, path=None):
        from tkinter import filedialog, messagebox
        if not path:
            inicial = self.app.output_path_var.get() if os.path.isdir(self.app.output_path_var.get() or "") else None
            path = filedialog.askopenfilename(title="Import an Archie STRIPS JSON", initialdir=inicial,
                                              filetypes=[("Archie JSON", "*.json"), ("All files", "*.*")],
                                              parent=self.app)
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
        except Exception as e:
            messagebox.showerror("Import JSON", f"Could not read {os.path.basename(path)}:\n\n{e}", parent=self.app)
            return
        if not sj.es_doc_strips(doc):
            messagebox.showinfo("Strips", "This is a System File architecture JSON: switch to System Files mode "
                                          "to import it.", parent=self.app)
            return
        self.importar_doc(doc, path)

    def importar_doc(self, doc, path):
        """Abre un JSON de STRIPS: una pestaña con su estadio y campaña, sus ELEMENTS, las casillas del trabajo,
        los strips marcados y el layout exacto de cada uno."""
        from tkinter import messagebox
        if self.estadios is None:
            self._import_pendiente = (doc, path)
            return self.aviso("Loading strips… the JSON will open when they are ready.", "#DDDDDD")
        nombre = os.path.basename(path)
        estadio = (doc.get("archie") or {}).get("stadium")
        if estadio not in self.estadios:
            messagebox.showwarning("Import JSON", f"{nombre}: stadium '{estadio}' is not in the strips sheet.",
                                   parent=self.app)
            return
        r = sj.restaurar(doc, self.strips_de(estadio))
        # ELEMENTS: las dos IPs del NAS se reescriben con la que responde ahora; lo que no exista se avisa
        import campaign_batch as cb
        root = getattr(getattr(getattr(self.app, "campaign_panel", None), "nas", None), "root", None)
        f = r["files"]
        faltan = []

        def ruta(p):
            if not p:
                return None
            p2 = cb.remapear_raiz(p, root)
            if os.path.exists(p2):
                return p2
            faltan.append(os.path.basename(p))
            return None
        anims = [a for a in (ruta(x) for x in (f.get("anim_zones") or [])) if a]
        archivos = {"background": ruta(f.get("background")), "center_board": ruta(f.get("center_board")),
                    "static_logo": ruta(f.get("static_logo")), "anim_zone": anims[0] if anims else None,
                    "anim_zones": anims or [None], "background_small": ruta(f.get("background_small"))}
        self.parar()
        self._guardar_media()
        # misma pestaña (estadio + campaña) si ya está abierta: se sustituye; si no, una nueva
        i = next((k for k, j in enumerate(self.jobs) if j.stadium == estadio and j.campaign == r["campaign"]), None)
        job = Trabajo(estadio, archivos, r["campaign"])
        job.sin_logos, job.logo_encima = r["sin_logos"], r["logo_encima"]
        job.layouts_importados = r["layouts"]
        if i is None:
            vacia = self.job is not None and not self.job.stadium
            if vacia:
                self.jobs[self.ij] = job
                i = self.ij
            else:
                self.jobs.append(job)
                i = len(self.jobs) - 1
        else:
            self.jobs[i] = job
        self.seleccion[estadio] = set(r["seleccion"])
        self.app._quitar_candado_media()
        self.activar_trabajo(i)
        self._sync_casillas()
        avisos = []
        if faltan:
            avisos.append("Media not found (drop them again): " + ", ".join(faltan[:6]) + (" …" if len(faltan) > 6 else ""))
        if r["no_encontrados"]:
            avisos.append(f"{len(r['no_encontrados'])} strip(s) are no longer in the sheet: "
                          + ", ".join(r["no_encontrados"][:5]))
        texto = f"📂 {nombre}: {estadio} · {r['campaign'] or 'no campaign'} · {len(r['layouts'])} strips restored."
        self.aviso(texto + (" ⚠ " + " · ".join(avisos) if avisos else ""), C_YELLOW if avisos else "#2CC985")
        if avisos:
            messagebox.showwarning("Import JSON", texto + "\n\n• " + "\n• ".join(avisos), parent=self.app)
        debug(f"[Strips] JSON importado {path}: {estadio} / {r['campaign']} · avisos={avisos}")

    def _trabajos_cola(self, solo_activo):
        self._guardar_media()
        jobs = [self.job] if solo_activo else list(self.jobs)
        return [j for j in jobs if j is not None]

    def a_cola(self, solo_activo, strips=None, arrancar=False):
        app = self.app
        jobs = self._trabajos_cola(solo_activo)
        if not jobs:
            return self.aviso("Nothing to queue: select a stadium first.", C_RED)
        base = app.output_path_var.get()
        problemas, n, renombrar, jsons = [], 0, [], []
        for job in jobs:
            if not job.stadium:
                problemas.append(f"{job.titulo()}: no stadium")
                continue
            if job.medidas is None:
                problemas.append(f"{job.titulo()}: no ELEMENTS")
                continue
            self._completar_layouts(job)
            campana = nombre_archivo(job.campaign or "NO-CAMPAIGN")
            est_tag = nombre_archivo(job.stadium)
            out_dir = os.path.join(base, est_tag)
            en_cola = []
            for s in (strips if strips is not None else self._seleccionados(job)):
                lay = job.layouts.get(s["id"])
                if not lay:
                    continue
                en_cola.append(s)
                datos = sm.datos_render(s, lay["items"], job.medidas, job.archivos, lay.get("bg_frozen", False),
                                        logo_under=self._logo_under(job.archivos) or sm.es_under(lay["items"]),
                                        logo_encima=self._encima(job), bg_small=lay.get("bg_small"))
                nombre = f"{est_tag}_{s['file_tag']}_{campana}{s['ext']}"
                json_path = self._json_temporal(datos, nombre)
                info = f"{s['width']}x{s['height']} · {s['duration']}s · {s['fps']}fps · {s['codec_desc']}"
                app.queue_manager.add_job("STRIP", datos, out_dir, nombre, info=info, json_path=json_path)
                n += 1
                if s.get("yuv444"):
                    renombrar.append(os.path.join(est_tag, nombre))
            # v1.15: el JSON del trabajo (todos sus strips) junto a los renders. Con "Render active strip" solo
            # se renderiza un strip, pero el JSON lleva todos los marcados para no perder el resto del trabajo.
            if en_cola:
                try:
                    jsons.append(sj.escribir(self._doc_trabajo(job, None if strips is not None else en_cola),
                                             out_dir))
                except Exception as e:
                    log_error(f"Strips: JSON de {job.titulo()}: {e}")
        if problemas:
            self.aviso("⚠ Skipped: " + " · ".join(problemas), C_YELLOW)
        elif n:
            self.aviso(f"{n} strips added to the render queue" + (f" · {len(jsons)} JSON saved." if jsons else "."),
                       "#2CC985")
        else:
            self.aviso("No strips selected.", C_YELLOW)
        if renombrar:
            self._aviso_444(renombrar)
        if n and arrancar:
            app.queue_manager.start_queue_processor()

    def _aviso_444(self, nombres):
        """v1.12: strips H.264 / H.265 con medida impar: se exportan en 4:4:4 dentro de un .mov y el diseñador los
        renombra a .mp4 para cumplir las specs oficiales."""
        from tkinter import messagebox
        lista = "\n".join(f"• {n}" for n in nombres[:15]) + (f"\n… and {len(nombres) - 15} more" if len(nombres) > 15 else "")
        messagebox.showwarning(
            "Rename .mov → .mp4 after rendering",
            "These strips have an odd width or height, so they are exported as H.264 / H.265 4:4:4 in a .mov "
            "(4:2:0 doesn't allow odd sizes).\n\nAfter the render, rename each file from .mov to .mp4 before "
            "delivering it:\n\n" + lista, parent=self.app)
        self.aviso(f"⚠ {len(nombres)} strip(s) in 4:4:4 .mov: rename them to .mp4 after the render.", "#6FB1FF")

    def render_strip_activo(self):
        job, s = self.job, self._strip_editor()
        if not job or not s:
            return self.aviso("Select a strip first.", C_RED)
        self.a_cola(solo_activo=True, strips=[s], arrancar=True)

    @staticmethod
    def _json_temporal(datos, nombre):
        carpeta = os.path.join(tempfile.gettempdir(), "archie_strips")
        os.makedirs(carpeta, exist_ok=True)
        path = os.path.join(carpeta, os.path.splitext(nombre)[0] + f"_{os.getpid()}_{id(datos)}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(datos, f, ensure_ascii=False)
        return path


def _texto_fila(s):
    """Texto del checkbox: el display sin el prefijo del grupo (que ya sale en la cabecera del grupo)."""
    t = s["display"]
    if s["group"] and t.startswith(s["group"] + " - "):
        t = t[len(s["group"]) + 3:]
    return t if len(t) <= 52 else t[:50] + "…"


def _con_vecinas(img, frac=VECINA_MAX):
    """v1.18: strip TILE con un tramo atenuado de la pantalla vecina a cada lado (el final del strip a la
    izquierda y su principio a la derecha), para ver cómo queda la unión. -> (imagen, px de cada tramo)."""
    w, h = img.size
    pw = max(1, min(w, int(round(w * frac))))
    negro = Image.new("RGB", (pw, h), "#000000")
    izq = Image.blend(img.crop((w - pw, 0, w, h)).convert("RGB"), negro, VECINA_OSCURO)
    der = Image.blend(img.crop((0, 0, pw, h)).convert("RGB"), negro, VECINA_OSCURO)
    out = Image.new("RGB", (w + 2 * pw, h), C_BG)
    out.paste(izq, (0, 0))
    out.paste(img, (pw, 0))
    out.paste(der, (pw + w, 0))
    return out, pw


def _gap_justo(geo, h):
    """v1.18: strip TILE en el que se bajó el gap mínimo para que quepa L+A."""
    return bool(geo and geo.get("elementos") and len(geo["elementos"]) > 1 and not sm.es_mega(geo["elementos"])
                and not sm.es_under(geo["elementos"]) and geo["gap"] < sm.gap_minimo(h) - 1e-6)


def _recortar(t, n):
    return t if len(t) <= n else t[:n - 1] + "…"
