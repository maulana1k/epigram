"""Spike: in-process coexistence. The Python onnxruntime module (which embeds its own ORT copy in
onnxruntime_pybind11_state.so) is imported and used first, then libspike.dylib dlopens the wheel's
libonnxruntime dylib (RTLD_LOCAL) in the same process, as epigram._core would.

Run: .venv-spike/bin/python -I coexist.py
"""

import ctypes
import importlib.util
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
# Library discovery without importing onnxruntime (find_spec does not execute the package).
spec = importlib.util.find_spec("onnxruntime")
capi = Path(spec.origin).parent / "capi"
libs = sorted(capi.glob("libonnxruntime*.dylib")) + sorted(capi.glob("libonnxruntime.so*"))
print("discovered:", [p.name for p in libs])

import numpy as np
import onnxruntime as ort

sess = ort.InferenceSession(str(here / "build/tiny_mlp.onnx"), providers=["CPUExecutionProvider"])
print("python ort run:", sess.run(["y"], {"x": np.zeros((2, 4), np.float32)})[0].shape)

spike = ctypes.CDLL(str(here / "build/libspike.dylib"))
spike.spike_run.argtypes = [ctypes.c_char_p] * 3 + [ctypes.c_int, ctypes.c_int]
rc = spike.spike_run(
    str(libs[0]).encode(), str(here / "build/tiny_mlp.onnx").encode(), str(here / "build").encode(), 1, 2000
)
print("python ort still works:", sess.run(["y"], {"x": np.ones((1, 4), np.float32)})[0].shape)
sys.exit(rc)
