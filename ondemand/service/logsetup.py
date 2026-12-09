"""Logging for the service. Off by default; turn it on with environment variables:

  SERVICE_LOG=1|info|debug|warning   enable (1 = info). Unset, 0, off, false: no log output at all.
  SERVICE_LOG_FILE=/path/app.log     also write to a rotating file (5 MB x 3)

debug adds one line per HTTP request, per SQL batch and per scanned folder; info has startup, scans, source checks and
jobs; warning only problems. Everything goes through the "service" logger, so other libraries are not affected.
"""
import logging
import logging.handlers
import os

logging.getLogger("service").addHandler(logging.NullHandler())      # importing never prints; setup() decides
FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"
LEVELS = {"1": logging.INFO, "true": logging.INFO, "on": logging.INFO, "yes": logging.INFO, "info": logging.INFO,
          "debug": logging.DEBUG, "warning": logging.WARNING, "warn": logging.WARNING}


def setup(env=None):
    """Configure the "service" logger from the environment. Returns the level used, or None when logging is off."""
    env = os.environ if env is None else env
    root = logging.getLogger("service")
    for h in list(root.handlers):
        root.removeHandler(h)
    root.propagate = False
    level = LEVELS.get(env.get("SERVICE_LOG", "").strip().lower())
    if level is None:
        root.addHandler(logging.NullHandler())
        root.setLevel(logging.CRITICAL + 1)
        return None
    root.setLevel(level)
    fmt = logging.Formatter(FORMAT, "%Y-%m-%d %H:%M:%S")
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    root.addHandler(stream)
    path = env.get("SERVICE_LOG_FILE", "").strip()
    if path:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(path, maxBytes=5 << 20, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    return level
