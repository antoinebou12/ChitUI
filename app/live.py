"""
Live messages to the pages.

Printers, uploads and scans report from threads of their own, but gevent only notices what its own
thread sends. On Linux it would sleep on until the next request, and the page would stand still.
"""
from __future__ import annotations

import threading
from copy import deepcopy

import gevent
from flask_socketio import SocketIO


class LiveSocketIO(SocketIO):
    _thread = _loop = None  # those of the server

    def _serve_here(self) -> None:
        self._thread, self._loop = threading.get_ident(), gevent.get_hub().loop

    def init_app(self, app, **kwargs):
        self._serve_here()
        super().init_app(app, **kwargs)

    def run(self, app, *args, **kwargs):
        self._serve_here()
        super().run(app, *args, **kwargs)

    def emit(self, event, *args, **kwargs):
        if threading.get_ident() == self._thread:
            super().emit(event, *args, **kwargs)
        else:  # as it is now: the caller may go on changing it
            self._loop.run_callback_threadsafe(gevent.spawn, super().emit, event, *deepcopy(args), **kwargs)
