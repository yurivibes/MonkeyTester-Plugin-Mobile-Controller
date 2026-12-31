"""The controller's one log format, shared by its modules."""
import time


def log(msg):
    print(f"  [{time.strftime('%H:%M:%S')}] {msg}", flush=True)
