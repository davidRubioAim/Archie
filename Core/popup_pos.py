"""
popup_pos.py (v1.15)
Colocar ventanas emergentes (desplegables propios, diálogos) en el MONITOR donde está la ventana de ARCHIE.

Con varios monitores, Windows da coordenadas negativas a los que están a la izquierda/arriba del principal, y
winfo_screenwidth() solo mide el principal: recortar con max(0, …) o con el ancho de pantalla mandaba el panel al
otro monitor. Aquí se recorta al área de trabajo del monitor que contiene el widget (Win32 MonitorFromPoint +
GetMonitorInfo; fuera de Windows, el escritorio virtual de Tk).

Las coordenadas son las de Tk (winfo_rootx…): con CustomTkinter el proceso es DPI-aware, así que son píxeles
físicos, los mismos que devuelve Win32. Usar con tk.Toplevel o con wm_geometry (sin el escalado de CTkToplevel).
"""
import sys


def area_monitor(widget):
    """(izq, arriba, der, abajo) del área de trabajo del monitor que contiene el centro del widget."""
    cx = widget.winfo_rootx() + max(1, widget.winfo_width()) // 2
    cy = widget.winfo_rooty() + max(1, widget.winfo_height()) // 2
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class MONITORINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                            ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

            user32 = ctypes.windll.user32
            user32.MonitorFromPoint.restype = wintypes.HMONITOR
            user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
            user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
            hmon = user32.MonitorFromPoint(wintypes.POINT(cx, cy), 2)  # MONITOR_DEFAULTTONEAREST
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                r = mi.rcWork
                return (r.left, r.top, r.right, r.bottom)
        except Exception:
            pass
    try:
        x0, y0 = widget.winfo_vrootx(), widget.winfo_vrooty()
        return (x0, y0, x0 + widget.winfo_vrootwidth(), y0 + widget.winfo_vrootheight())
    except Exception:
        return (0, 0, widget.winfo_screenwidth(), widget.winfo_screenheight())


def posicion_bajo(rx, ry, rh, ancho, alto, area, sep=2):
    """Esquina (x, y) para un panel ancho x alto justo debajo de un widget (rx, ry, alto rh), alineado a su
    izquierda y dentro de `area`. Si no cabe debajo, encima; si tampoco, pegado al borde que tenga más sitio."""
    izq, arr, der, aba = area
    x = min(rx, der - ancho)          # que no se salga por la derecha del monitor…
    x = max(x, izq)                   # …ni por la izquierda (puede ser negativa: monitor a la izquierda)
    y = ry + rh + sep
    if y + alto > aba:
        arriba = ry - sep - alto
        if arriba >= arr:
            y = arriba
        elif (aba - (ry + rh)) < (ry - arr):
            y = arr
        else:
            y = max(arr, aba - alto)
    return x, y


def centrado_en(rx, ry, rw, rh, ancho, alto, area):
    """Esquina para centrar (en horizontal) y poner a 1/3 de alto sobre un rectángulo, dentro de `area`."""
    izq, arr, der, aba = area
    x = rx + (rw - ancho) // 2
    y = ry + (rh - alto) // 3
    x = max(izq, min(x, der - ancho))
    y = max(arr, min(y, aba - alto))
    return x, y


def geom(x, y, ancho=None, alto=None):
    """Cadena de geometría de Tk; las coordenadas negativas van como '+-123' (no '-123', que es desde la derecha)."""
    pos = f"+{int(x)}+{int(y)}"
    return (f"{int(ancho)}x{int(alto)}" + pos) if ancho is not None else pos


def colocar_bajo(top, widget, ancho, alto, sep=2):
    """Pone el Toplevel `top` justo debajo de `widget`, en su mismo monitor. Devuelve (x, y)."""
    x, y = posicion_bajo(widget.winfo_rootx(), widget.winfo_rooty(), widget.winfo_height(), ancho, alto,
                         area_monitor(widget), sep)
    top.wm_geometry(geom(x, y, ancho, alto))
    return x, y


def centrar_sobre(win, ref):
    """Centra `win` sobre la ventana `ref` (en su monitor). Usa wm_geometry: sin escalado de CTk."""
    win.update_idletasks()
    x, y = centrado_en(ref.winfo_rootx(), ref.winfo_rooty(), ref.winfo_width(), ref.winfo_height(),
                       win.winfo_reqwidth(), win.winfo_reqheight(), area_monitor(ref))
    win.wm_geometry(geom(x, y))
    return x, y
