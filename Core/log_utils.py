import logging
import os

# v1.18: en el worker (Core/archie_worker.py) el logger "archie_worker" escribe en logs/archie_worker.log: las trazas
# de debug() y log_error() también van ahí (nivel DEBUG / ERROR en el archivo). En la app, sin handlers, no hace nada.
_log = logging.getLogger("archie_worker")


def debug(msg):
    """Traza técnica: en consola solo con ARCHIE_DEBUG=1 (Config/.env); en el log del worker, siempre."""
    if _log.handlers:
        _log.debug(str(msg).strip())
    if os.getenv("ARCHIE_DEBUG", "0") == "1":
        print(f"  [DEBUG] {msg}")


def log_error(msg):
    if _log.handlers:
        _log.error(str(msg).strip())
        return     # el handler de consola del worker ya lo muestra (INFO+)
    print(f"  [ERROR] {msg}")
