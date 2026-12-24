"""Barras en vivo de CPU, RAM, GPU y memoria de la tarjeta (para ver cuánto usa el entrenamiento)."""
from __future__ import annotations

import ctypes
from ctypes import wintypes

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QGridLayout, QProgressBar, QWidget

from .common import label


class _MemStatus(ctypes.Structure):
    _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                *[(n, ctypes.c_ulonglong) for n in ("total", "avail", "tpf", "apf", "tv", "av", "aev")]]


class _Util(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _Mem(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class Meter:
    """Lee el uso del equipo sin programas aparte: Windows para CPU y RAM, la librería de NVIDIA para la gráfica."""

    def __init__(self):
        self._last = self._times()
        self.nvml, self.gpu = None, ctypes.c_void_p()
        try:
            lib = ctypes.WinDLL("nvml.dll")
            lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
            lib.nvmlDeviceGetUtilizationRates.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Util)]
            lib.nvmlDeviceGetMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Mem)]
            if lib.nvmlInit_v2() == 0 and lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(self.gpu)) == 0:
                self.nvml = lib
        except OSError:
            pass

    @staticmethod
    def _times() -> tuple[int, int]:
        idle, kernel, user = (wintypes.FILETIME() for _ in range(3))
        ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
        v = [(f.dwHighDateTime << 32) | f.dwLowDateTime for f in (idle, kernel, user)]
        return v[0], v[1] + v[2]

    def read(self) -> dict:
        idle, total = self._times()
        di, dt = idle - self._last[0], total - self._last[1]
        self._last = (idle, total)
        cpu = 100.0 * (1 - di / dt) if dt > 0 else 0.0
        m = _MemStatus(); m.dwLength = ctypes.sizeof(m)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        out = {"cpu": cpu, "ram": (m.total - m.avail) / 2 ** 30, "ram_total": m.total / 2 ** 30}
        if self.nvml:
            u, mem = _Util(), _Mem()
            if self.nvml.nvmlDeviceGetUtilizationRates(self.gpu, ctypes.byref(u)) == 0:
                out["gpu"] = float(u.gpu)
            if self.nvml.nvmlDeviceGetMemoryInfo(self.gpu, ctypes.byref(mem)) == 0:
                out["vram"], out["vram_total"] = mem.used / 2 ** 30, mem.total / 2 ** 30
        return out


class ResourceBar(QWidget):
    def __init__(self):
        super().__init__()
        self.meter = Meter()
        g = QGridLayout(self); g.setContentsMargins(0, 4, 0, 0); g.setHorizontalSpacing(10); g.setVerticalSpacing(5)
        self.bars = {}
        for i, (key, name) in enumerate((("cpu", "CPU"), ("ram", "RAM"), ("gpu", "GPU"), ("vram", "VRAM"))):
            bar = QProgressBar(); bar.setRange(0, 1000); bar.setMinimumHeight(20); bar.setFormat("—")
            g.addWidget(label(name), i // 2, (i % 2) * 2)
            g.addWidget(bar, i // 2, (i % 2) * 2 + 1)
            self.bars[key] = bar
        g.setColumnStretch(1, 1); g.setColumnStretch(3, 1)
        self.timer = QTimer(self); self.timer.setInterval(1000); self.timer.timeout.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        d = self.meter.read()
        for key, bar in self.bars.items():
            if key not in d:
                continue
            if key in ("cpu", "gpu"):
                frac, text = d[key] / 100, f"{d[key]:.0f} %"
            else:
                total = d[f"{key}_total"]
                frac, text = d[key] / max(0.1, total), f"{d[key]:.1f} de {total:.0f} GB"
            bar.setValue(int(min(1.0, max(0.0, frac)) * 1000))
            bar.setFormat(text)

    def showEvent(self, e):
        self.refresh(); self.timer.start()
        super().showEvent(e)

    def hideEvent(self, e):
        self.timer.stop()
        super().hideEvent(e)
