"""MuPDF (the PDF library) must never be used by two threads of one process at the same time:
doing so corrupts its shared memory and kills the whole server (seen when a package was being
built while the browser asked for page pictures). Everything in the server that touches it holds this lock;
the long package build runs in a separate process instead."""
import threading

LOCK = threading.RLock()
