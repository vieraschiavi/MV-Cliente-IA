"""
Los agujeros que encontró la auditoría de seguridad, cada uno con su prueba.

No son tests de "buenas prácticas": cada uno reproduce un ataque que ANTES
funcionaba. Si alguno se pone rojo, es que volvió a abrirse esa puerta.
"""
from __future__ import annotations

import http.server
import socketserver
import threading

import pytest

from cliente_ia import exportar
from cliente_ia.modelos import Corrida, Decisor, Prospecto
from cliente_ia.proveedores.web import ErrorWeb, _revisar_destino, bajar

# ---------------------------------------------------------------------------
# Inyección de fórmulas en el export
# ---------------------------------------------------------------------------
# El texto de las celdas NO lo escribe quien descarga: sale del <title> y los
# <h1> de sitios ajenos y del JSON del modelo. Excel ejecuta la celda si
# arranca con "=", "+", "-" o "@", y este export existe para abrirse en el
# CRM del cliente — o sea que el ataque llega a su máquina por el camino
# normal del producto.
VENENOS = ["=cmd|'/c calc.exe'!A0", "+SUM(1)", "-2+3+cmd|'/c calc'!A0",
           "@SUM(1+1)*cmd|'/c calc'!A0", "=HYPERLINK(\"http://evil\",\"click\")"]


def _corrida_con(texto: str) -> Corrida:
    c = Corrida(id="seg001", dominio="ejemplo.com", estado="listo")
    c.prospectos = [Prospecto(id="p1", nombre=texto, dominio="a.com",
                              sector=texto, pais="UY", nivel="local",
                              prioridad=1, senales=[texto], campana_id="c1")]
    c.decisores = [Decisor(id="d1", prospecto_id="p1", empresa=texto, pais="UY",
                           nombre=texto, cargo=texto, email="x@a.com",
                           score=9.1, idioma="es")]
    return c


@pytest.mark.parametrize("veneno", VENENOS)
def test_el_csv_no_deja_una_formula_viva(veneno):
    csv_texto = exportar.a_csv(_corrida_con(veneno))
    for linea in csv_texto.splitlines()[1:]:
        for celda in linea.split(","):
            limpia = celda.strip('"')
            assert not limpia.startswith(("=", "+", "@")), celda
            # Un "-" seguido de dígito es un número negativo legítimo; lo que
            # no puede quedar es un "-" abriendo una expresión.
            assert not (limpia.startswith("-") and not limpia[1:2].isdigit()), celda


@pytest.mark.parametrize("veneno", VENENOS)
def test_el_xlsx_no_deja_una_formula_viva(veneno, tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    destino = tmp_path / "x.xlsx"
    exportar.guardar_xlsx(_corrida_con(veneno), destino)
    libro = openpyxl.load_workbook(destino)
    for hoja in libro.worksheets:
        for fila in hoja.iter_rows():
            for celda in fila:
                # `data_type == "f"` es openpyxl diciendo «Excel va a evaluar
                # esto». Es exactamente lo que no puede pasar.
                assert celda.data_type != "f", f"{hoja.title}!{celda.coordinate}"


def test_el_export_directo_no_escribe_fuera_de_su_carpeta():
    """`POST /api/exportar/xlsx` reconstruye la corrida desde el cuerpo del
    pedido, así que el id llega de afuera: con "../../.." el archivo se
    escribía en cualquier ruta a la que llegara el proceso."""
    for id_malo in ["../../../pwned", "..\\..\\pwned", "a/b", "con espacio",
                    "", "x" * 65]:
        malo = Corrida(id=id_malo, dominio="", estado="listo")
        with pytest.raises(ValueError):
            exportar.guardar_xlsx(malo)
        with pytest.raises(ValueError):
            exportar.guardar_csv(malo)


# ---------------------------------------------------------------------------
# SSRF en el proveedor web
# ---------------------------------------------------------------------------
# El dominio lo elige quien usa el programa y el motor lo va a buscar DESDE EL
# SERVIDOR. Sin filtro, pedir la metadata de la nube devolvía sus credenciales
# adentro de `empresa.resumen_sitio`: no era un SSRF ciego, el texto volvía a
# la pantalla.
INTERNOS = [
    "http://127.0.0.1/", "https://127.0.0.1/", "http://localhost/",
    "http://[::1]/", "http://0.0.0.0/",
    "http://169.254.169.254/latest/meta-data/",      # AWS/Azure/GCP
    "http://192.168.1.1/", "http://10.0.0.1/", "http://172.16.0.1/",
]


@pytest.mark.parametrize("url", INTERNOS)
def test_no_se_puede_apuntar_el_motor_a_la_red_interna(url):
    with pytest.raises(ErrorWeb):
        _revisar_destino(url)


@pytest.mark.parametrize("url", [
    "http://http://127.0.0.1/",       # doble esquema: salteaba el forzado a https
    "file:///etc/passwd",
    "gopher://127.0.0.1:70/",
    "ftp://127.0.0.1/",
])
def test_los_esquemas_raros_y_el_doble_esquema_no_pasan(url):
    with pytest.raises(ErrorWeb):
        bajar(url, timeout=3)


def test_un_puerto_que_no_es_de_web_no_pasa():
    """Pedir puertos sueltos contra un host es escanear la red del servidor."""
    for url in ["http://ejemplo.com:22/", "http://ejemplo.com:6379/",
                "http://ejemplo.com:8810/"]:
        with pytest.raises(ErrorWeb):
            _revisar_destino(url)


def test_un_servicio_interno_de_verdad_no_se_puede_leer():
    """El PoC completo: se levanta un servicio interno con un secreto y se
    intenta llegar a él por el mismo camino que usa la fase 1."""
    class Mano(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<title>SECRETO_INTERNO=no-deberias-ver-esto</title>")

        def log_message(self, *a):
            pass

    servidor = socketserver.TCPServer(("127.0.0.1", 0), Mano)
    puerto = servidor.server_address[1]
    hilo = threading.Thread(target=servidor.serve_forever, daemon=True)
    hilo.start()
    try:
        for url in (f"http://127.0.0.1:{puerto}/",
                    f"http://localhost:{puerto}/",
                    f"http://http://127.0.0.1:{puerto}/"):
            with pytest.raises(ErrorWeb):
                bajar(url, timeout=3)
    finally:
        servidor.shutdown()
        servidor.server_close()


# ---------------------------------------------------------------------------
# La web pública: lo que un visitante sin sesión puede hacerle al servidor
# ---------------------------------------------------------------------------
@pytest.fixture
def web_publica(monkeypatch):
    """La API como corre en Vercel: sin estado y sin contraseña."""
    from fastapi.testclient import TestClient

    from cliente_ia import modelos
    from webapp.backend import api

    monkeypatch.setattr(api, "SIN_ESTADO", True)
    monkeypatch.setattr(api, "CUPO_GRATIS", 1)
    api._cupo_por_ip.clear()
    api._cupo_por_email.clear()
    monkeypatch.setattr(api.pipeline, "ejecutar",
                        lambda dominio, **kw: modelos.Corrida(
                            id="seg002", dominio=dominio, estado="listo"))
    yield api, TestClient(api.app)
    api._cupo_por_ip.clear()
    api._cupo_por_email.clear()


def test_escribir_el_correo_del_dueno_no_regala_la_ia_del_servidor(
        web_publica, monkeypatch):
    """El correo del dueño está publicado en la portada. Con sólo escribirlo
    en el formulario, cualquiera corría la IA con la clave del SERVIDOR las
    veces que quisiera: la factura la paga el dueño."""
    api, cliente = web_publica
    monkeypatch.setenv("ANTHROPIC_API_KEY", "clave-de-prueba-del-test")
    pedido = {"dominio": "ejemplo.com", "modo": "llm", "prospectos": 5,
              "email": api.OWNER_EMAIL}
    assert cliente.post("/api/corridas", json=pedido).status_code == 200
    assert cliente.post("/api/corridas", json=pedido).status_code == 402
    # El dueño de verdad entra con su código, que no es público.
    monkeypatch.setenv("MVCLIENTE_OWNER", "codigo-de-prueba-del-test")
    assert cliente.post("/api/corridas", json=pedido, headers={
        "X-MV-Owner": "codigo-de-prueba-del-test"}).status_code == 200


def test_la_web_publica_no_conecta_a_la_red_interna(web_publica, monkeypatch):
    """El host del correo, el de LinkedIn y el de Copilot los escribe el
    visitante y se conecta el servidor, que devolvía el error tal cual: era
    un escáner de su red interna."""
    import imaplib
    import smtplib
    import urllib.request

    api, cliente = web_publica

    def _no_conectar(*a, **k):
        raise AssertionError("se conectó a la red interna")

    for modulo, nombre in ((smtplib, "SMTP"), (smtplib, "SMTP_SSL"),
                           (imaplib, "IMAP4"), (imaplib, "IMAP4_SSL"),
                           (urllib.request, "urlopen")):
        monkeypatch.setattr(modulo, nombre, _no_conectar)
    monkeypatch.setattr(api.metricas, "mensajes_rastreables",
                        lambda programa="": {"<x@mvcia>": {}})

    casilla = {"host": "127.0.0.1", "usuario": "a@b.com", "clave": "x"}
    correo = {"para": "a@b.com", "asunto": "x", "cuerpo": "x"}
    linkedin = {"dsn": "169.254.169.254:80", "api_key": "x" * 8,
                "account_id": "cuenta"}
    pedidos = [
        ("/api/enviar", {"smtp": casilla, "correos": [correo]}),
        ("/api/respuestas", {"imap": casilla}),
        ("/api/automatizar", {"linkedin": linkedin, "linkedin_mensajes": [
            {"destinatario": "alguien", "texto": "hola"}]}),
        ("/api/analisis", {"precio": 1, "clave_ia": "x" * 20,
                           "proveedor_ia": "copilot",
                           "endpoint_ia": "https://127.0.0.1:9001/"}),
        ("/api/corridas", {"dominio": "ejemplo.com", "modo": "llm",
                           "clave_ia": "x" * 20, "proveedor_ia": "copilot",
                           "endpoint_ia": "https://10.0.0.5/"}),
    ]
    for ruta, cuerpo in pedidos:
        r = cliente.post(ruta, json=cuerpo)
        assert r.status_code == 422, (ruta, r.status_code, r.text)
        assert "interna" in r.json()["detail"], (ruta, r.text)


def test_el_programa_instalado_si_puede_usar_un_correo_de_la_red_interna(
        monkeypatch):
    """Instalado, la red es la del usuario: un servidor de correo en la LAN es
    lo normal en una empresa y tiene que seguir andando."""
    from webapp.backend import api
    monkeypatch.setattr(api, "SIN_ESTADO", False)
    api._exigir_host_publico("127.0.0.1")


def test_en_la_web_publica_los_redirects_a_la_red_interna_se_cortan():
    """Un host público puede contestar 302 a 127.0.0.1: en la web, TODA
    conexión saliente revisa a dónde la mandan."""
    import subprocess
    import sys
    guion = ("import urllib.request;"
             "from webapp.backend import api;"
             "from cliente_ia.proveedores import web;"
             "assert urllib.request._opener is web.abridor_vigilado")
    import os
    r = subprocess.run([sys.executable, "-c", guion], capture_output=True,
                       text=True, timeout=120,
                       env={**os.environ, "MVCLIENTE_SIN_ESTADO": "1"})
    assert r.returncode == 0, r.stderr


def test_adivinar_el_numero_de_pago_no_entrega_la_licencia_de_otro(monkeypatch):
    """Los números de pago de MercadoPago son correlativos. Alcanzaba con
    probarlos para llevarse la clave Y el correo de un comprador."""
    import io
    import json

    from fastapi.testclient import TestClient

    from webapp.backend import api

    monkeypatch.setenv("MVCLIENTE_LICENCIA_SECRETO", "secreto-de-prueba-del-test")
    monkeypatch.setenv("MERCADOPAGO_ACCESS_TOKEN", "TEST-token")
    monkeypatch.setattr(api, "_avisar_intento_de_compra", lambda *a: None)
    enviado: dict = {}

    def _mercadopago(peticion, timeout=0):
        if "/checkout/preferences" in peticion.full_url:
            enviado.update(json.loads(peticion.data))
            return io.BytesIO(b'{"init_point": "https://mp.example/pagar"}')
        return io.BytesIO(json.dumps({
            "status": "approved", "transaction_amount": 6000.0,
            "external_reference": enviado["external_reference"],
            "payer": {"email": "comprador@empresa.com"}}).encode())

    monkeypatch.setattr("urllib.request.urlopen", _mercadopago)
    cliente = TestClient(api.app)
    assert cliente.post("/api/checkout", json={}).status_code == 200
    ref = enviado["back_urls"]["success"].split("ref=")[1]
    assert len(ref) == 32

    for intento in ({}, {"ref": "0" * 32}, {"ref": "ñ"}):
        r = cliente.post("/api/pago/licencia",
                         json={"payment_id": "1234567890", **intento})
        assert r.status_code == 403, r.text
        assert "comprador@" not in r.text
    r = cliente.post("/api/pago/licencia",
                     json={"payment_id": "1234567890", "ref": ref})
    assert r.status_code == 200 and r.json()["clave"]


def test_la_portada_manda_la_referencia_de_la_compra():
    """Sin esto, el comprador legítimo se quedaría sin su clave."""
    from cliente_ia import rutas
    for idioma in ("", "en/", "pt/"):
        html = (rutas.RAIZ / "landing" / idioma / "index.html").read_text("utf-8")
        assert 'payment_id: pid, ref: p.get("ref")' in html, idioma
    fuentes = rutas.RAIZ / "webapp" / "frontend" / "src"
    assert "payment_id: paymentId, ref }" in (fuentes / "api.js").read_text("utf-8")
    assert "pagoLicencia(paymentId, ref)" in (
        fuentes / "componentes" / "PagoConfirmado.jsx").read_text("utf-8")


def test_los_workflows_no_entregan_la_llave_ni_mergean_forks():
    from cliente_ia import rutas
    flujos = rutas.RAIZ / ".github" / "workflows"
    # El APK owner lleva el código de dueño en texto: nunca con el repo público.
    assert "if: github.event.repository.private" in (
        flujos / "apk_owner.yml").read_text("utf-8")
    # Un fork puede cambiar el código DESPUÉS de que se puso la etiqueta.
    assert "select(.isCrossRepository | not)" in (
        flujos / "automerge.yml").read_text("utf-8")
