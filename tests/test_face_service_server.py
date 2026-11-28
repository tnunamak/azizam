"""Setup failures reach the HTTP client without real models or inference."""
import importlib.util
from pathlib import Path
import sys
import threading
import types

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient


def test_configured_model_initialization_failure_returns_setup_503(monkeypatch):
    core = types.ModuleType("facecore")
    core.KNOWN_MODELS = ("buffalo_l",)
    core.ModelRootMissing = type("ModelRootMissing", (Exception,), {})
    core.ModelUnavailable = type("ModelUnavailable", (Exception,), {})
    calls = []

    def unavailable(*args):
        calls.append(args)
        raise core.ModelUnavailable("fixture initialization failure")

    core.analyze = unavailable
    monkeypatch.setitem(sys.modules, "facecore", core)
    np = types.ModuleType("numpy")
    np.uint8 = "uint8"
    np.frombuffer = lambda data, dtype: data
    monkeypatch.setitem(sys.modules, "numpy", np)
    cv2 = types.ModuleType("cv2")
    cv2.IMREAD_COLOR = 1
    cv2.imdecode = lambda *args: types.SimpleNamespace(shape=(2, 3, 3))
    monkeypatch.setitem(sys.modules, "cv2", cv2)

    path = Path(__file__).resolve().parents[1] / "services/face-service/server.py"
    spec = importlib.util.spec_from_file_location("setup_test_face_server", path)
    server = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, server)
    monkeypatch.setattr(sys, "argv", [str(path)])
    with monkeypatch.context() as importing:
        importing.setattr(threading.Thread, "start", lambda self: None)
        spec.loader.exec_module(server)

    with TestClient(server.app, raise_server_exceptions=False) as client:
        response = client.post(
            "/v1/faces/analyze",
            files={"image": ("input.bin", b"x")},
            data={"model": "buffalo_l"},
        )
    assert len(calls) == 1
    assert calls[0][0] == "buffalo_l"
    assert response.status_code == 503
    assert response.json() == {
        "detail": "Configured face model is unavailable; check the installed model files"
    }
