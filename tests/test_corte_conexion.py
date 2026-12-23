"""La búsqueda larga no se pierde cuando el celular suelta la conexión.

Pasó en producción: la corrida terminó bien en el servidor (161 s) y el
teléfono mostró «se cortó la conexión» — entre fase y fase pasaba más de un
minuto sin un byte, y en la web sin estado el resultado no quedaba en ningún
lado."""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from cliente_ia import almacen_kv
from webapp.backend import api


class _CorridaLenta:
    id = "abc123def456"

    def a_dict(self):
        return {"id": self.id, "estado": "listo", "pasos": [], "prospectos": []}


@pytest.fixture
def kv_en_memoria(monkeypatch):
    guardadas: dict[str, dict] = {}
    monkeypatch.setattr(almacen_kv, "activo", lambda: True)
    monkeypatch.setattr(almacen_kv, "guardar_corrida",
                        lambda cid, d: guardadas.__setitem__(cid, d) or True)
    monkeypatch.setattr(almacen_kv, "leer_corrida", lambda cid: guardadas.get(cid))
    return guardadas


@pytest.fixture
def corrida_lenta(monkeypatch):
    def lenta(entrada, al_avanzar=None):
        time.sleep(0.4)
        return _CorridaLenta()
    monkeypatch.setattr(api, "SIN_ESTADO", True)
    monkeypatch.setattr(api, "_ejecutar_sin_estado", lenta)
    monkeypatch.setattr(api, "LATIDO_SEGUNDOS", 0.05)


def test_la_transmision_late_mientras_el_servidor_trabaja(corrida_lenta, kv_en_memoria):
    r = TestClient(api.app).post("/api/corridas?stream=1",
                                 json={"dominio": "mvkobranzaia.com", "modo": "demo"})
    assert r.status_code == 200
    lineas = r.text.split("\n")
    # Varias líneas vacías (latidos) antes del resultado, que el navegador
    # ignora — y al final la corrida entera.
    assert lineas.count("") >= 3
    assert json.loads(next(x for x in lineas if x))["estado"] == "listo"


def test_la_corrida_terminada_queda_para_recuperarla(corrida_lenta, kv_en_memoria):
    cliente = TestClient(api.app)
    cliente.post("/api/corridas?stream=1", json={"dominio": "mvkobranzaia.com", "modo": "demo"})
    assert kv_en_memoria[_CorridaLenta.id]["estado"] == "listo"
    r = cliente.get(f"/api/corridas/{_CorridaLenta.id}")
    assert r.status_code == 200 and r.json()["id"] == _CorridaLenta.id


def test_sin_almacen_no_se_inventa_una_corrida(monkeypatch):
    monkeypatch.setattr(almacen_kv, "activo", lambda: False)
    assert TestClient(api.app).get("/api/corridas/abc123def456").status_code == 404
