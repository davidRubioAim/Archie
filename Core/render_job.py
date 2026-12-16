"""
render_job.py (v1.18)
Un paso pesado del worker (System File o 3D Preview) en un proceso propio, para que varios renders vayan de verdad
en paralelo (fuera del GIL del worker). Lo lanza archie_worker.ejecutar_paso():

    python Core/render_job.py system  <json> <salida.mp4> [row_target]
    python Core/render_job.py preview <json> <salida.mp4>

Protocolo por stdout (una línea cada cosa, UTF-8):
    @@PROG <0..1>      progreso
    @@DONE <segundos>  terminado
    @@ERR <texto>      error (y código de salida 1)
Cualquier otra línea (trazas [DEBUG] de render_rapido, avisos) el worker la copia a logs/archie_worker.log.
"""
import os
import sys
import time
import traceback

CORE_DIR = os.path.dirname(os.path.abspath(__file__))
if CORE_DIR not in sys.path:
    sys.path.insert(0, CORE_DIR)


def _out(msg):
    sys.stdout.write(msg + "\n")
    sys.stdout.flush()


def main(argv):
    kind, json_path, out = argv[1], argv[2], argv[3]
    row = argv[4] if len(argv) > 4 and argv[4] not in ("", "-") else None
    last = [-1.0]

    def progress(p):
        p = max(0.0, min(1.0, float(p or 0)))
        if p - last[0] >= 0.01 or p >= 1.0:
            last[0] = p
            _out(f"@@PROG {p:.4f}")

    t0 = time.perf_counter()
    if kind == "system":
        from renderizador import renderizar_system_file
        renderizar_system_file(json_path, out, progress_callback=progress, row_target=row)
    elif kind == "preview":
        from render_rapido import renderizar_preview_3d
        renderizar_preview_3d(json_path, out, progress_callback=progress)
    else:
        raise ValueError(f"paso desconocido: {kind}")
    _out(f"@@DONE {time.perf_counter() - t0:.1f}")


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        main(sys.argv)
    except Exception as e:
        for line in traceback.format_exc().splitlines():
            _out(line)
        _out(f"@@ERR {type(e).__name__}: {e}".replace("\n", " ")[:300])
        sys.exit(1)
