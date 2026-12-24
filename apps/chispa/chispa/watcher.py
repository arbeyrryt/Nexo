"""Modo vigilante: detecta grabaciones nuevas (p. ej. la carpeta donde OBS guarda tus directos)
y avisa cuando ya terminaron de escribirse."""
from __future__ import annotations

import os
import time
from pathlib import Path

from .config import VIDEO_EXTS

SETTLE_SECONDS = 90   # el archivo debe llevar este tiempo sin crecer (OBS ya cerró la grabación)


class FolderWatcher:
    def __init__(self):
        self.seen_sizes: dict[str, tuple[int, float]] = {}

    @staticmethod
    def list_videos(folder: str) -> list[str]:
        p = Path(folder)
        if not folder or not p.is_dir():
            return []
        return [str(f) for f in p.iterdir() if f.is_file() and f.suffix.lower() in VIDEO_EXTS]

    def ready_files(self, folder: str, processed: set[str]) -> list[str]:
        now = time.time()
        ready = []
        for f in self.list_videos(folder):
            if f in processed:
                continue
            try:
                st = os.stat(f)
            except OSError:
                continue
            prev = self.seen_sizes.get(f)
            if prev is None or prev[0] != st.st_size:
                self.seen_sizes[f] = (st.st_size, now)      # sigue creciendo: esperamos
                continue
            if st.st_size > 1_000_000 and now - prev[1] >= SETTLE_SECONDS and now - st.st_mtime >= SETTLE_SECONDS:
                ready.append(f)
        return ready
