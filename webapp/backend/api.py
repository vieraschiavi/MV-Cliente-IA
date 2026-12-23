"""
MV Cliente IA · backend (FastAPI)
==================================
Expone el motor de `cliente_ia` y sirve el build de React. Es el mismo
proceso en los tres empaquetados: en la nube detrás de un dominio, dentro
del instalador de PC (lo levanta Electron en 127.0.0.1) y dentro del APK
(lo levanta el WebView contra el servidor configurado).

Correr en desarrollo:

    python -m uvicorn webapp.backend.api:app --port 8810 --reload

Autenticación
-------------
Si existe la variable `MVCLIENTE_PASSWORD`, la API exige el encabezado
`Authorization: Bearer <token>` y el token se saca de `POST /api/auth/login`.
Si no existe, la API queda abierta: es el modo con el que corre el
instalador de PC, donde el servidor escucha sólo en 127.0.0.1 y poner una
contraseña para hablar con tu propia máquina no protege de nada. **Para un
despliegue expuesto a internet la variable es obligatoria** — sin ella,
cualquiera que llegue al puerto puede lanzar corridas.

Dos modos de ejecución
----------------------
- **Con estado** (servidor propio, instalador de PC, APK apuntando a tu
  servidor): las corridas se ejecutan en un pool de hilos y van guardando el
  avance después de cada fase, así que el frontend consulta el estado mientras
  corren (`GET /api/corridas/{id}`) y el historial queda en disco.
- **Sin estado** (Vercel y cualquier serverless): no hay disco compartido ni
  hilos que sobrevivan a la respuesta, así que `POST /api/corridas` ejecuta la
  corrida en la misma petición y la devuelve entera. No hay historial ni
  sondeo, y el modo de investigación con IA queda deshabilitado porque no
  entra en el tiempo de la función. Se detecta solo (`VERCEL`) o se fuerza con
  `MVCLIENTE_SIN_ESTADO=1`.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import queue as colas
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from cliente_ia import (
    __version__,
    almacen,
    almacen_kv,
    exportar,
    geo,
    licencia,
    metricas,
    modelos,
    pipeline,
    proveedores,
    redes,
    rutas,
)
from cliente_ia.modelos import Corrida
from cliente_ia.proveedores import web as proveedor_web

# Cuántas corridas pueden estar en vuelo a la vez. Cada una es corta (el modo
# demo son milisegundos; el modo LLM, minutos), pero sin tope un cliente que
# apreta el botón diez veces deja el proceso sin hilos.
MAX_CORRIDAS_PARALELAS = 4
TTL_TOKEN = 12 * 3600

# En serverless (Vercel) no hay disco compartido ni hilos que sobrevivan a la
# respuesta: la corrida se ejecuta EN LA MISMA petición y vuelve entera en el
# cuerpo, sin sondeo. El frontend detecta ese caso y no consulta el avance.
SIN_ESTADO = rutas.en_serverless()

# En la web pública, ninguna conexión saliente sigue una redirección hacia la
# red interna: `_exigir_host_publico` mira el host que escribió el visitante,
# pero ese host puede contestar 302 a 127.0.0.1.
if SIN_ESTADO:
    urllib.request.install_opener(proveedor_web.abridor_vigilado)

# El `maxDuration` de `vercel.json` (300s) mata la conexión EN SECO si la
# corrida entera no terminó a tiempo — sin aviso, sin cuerpo de respuesta: al
# navegador le llega un error de red genérico ("Failed to fetch" o "network
# error"), indistinguible de un celular con mala señal. Con varias fases de
# por medio, cada una con uno o más pedidos de IA de hasta 180s, la suma pasa
# los 300s más seguido de lo que parece — sobre todo con modelos de
# razonamiento. Este presupuesto (bien por debajo del maxDuration, para dejar
# margen a la lectura del sitio y al resto del trabajo sin IA) hace que
# `ProveedorLLM` corte ANTES, con un error prolijo que el pipeline ya sabe
# convertir en `corrida.estado = "error"` — en vez de que Vercel corte la
# conexión sin decir nada. Pisable por si 300s cambia algún día.
PRESUPUESTO_IA_SERVERLESS = int(os.getenv("MVCLIENTE_PRESUPUESTO_IA", "240"))

# En serverless el modo `llm` sólo se ofrece cuando hay ANTHROPIC_API_KEY:
# sin clave caería en silencio a `web` y el usuario creería que la IA "no
# busca nada" (pasó con el despliegue de Vercel). Con clave sí corre — el
# maxDuration de vercel.json está subido justamente para darle tiempo.
def modos_en_serverless() -> tuple[str, ...]:
    if proveedores.modo_efectivo("llm") == "llm":
        return ("demo", "web", "llm")
    return ("demo", "web")

# Los ÚNICOS orígenes que cruzan de verdad. Electron carga
# `http://127.0.0.1:<puerto>/` y la web se sirve desde su propio dominio: los
# dos son mismo-origen y no pasan por CORS. El APK es el único que cruza —
# el WebView de Capacitor tiene origen `https://localhost` (androidScheme en
# capacitor.config.json) y le pega a un servidor que el usuario configura.
#
# Antes acá decía `*`, y eso convertía al programa instalado en una API
# abierta para CUALQUIER pestaña del navegador: el motor escucha en
# 127.0.0.1, pero una página web maliciosa corre en la misma máquina, así
# que `fetch("http://127.0.0.1:8810/api/corridas")` le devolvía —y con
# `*` el navegador la dejaba LEER— la investigación entera del cliente:
# prospectos, decisores, empresas objetivo. Verificado con curl antes de
# cambiarlo. Escuchar sólo en loopback no defiende de esto; el allowlist sí.
ORIGENES_PERMITIDOS = [
    "https://localhost",        # Capacitor con androidScheme "https" (el actual)
    "http://localhost",         # Capacitor viejo / WebView sin TLS
    "capacitor://localhost",    # iOS y algunas versiones de Android
]

app = FastAPI(title="MV Cliente IA", version=__version__)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGENES_PERMITIDOS, allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE"], allow_headers=["*"],
)

# Los mismos encabezados de seguridad que `vercel.json` le pone a la web,
# pero puestos acá para que también los tenga el programa INSTALADO: ahí no
# hay Vercel delante, es este uvicorn sirviendo el HTML, y hasta ahora salía
# sin ninguno. Importa porque la pantalla de Correos previsualiza en un
# iframe HTML que redactó un modelo, y las fichas muestran texto traído de
# sitios ajenos: si algo de eso trae un <script>, el CSP es lo que lo frena.
#
# `unsafe-inline` en style y script no es un descuido: Vite emite el módulo
# con un pequeño inline y los componentes usan `style=`. Es el mismo CSP que
# ya corre en producción hace meses, así que no rompe nada conocido.
_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; "
        "font-src 'self' data:; media-src 'self'; connect-src 'self'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; "
        "frame-ancestors 'self'")
_SEGURIDAD = {
    "Content-Security-Policy": _CSP,
    "X-Content-Type-Options": "nosniff",
    # Redundante con `frame-ancestors`, pero los WebView viejos de Android
    # entienden éste y no el CSP.
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "geolocation=(), camera=(), microphone=(), payment=(), usb=()",
}


@app.middleware("http")
async def encabezados_de_seguridad(request: Request, call_next):
    respuesta = await call_next(request)
    for clave, valor in _SEGURIDAD.items():
        respuesta.headers.setdefault(clave, valor)
    return respuesta

_ejecutor = ThreadPoolExecutor(max_workers=MAX_CORRIDAS_PARALELAS,
                              thread_name_prefix="autogtm")
_lock = threading.Lock()
_en_curso: set[str] = set()


# ---------------------------------------------------------------------------
# Cupo gratis del despliegue web
# ---------------------------------------------------------------------------
# En la web pública las búsquedas REALES («leer mi sitio» e IA) son una
# prueba: 3 gratis y después se compra el programa. La demo sintética no
# descuenta — es la vidriera. El dueño queda exento con el código de
# `MVCLIENTE_OWNER` (variable en Vercel + Configuración de la app).
#
# El conteo va en una cookie firmada (sirve entre instancias serverless
# porque el secreto es determinista) más un mapa por IP como refuerzo dentro
# de cada instancia caliente. No es un candado criptográfico contra alguien
# decidido a borrarla — es el aviso honesto de dónde termina lo gratis.
CUPO_GRATIS = int(os.getenv("MVCLIENTE_CUPO_GRATIS", "3"))
_COOKIE_CUPO = "mv_cupo"
_cupo_por_ip: dict[str, int] = {}
# Las búsquedas reales piden además un correo: suma una dimensión más al
# conteo (cookie + IP + correo) y deja un dato de contacto del interesado.
# El correo del dueño queda exento — atención: es un dato público, así que
# es una cortesía para el dueño, no un candado; el candado de verdad sigue
# siendo el código MVCLIENTE_OWNER.
OWNER_EMAIL = os.getenv("MVCLIENTE_OWNER_EMAIL", "vieraschiavi@gmail.com").lower()
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")
_cupo_por_email: dict[str, int] = {}


def _es_owner_email(email: str) -> bool:
    return bool(OWNER_EMAIL) and hmac.compare_digest(email.strip().lower(),
                                                     OWNER_EMAIL)


_avisado_secreto_cupo_debil = False


def _secreto_cupo() -> bytes:
    owner, password = os.getenv("MVCLIENTE_OWNER", ""), os.getenv("MVCLIENTE_PASSWORD", "")
    if not owner and not password:
        # Sin ninguna de las dos, el secreto queda en la constante fija de
        # abajo, que es pública (este repo es público). Cualquiera podría
        # forjar una cookie `usadas=0` válida para siempre — no compromete
        # pagos ni licencias, sólo el conteo del cupo gratis, pero es barato
        # de evitar con cualquiera de las dos variables. Se avisa UNA vez
        # por proceso para que se note en los logs sin inundarlos.
        global _avisado_secreto_cupo_debil
        if not _avisado_secreto_cupo_debil:
            _avisado_secreto_cupo_debil = True
            print("[cupo] MVCLIENTE_OWNER y MVCLIENTE_PASSWORD están vacías: "
                  "la cookie de cupo gratis usa un secreto público y "
                  "cualquiera puede forjarla. Configurá una de las dos.",
                  flush=True)
    base = "mv-cupo-v1" + owner + password
    return hashlib.sha256(base.encode()).digest()


def _firmar_cupo(n: int) -> str:
    mac = hmac.new(_secreto_cupo(), str(n).encode(), hashlib.sha256).hexdigest()
    return f"{n}.{mac}"


def _ip_de(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "?"


def _es_owner(request: Request) -> bool:
    owner = os.getenv("MVCLIENTE_OWNER", "")
    return bool(owner) and hmac.compare_digest(
        request.headers.get("x-mv-owner", ""), owner)


def _licencia_activa(clave: str) -> bool:
    """¿La clave que mandó el cliente es una licencia válida y sin vencer?

    Es lo que hace que el APK (y la web) de un COMPRADOR funcionen igual que
    el programa de PC. Sin esto, quien pagaba y usaba el celular seguía
    contra el cupo gratis: la licencia sólo la entendía la copia instalada,
    porque `POST /api/licencia` guarda estado en disco y en serverless
    contesta 400.

    Acá no se guarda nada: la clave viene firmada con HMAC sobre el secreto
    del servidor y se verifica en cada pedido, igual que la clave de IA. Sin
    `MVCLIENTE_LICENCIA_SECRETO` en el entorno, `licencia.verificar` devuelve
    `ok: False` y esto no desbloquea nada — falla cerrado, que es lo que
    corresponde cuando lo que está en juego es el cobro.
    """
    if not (clave or "").strip():
        return False
    try:
        return bool(licencia.verificar(clave)["ok"])
    except Exception:                                # noqa: BLE001
        # Una clave malformada no puede tumbar la corrida: se trata como
        # "no tiene licencia" y sigue el camino del cupo gratis.
        return False


def _cupo_usado(request: Request) -> int:
    de_cookie = 0
    crudo = request.cookies.get(_COOKIE_CUPO, "")
    try:
        n, mac = crudo.split(".", 1)
        if hmac.compare_digest(mac, hmac.new(_secreto_cupo(), n.encode(),
                                             hashlib.sha256).hexdigest()):
            de_cookie = max(0, int(n))
    except (ValueError, AttributeError):
        pass
    return max(de_cookie, _cupo_por_ip.get(_ip_de(request), 0))


def _poner_cookie_cupo(respuesta: Response, n: int) -> None:
    respuesta.set_cookie(_COOKIE_CUPO, _firmar_cupo(n),
                         max_age=365 * 24 * 3600, samesite="lax")


# ---------------------------------------------------------------------------
# Autenticación
# ---------------------------------------------------------------------------
def _password() -> str:
    return os.getenv("MVCLIENTE_PASSWORD", "")


def auth_activa() -> bool:
    return bool(_password())


def _secreto_sesion() -> bytes:
    # Determinista a partir de la contraseña, NO aleatorio por proceso: en
    # Vercel cada invocación puede caer en una instancia nueva (cold start),
    # así que un `secrets.token_bytes()` a nivel de módulo firmaba con un
    # secreto propio de ESA instancia — un token válido emitido por una
    # instancia daba 401 en la siguiente aunque no hubiera vencido. Mismo
    # patrón que `_secreto_cupo()`, que sí es determinista a propósito.
    return hashlib.sha256(("mv-sesion-v1" + _password()).encode()).digest()


def _firmar(vence: int) -> str:
    mac = hmac.new(_secreto_sesion(), str(vence).encode(), hashlib.sha256).hexdigest()
    return f"{vence}.{mac}"


def _token_valido(token: str) -> bool:
    try:
        crudo, mac = token.split(".", 1)
        vence = int(crudo)
    except (ValueError, AttributeError):
        return False
    if vence < time.time():
        return False
    return hmac.compare_digest(mac, hmac.new(_secreto_sesion(), crudo.encode(),
                                             hashlib.sha256).hexdigest())


def requiere_auth(authorization: str = Header(default="")) -> None:
    if not auth_activa():
        return
    token = authorization.removeprefix("Bearer ").strip()
    if not _token_valido(token):
        raise HTTPException(status_code=401, detail="Sesión vencida o token inválido")


class LoginIn(BaseModel):
    password: str


@app.post("/api/auth/login")
def login(datos: LoginIn):
    if not auth_activa():
        return {"token": "", "auth": False}
    # compare_digest evita que el tiempo de respuesta filtre cuántos
    # caracteres de la contraseña son correctos.
    if not hmac.compare_digest(datos.password, _password()):
        raise HTTPException(status_code=401, detail="Contraseña incorrecta")
    return {"token": _firmar(int(time.time()) + TTL_TOKEN), "auth": True}


@app.get("/api/auth/estado")
def estado_auth():
    return {"auth": auth_activa(), "version": __version__}


# ---------------------------------------------------------------------------
# Catálogos
# ---------------------------------------------------------------------------
@app.get("/api/salud")
def salud():
    return {"ok": True, "version": __version__,
            "modos": list(modos_en_serverless() if SIN_ESTADO else proveedores.MODOS),
            "sin_estado": SIN_ESTADO,
            "modo_llm_disponible": proveedores.modo_efectivo("llm") == "llm"}


@app.get("/api/cupo")
def cupo(request: Request, email: str = ""):
    """Cuántas búsquedas reales gratis quedan en este navegador/IP/correo.
    `pide_email` le dice a la interfaz que el campo de correo es obligatorio
    para lanzar una búsqueda real."""
    if not SIN_ESTADO:
        return {"aplica": False, "gratis": 0, "usadas": 0, "owner": False,
                "pide_email": False}
    owner = _es_owner(request) or _es_owner_email(email)
    correo = email.strip().lower()
    usadas = max(_cupo_usado(request), _cupo_por_email.get(correo, 0))
    return {"aplica": True, "gratis": CUPO_GRATIS,
            "usadas": min(usadas, CUPO_GRATIS),
            "owner": owner, "pide_email": True}


# ---------------------------------------------------------------------------
# Pago (MercadoPago, mismo esquema que MV Kobra AI)
# ---------------------------------------------------------------------------
# El botón de la landing hace POST acá; el backend crea la preferencia con el
# token del dueño (variable MERCADOPAGO_ACCESS_TOKEN en el servidor) y
# devuelve la URL de pago. La plata cae directo en la cuenta de MercadoPago
# del dueño — nunca pasa por acá. Precio de referencia en dólares, se cobra
# en pesos uruguayos, igual que Kobra.
PLANES = {
    "licencia": {
        "titulo": "MV Cliente IA · Licencia completa (PC + Android)",
        "usd": int(os.getenv("MVCLIENTE_PRECIO_USD", "149")),
        "uyu": int(os.getenv("MVCLIENTE_PRECIO_UYU", "6000")),
    },
}


class CheckoutIn(BaseModel):
    plan: str = "licencia"


# Cuánto tiempo se calla el aviso de "alguien apretó Comprar" DESPUÉS de haber
# avisado una vez. Sin esto, alguien que dude y clickee cuatro veces —o un
# bot que golpee el endpoint— te llena la casilla de un mismo evento repetido.
# El primer click de cada racha es el que importa: es el que te dice "andá a
# prender el Pro"; los siguientes ya lo sabés.
AVISO_COMPRA_SILENCIO_S = int(os.getenv("MVCLIENTE_AVISO_COMPRA_SILENCIO_S", "1800"))
# `None`, no 0.0: `time.monotonic()` también arranca cerca de cero al iniciar
# el proceso, así que un sentinel en 0.0 se leía como "avisé hace un instante"
# durante los primeros ~30 minutos de vida del servidor — el primer click de
# cada arranque se tragaba en silencio. Lo encontró el test, no la lectura.
_ultimo_aviso_compra: float | None = None


def _avisar_intento_de_compra(plan: dict, clave_plan: str, origen: str) -> None:
    """Un correo al dueño en el momento en que alguien APRIETA «Comprar», no
    cuando el pago se confirma. Es la señal para prender Vercel Pro en el
    proyecto justo antes de que llegue tráfico real — no antes (no se paga
    especulativamente en los 10 proyectos) ni después (no se pierde la venta
    por estar en Hobby cuando entra el comprador).

    Nunca bloquea el checkout: si el aviso falla, el cliente igual llega a
    MercadoPago. Perder un correo de aviso es aceptable; perder una venta por
    un SMTP caído no lo es.
    """
    global _ultimo_aviso_compra
    import time as _time
    ahora = _time.monotonic()
    if _ultimo_aviso_compra is not None and ahora - _ultimo_aviso_compra < AVISO_COMPRA_SILENCIO_S:
        return
    if not (SMTP_SERVIDOR["host"] and SMTP_SERVIDOR["usuario"]):
        return
    _ultimo_aviso_compra = ahora
    try:
        from email.message import EmailMessage
        msg = EmailMessage()
        msg["Subject"] = f"MV Cliente IA: alguien apretó Comprar ({clave_plan})"
        msg["From"] = SMTP_SERVIDOR["usuario"]
        msg["To"] = OWNER_EMAIL
        msg.set_content(
            f"Alguien inició un checkout de «{plan['titulo']}» "
            f"(US$ {plan['usd']} / $U {plan['uyu']}) desde {origen or 'origen desconocido'}.\n\n"
            f"Todavía no pagó: esto es el click en «Comprar», antes de MercadoPago. "
            f"Es el momento de habilitar Vercel Pro en este proyecto si lo tenías "
            f"apagado para no pagarlo sin ventas.\n\n"
            f"No se manda otro aviso como este en los próximos "
            f"{AVISO_COMPRA_SILENCIO_S // 60} minutos, para no inundar la casilla "
            f"si la misma persona clickea varias veces.")
        servidor = _conectar_smtp(SmtpIn(**SMTP_SERVIDOR))
        try:
            servidor.send_message(msg)
        finally:
            servidor.quit()
    except Exception as e:                               # noqa: BLE001
        print(f"[checkout] no se pudo avisar el intento de compra: "
              f"{type(e).__name__}", flush=True)


@app.post("/api/checkout")
def checkout(datos: CheckoutIn, request: Request):
    plan = PLANES.get(datos.plan)
    if plan is None:
        raise HTTPException(404, f"Plan desconocido: {datos.plan}")
    token = os.getenv("MERCADOPAGO_ACCESS_TOKEN", "")
    if not token:
        raise HTTPException(503,
            "El pago todavía no está configurado en este servidor. "
            "Escribinos a vieraschiavi@gmail.com y lo resolvemos a mano.")

    _avisar_intento_de_compra(
        plan, datos.plan,
        request.headers.get("origin") or request.headers.get("host", ""))

    origen = request.headers.get("origin") or f"https://{request.headers.get('host', '')}"
    # Una referencia al azar por compra: vuelve en el enlace del comprador y
    # queda guardada en el pago. Ver `licencia_por_pago`.
    ref = secrets.token_hex(16)
    cuerpo = {
        "items": [{"title": plan["titulo"], "quantity": 1,
                   "unit_price": float(plan["uyu"]), "currency_id": "UYU"}],
        # `payment_id` en la vuelta: es lo que convierte el pago en la clave,
        # sin que el servidor tenga que guardar NADA (ver `/api/pago/licencia`).
        # MercadoPago lo agrega solo a la URL de éxito, pero se pide explícito
        # para no depender de ese comportamiento.
        "back_urls": {"success": f"{origen}/?pago=ok&ref={ref}",
                      "pending": f"{origen}/?pago=pendiente",
                      "failure": f"{origen}/?pago=error"},
        "auto_return": "approved",
        "statement_descriptor": "MV CLIENTE IA",
        # Para poder comprobar después que el pago es POR ESTO y no por otra
        # cosa cobrada con la misma cuenta.
        "external_reference": f"mvcliente:{datos.plan}:{ref}",
    }
    peticion = urllib.request.Request(
        "https://api.mercadopago.com/checkout/preferences",
        data=json.dumps(cuerpo).encode(),
        headers={"Authorization": f"Bearer {token}",
                 "content-type": "application/json"})
    try:
        with urllib.request.urlopen(peticion, timeout=20) as r:
            d = json.load(r)
    except Exception as e:                              # noqa: BLE001
        raise HTTPException(502, f"MercadoPago no respondió: {e}") from e
    url = d.get("init_point") or d.get("sandbox_init_point")
    if not url:
        raise HTTPException(502, "MercadoPago no devolvió la URL de pago")
    return {"url": url}


# Cuántos meses dura la licencia que se emite al pagar.
MESES_LICENCIA = int(os.getenv("MVCLIENTE_MESES_LICENCIA", "12"))


class PagoIn(BaseModel):
    # El id que MercadoPago pone en la URL de vuelta. Es el comprobante.
    payment_id: str = Field(default="", max_length=64)
    # La referencia al azar que `checkout` puso en el enlace de vuelta.
    ref: str = Field(default="", max_length=64)


def _licencia_de_pago(pid: str, ref: str | None = None) -> dict:
    """Verifica un pago contra MercadoPago y devuelve la licencia que le toca.

    Es el corazón compartido por los DOS caminos que entregan una licencia: el
    comprador que vuelve a `/?pago=ok` (`/api/pago/licencia`) y la notificación
    que manda MercadoPago cuando el pago se aprueba (`/api/webhook/mercadopago`).
    Uno solo no alcanza — ver el docstring del webhook.

    `ref` es la referencia que trae el navegador; `None` = no se exige (el
    webhook, que ya viene firmado por MercadoPago).
    """
    if not pid.isdigit():
        raise HTTPException(422, "Falta el número de pago de MercadoPago.")

    token = os.getenv("MERCADOPAGO_ACCESS_TOKEN", "")
    if not token:
        raise HTTPException(503, "El pago no está configurado en este servidor.")

    peticion = urllib.request.Request(
        f"https://api.mercadopago.com/v1/payments/{pid}",
        headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(peticion, timeout=20) as r:
            pago = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise HTTPException(404, "Ese número de pago no existe.") from e
        raise HTTPException(502, f"MercadoPago respondió {e.code}") from e
    except Exception as e:                              # noqa: BLE001
        raise HTTPException(502, "No se pudo consultar el pago.") from e

    estado = pago.get("status")
    if estado != "approved":
        # 402 y no 400: el cliente no hizo nada mal, el pago todavía no está.
        raise HTTPException(402,
            "El pago figura como «{}». Cuando MercadoPago lo apruebe, "
            "volvé a intentar desde el enlace de vuelta.".format(estado or "?"))

    plan = PLANES["licencia"]
    pagado = float(pago.get("transaction_amount") or 0)
    if pagado + 0.01 < float(plan["uyu"]):
        raise HTTPException(402, "El monto pagado no cubre la licencia.")

    referencia = str(pago.get("external_reference") or "")
    if not referencia.startswith("mvcliente:"):
        raise HTTPException(422, "Ese pago no corresponde a este producto.")
    # `mvcliente:<plan>:<ref>`. Los pagos anteriores a la referencia no traen
    # la tercera parte y siguen canjeándose como antes.
    guardada = referencia.split(":", 2)[2] if referencia.count(":") >= 2 else ""
    if ref is not None and guardada and not hmac.compare_digest(
            guardada.encode(), ref.encode()):
        raise HTTPException(403,
            "Falta la referencia de la compra. Abrí el enlace completo con el "
            "que volviste de MercadoPago, o buscá la clave en tu correo.")

    correo = str((pago.get("payer") or {}).get("email") or "").strip().lower()
    if not _EMAIL_RE.match(correo):
        raise HTTPException(502, "El pago no trae el correo del comprador.")

    # Se ancla el vencimiento a CUÁNDO MERCADOPAGO APROBÓ EL PAGO, no a
    # "ahora": este endpoint no guarda estado (Vercel), así que si el
    # comprador pierde la clave y vuelve a pedirla con el MISMO payment_id
    # meses después, tiene que salir la MISMA clave (o una con la misma
    # fecha de vencimiento) — no una licencia nueva de MESES_LICENCIA a
    # partir de ESE segundo pedido. Sin este anclaje, reclamar el mismo pago
    # una vez por año renovaba la licencia gratis para siempre.
    desde = None
    try:
        aprobado = str(pago.get("date_approved") or "")
        if aprobado:
            desde = datetime.fromisoformat(aprobado)
    except ValueError:
        desde = None  # fecha con un formato inesperado: se cae a "ahora"

    try:
        clave = licencia.emitir(correo, meses=MESES_LICENCIA, desde=desde)
    except ValueError as e:
        # Falta MVCLIENTE_LICENCIA_SECRETO: el servidor no puede FIRMAR. Se
        # dice claro en vez de devolver una clave que después no valide.
        raise HTTPException(503,
            "El servidor no puede emitir licencias todavía. Escribinos y te "
            "la mandamos a mano.") from e

    print(f"[licencia] emitida por pago {pid} a {correo} "
          f"por {MESES_LICENCIA} meses", flush=True)
    datos_clave = licencia.verificar(clave)
    return {"clave": clave, "email": correo, "vence": datos_clave.get("vence", "")}


@app.post("/api/pago/licencia")
def licencia_por_pago(datos: PagoIn):
    """Devuelve la clave de licencia del comprador a cambio de su `payment_id`.

    Cierra el agujero que hacía que pagar no sirviera de nada: hasta acá, el
    cliente pagaba, MercadoPago lo devolvía a `/?pago=ok` y ahí terminaba
    todo — no había webhook, no se emitía ninguna clave y tenía que escribir
    un correo a mano para que le mandaran una.

    Por qué el `payment_id` y no un webhook con base de datos: este backend
    corre sin estado (Vercel), así que no hay dónde guardar "fulano pagó".
    Pero no hace falta — el pago YA está guardado, en MercadoPago. El
    `payment_id` es el comprobante, se verifica contra su API con el token
    del dueño y de ahí sale todo: si está aprobado, cuánto se pagó y el
    correo del comprador. Como no se guarda nada, además funciona si el
    cliente pierde la clave: vuelve a pedirla con el mismo id.

    Cuatro controles, y los cuatro importan:
      · el pago tiene que estar APROBADO (no pendiente ni rechazado),
      · por el monto del plan (si no, se paga $1 de otra cosa y se pide la
        licencia con ese id),
      · y con nuestra `external_reference` (que sea un pago de ESTE producto
        y no otro cobro de la misma cuenta de MercadoPago),
      · y pedido por quien compró: los números de pago son correlativos, así
        que solos no prueban nada. Sin la referencia al azar del enlace de
        vuelta, probar números entregaba la clave y el correo de otro.
    """
    return _licencia_de_pago(datos.payment_id.strip(), datos.ref.strip())


def _firma_webhook_valida(request: Request, pid: str, secreto: str) -> bool:
    """Comprueba el `x-signature` de MercadoPago.

    MercadoPago manda `x-signature: ts=<epoch>,v1=<hmac>` y `x-request-id`. El
    HMAC-SHA256 se calcula, con la clave secreta de la integración, sobre la
    plantilla exacta `id:<data.id>;request-id:<x-request-id>;ts:<ts>;` — con
    el id en minúsculas y los punto y coma finales incluidos. Está así en la
    documentación de MercadoPago; el orden y los separadores no son
    negociables porque del otro lado se arma igual.
    """
    firma = request.headers.get("x-signature", "")
    partes = dict(
        p.split("=", 1) for p in firma.split(",") if "=" in p)
    ts, v1 = partes.get("ts", "").strip(), partes.get("v1", "").strip()
    if not ts or not v1:
        return False
    plantilla = (f"id:{pid.lower()};"
                 f"request-id:{request.headers.get('x-request-id', '')};"
                 f"ts:{ts};")
    esperado = hmac.new(secreto.encode(), plantilla.encode(),
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, v1)


def _mandar_licencia_al_comprador(correo: str, clave: str, vence: str) -> bool:
    """Le manda la clave al que pagó. Devuelve si salió de verdad.

    Usa el SMTP del SERVIDOR (el del dueño), no el del usuario: es un correo
    del negocio, no de una campaña.
    """
    if not (SMTP_SERVIDOR["host"] and SMTP_SERVIDOR["usuario"]):
        return False
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["Subject"] = "Tu licencia de MV Cliente IA"
    msg["From"] = SMTP_SERVIDOR["usuario"]
    msg["To"] = correo
    msg.set_content(
        "¡Gracias por tu compra!\n\n"
        "Esta es tu clave de licencia:\n\n"
        f"    {clave}\n\n"
        f"Vence: {vence}\n\n"
        "Cómo usarla: abrí el programa, entrá a Configuración → Licencia, "
        "pegala y guardá. Se activa una sola vez y después funciona sin "
        "conexión. La misma clave sirve para la app de PC, la edición sin "
        ".exe y el Android.\n\n"
        "Guardá este correo: si perdés la clave, es la forma más rápida de "
        "recuperarla.\n")
    servidor = _conectar_smtp(SmtpIn(**SMTP_SERVIDOR))
    try:
        servidor.send_message(msg)
    finally:
        servidor.quit()
    return True


@app.post("/api/webhook/mercadopago")
async def webhook_mercadopago(request: Request):
    """MercadoPago avisa acá cuando un pago cambia de estado.

    POR QUÉ HACE FALTA, si ya está `/api/pago/licencia`. Ese endpoint depende
    de que el comprador VUELVA al sitio con su `payment_id` en la URL. Eso
    cubre el camino feliz —tarjeta aprobada al instante y `auto_return`— y
    nada más. Los dos casos que se perdían son justamente los del mercado
    para el que está hecho el producto:

      · Pagos que se aprueban DESPUÉS: en Uruguay, Abitab y Redpagos; en
        Argentina, Rapipago y Pago Fácil; y las transferencias en cualquier
        lado. El comprador paga en efectivo en un local y MercadoPago aprueba
        horas más tarde. Para entonces ya cerró el navegador: nunca hubo una
        vuelta a `/?pago=ok`, así que nunca se emitió la clave. Pagó y no
        recibió nada.
      · El que cierra la pestaña antes de que termine la redirección.

    Con esto, la licencia sale igual y le llega por correo sin que nadie tenga
    que hacer nada. `/api/pago/licencia` se queda como está: es el camino
    inmediato y además el que le permite recuperar la clave si la pierde.

    SIEMPRE responde 200 salvo firma inválida. MercadoPago reintenta ante
    cualquier otra respuesta, y un reintento eterno por un pago rechazado (que
    nunca va a dar licencia) no le sirve a nadie: se registra y se corta.
    """
    secreto = os.getenv("MERCADOPAGO_WEBHOOK_SECRET", "")
    if not secreto:
        # Sin secreto no hay forma de saber si el aviso es de MercadoPago o de
        # cualquiera que conozca la URL — y este endpoint emite licencias. Se
        # rechaza entero en vez de confiar. El comprador igual recibe su clave
        # al volver del pago (`/api/pago/licencia`).
        print("[webhook] llega un aviso pero falta MERCADOPAGO_WEBHOOK_SECRET",
              flush=True)
        raise HTTPException(401, "El webhook no está configurado.")

    try:
        cuerpo = await request.json()
    except Exception:                                    # noqa: BLE001
        cuerpo = {}

    # El id del pago viene en `data.id`; el tipo, en `type` o `topic` según la
    # versión de la notificación.
    pid = str((cuerpo.get("data") or {}).get("id")
              or request.query_params.get("data.id") or "").strip()
    tipo = str(cuerpo.get("type") or cuerpo.get("topic")
               or request.query_params.get("type") or "").strip()

    if not _firma_webhook_valida(request, pid, secreto):
        raise HTTPException(401, "Firma inválida.")

    if tipo != "payment" or not pid.isdigit():
        # Otros eventos de la cuenta (contracargos, suscripciones) no son de
        # este producto: se acusa recibo y listo.
        return {"ok": True, "ignorado": tipo or "sin tipo"}

    try:
        datos = _licencia_de_pago(pid)
    except HTTPException as e:
        # 402 acá es lo NORMAL: el aviso llegó por un pago que todavía está
        # pendiente. MercadoPago vuelve a avisar cuando lo apruebe.
        print(f"[webhook] pago {pid} sin licencia todavía: {e.detail}",
              flush=True)
        return {"ok": True, "emitida": False, "motivo": str(e.detail)}

    try:
        mandada = _mandar_licencia_al_comprador(
            datos["email"], datos["clave"], datos["vence"])
    except Exception as e:                               # noqa: BLE001
        mandada = False
        print(f"[webhook] no se pudo mandar la licencia a {datos['email']}: "
              f"{type(e).__name__}", flush=True)

    if not mandada:
        # La clave existe y es válida; lo que falló es el correo. Se deja en
        # el log para poder mandarla a mano — es una venta cobrada.
        print(f"[webhook] ATENCIÓN: licencia emitida por el pago {pid} a "
              f"{datos['email']} pero NO se pudo enviar por correo. "
              f"Mandala a mano.", flush=True)

    return {"ok": True, "emitida": True, "correo_enviado": mandada}


# ---------------------------------------------------------------------------
# Demo bajo pedido
# ---------------------------------------------------------------------------
# La demo dejó de ser pública y descargable a propósito. Una demo abierta
# regala el artefacto de ingeniería —el .exe se descompila, el bundle del APK
# es texto— y no deja rastro de quién lo miró. Pedirla por formulario da tres
# cosas que la descarga libre no da: sólo se muestra el RESULTADO y no el
# artefacto, se separa al prospecto serio del competidor curioso, y la reunión
# 1:1 permite vender mientras se muestra en vez de que miren solos y se vayan.
#
# El aviso llega por correo al dueño. El SMTP es del SERVIDOR (no el del
# usuario, como en el envío de campañas): son credenciales del dueño puestas
# por entorno.
SMTP_SERVIDOR = {
    "host": os.getenv("MVCLIENTE_SMTP_HOST", ""),
    "puerto": int(os.getenv("MVCLIENTE_SMTP_PUERTO", "587")),
    "usuario": os.getenv("MVCLIENTE_SMTP_USUARIO", ""),
    "clave": os.getenv("MVCLIENTE_SMTP_CLAVE", ""),
    "ssl": os.getenv("MVCLIENTE_SMTP_SSL", "") == "1",
}
# Enlace para que el visitante agende la reunión (Calendly, Google Calendar…).
# Vacío = el formulario dice que se lo contacta por correo, sin prometer una
# agenda que no existe.
URL_AGENDA = os.getenv("MVCLIENTE_URL_AGENDA", "")


class DemoIn(BaseModel):
    nombre: str = Field(min_length=3, max_length=120)
    empresa: str = Field(min_length=2, max_length=120)
    pais: str = Field(min_length=2, max_length=60)
    email: str = Field(min_length=5, max_length=200)
    mensaje: str = Field(default="", max_length=1000)


@app.post("/api/demo/solicitar")
def solicitar_demo(datos: DemoIn, request: Request):
    """Un pedido de demo: se lo avisa al dueño por correo.

    Nunca se pierde un interesado: si el SMTP no está configurado o falla, NO
    se devuelve un error genérico — se responde `enviado: false` con el correo
    del dueño para que la persona escriba directo, y el pedido queda en el log
    del servidor. Un formulario que traga un prospecto en silencio es peor que
    no tener formulario.
    """
    correo = datos.email.strip().lower()
    if not _EMAIL_RE.match(correo):
        raise HTTPException(422, "El correo no parece válido.")

    cuerpo = (
        "Nuevo pedido de demo de MV Cliente IA\n\n"
        f"Nombre:  {datos.nombre.strip()}\n"
        f"Empresa: {datos.empresa.strip()}\n"
        f"País:    {datos.pais.strip()}\n"
        f"Correo:  {correo}\n"
        f"Cuándo:  {datetime.now(UTC).isoformat(timespec='seconds')}\n"
        + (f"\nMensaje:\n{datos.mensaje.strip()}\n" if datos.mensaje.strip() else "")
    )
    # Queda en el log del servidor pase lo que pase con el correo.
    print(f"[demo] pedido de {correo} ({datos.empresa.strip()}, "
          f"{datos.pais.strip()})", flush=True)

    if not (SMTP_SERVIDOR["host"] and SMTP_SERVIDOR["usuario"]):
        return {"enviado": False, "contacto": OWNER_EMAIL, "agenda": URL_AGENDA}

    try:
        from email.message import EmailMessage
        msg = EmailMessage()
        msg["Subject"] = f"Demo: {datos.empresa.strip()} ({datos.pais.strip()})"
        msg["From"] = SMTP_SERVIDOR["usuario"]
        msg["To"] = OWNER_EMAIL
        # Para poder contestarle apretando «responder».
        msg["Reply-To"] = correo
        msg.set_content(cuerpo)
        servidor = _conectar_smtp(SmtpIn(**SMTP_SERVIDOR))
        try:
            servidor.send_message(msg)
        finally:
            servidor.quit()
    except Exception as e:                              # noqa: BLE001
        # El tipo del fallo, nunca la clave del SMTP.
        print(f"[demo] no se pudo avisar por correo: {type(e).__name__}", flush=True)
        return {"enviado": False, "contacto": OWNER_EMAIL, "agenda": URL_AGENDA}

    return {"enviado": True, "contacto": OWNER_EMAIL, "agenda": URL_AGENDA}


# Repo del que se leen las descargas. Se puede pisar por entorno si el
# proyecto cambia de casa.
REPO_DESCARGAS = os.getenv("MVCLIENTE_REPO", "vieraschiavi/MV-Cliente-IA")


def _descargas_github() -> dict:
    """Cuántas veces se bajó cada archivo publicado, y el total.

    Sale de la API pública de GitHub: no hay que guardar ni contar nada acá.
    Es la única fuente que sabe de verdad cuántos instaladores y APK se
    bajaron, porque las descargas no pasan por este servidor.
    """
    peticion = urllib.request.Request(
        f"https://api.github.com/repos/{REPO_DESCARGAS}/releases",
        headers={"accept": "application/vnd.github+json",
                 "user-agent": "mv-cliente-ia"})
    with urllib.request.urlopen(peticion, timeout=15) as r:
        publicaciones = json.load(r)

    por_archivo: dict[str, int] = {}
    for pub in publicaciones if isinstance(publicaciones, list) else []:
        for a in pub.get("assets") or []:
            nombre = str(a.get("name", ""))
            if nombre.endswith(".sha256"):
                continue                       # el hash no es una descarga
            por_archivo[nombre] = por_archivo.get(nombre, 0) + int(a.get("download_count") or 0)

    def _suma(*trozos: str) -> int:
        return sum(n for arch, n in por_archivo.items()
                   if any(t in arch for t in trozos))

    return {
        "total": sum(por_archivo.values()),
        "por_archivo": dict(sorted(por_archivo.items(), key=lambda kv: -kv[1])),
        "android": _suma(".apk", ".aab"),
        "pc": _suma(".exe", "Portable", "BAT"),
    }


def _cobros_mercadopago(token: str) -> dict:
    """Los pagos de la cuenta: cuántos, de quién y cuánta plata.

    Igual que las descargas, no se guarda nada: MercadoPago ya es la base de
    datos de las ventas y es la ÚNICA fuente que no se puede desincronizar
    de la realidad. Se piden los últimos y se agregan acá.
    """
    peticion = urllib.request.Request(
        "https://api.mercadopago.com/v1/payments/search"
        "?sort=date_created&criteria=desc&limit=100",
        headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(peticion, timeout=20) as r:
        datos = json.load(r)

    aprobados, total, compradores = [], 0.0, set()
    mes = datetime.now(UTC).strftime("%Y-%m")
    del_mes = 0.0
    for p in datos.get("results") or []:
        if p.get("status") != "approved":
            continue
        monto = float(p.get("transaction_amount") or 0)
        correo = str((p.get("payer") or {}).get("email") or "")
        cuando = str(p.get("date_approved") or "")[:10]
        total += monto
        compradores.add(correo.lower())
        if cuando[:7] == mes:
            del_mes += monto
        aprobados.append({"fecha": cuando, "monto": monto, "email": correo,
                          "id": str(p.get("id", ""))})

    return {
        "ventas": len(aprobados),
        "clientes": len(compradores),
        "recaudado": round(total, 2),
        "recaudado_mes": round(del_mes, 2),
        "moneda": "UYU",
        "ultimos": aprobados[:20],
        # El total que reporta MercadoPago puede ser mayor que lo que entra
        # en una página: se dice, en vez de que el número parezca completo.
        "hay_mas": int((datos.get("paging") or {}).get("total") or 0) > len(datos.get("results") or []),
    }


@app.get("/api/panel")
def panel_del_dueno(request: Request):
    """Cuántos clientes, cuántas descargas y cuánta plata. Sólo para el dueño.

    Se arma con las dos fuentes que YA tienen el dato —GitHub cuenta las
    descargas, MercadoPago las ventas— en vez de montar una base de datos
    que habría que mantener sincronizada con las dos y que en serverless
    además no tendría dónde vivir.

    Va detrás del código de dueño (`X-MV-Owner`), igual que la exención de
    cupo. Si alguna fuente falla, se devuelve el resto con el motivo al lado
    en vez de tumbar el panel entero: saber la mitad sirve, un 500 no.
    """
    if not _es_owner(request):
        raise HTTPException(403, "Este panel es sólo para el dueño.")

    salida: dict = {"generado": datetime.now(UTC).isoformat(timespec="seconds")}
    try:
        salida["descargas"] = _descargas_github()
    except Exception as e:                              # noqa: BLE001
        salida["descargas"] = None
        salida["error_descargas"] = f"No se pudieron leer las descargas ({type(e).__name__})"

    token = os.getenv("MERCADOPAGO_ACCESS_TOKEN", "")
    if not token:
        salida["cobros"] = None
        salida["error_cobros"] = "Falta MERCADOPAGO_ACCESS_TOKEN en el servidor."
    else:
        try:
            salida["cobros"] = _cobros_mercadopago(token)
        except Exception as e:                          # noqa: BLE001
            salida["cobros"] = None
            salida["error_cobros"] = f"No se pudieron leer los pagos ({type(e).__name__})"

    # Interacción: mensajes que salieron, aperturas, clicks y tráfico de la
    # web. Es la mitad que faltaba del panel — las descargas y los cobros
    # dicen QUÉ pasó al final, esto dice por qué. Misma fuente que la pantalla
    # de Métricas del cliente, para que los dos midan lo mismo.
    try:
        salida["interaccion"] = metricas.resumen()
    except Exception as e:                              # noqa: BLE001
        salida["interaccion"] = None
        salida["error_interaccion"] = (
            f"No se pudo leer la interacción ({type(e).__name__})")
    # Sin las dos variables del traqueo, las tasas de apertura y click salen
    # en cero porque no hay pixel ni redirect, no porque a nadie le importe el
    # producto. Se dice, en vez de mostrar un 0% que se lee como un fracaso.
    salida["traqueo_activo"] = bool(
        metricas.hay_traqueo() and (os.getenv("MVCLIENTE_URL_TRAQUEO") or "").strip())
    # Dónde se están guardando los números. En la web pública sin store
    # durable, el disco es efímero y el historial se borra solo entre
    # invocaciones: el panel puede mostrar cifras bajas y parecer que el
    # producto no funciona, cuando en realidad se están perdiendo eventos.
    salida["almacen"] = "kv" if almacen_kv.activo() else "archivo"
    return salida


class AnalisisIn(BaseModel):
    """Entrada de la pestaña Análisis. La empresa y los competidores vienen
    de la corrida que el navegador ya tiene; los números financieros los
    escribe el usuario y son la única fuente de la proyección."""
    empresa: dict = Field(default_factory=dict)
    competidores: list[dict] = Field(default_factory=list)
    mercado: str = "todos"
    idioma: str = "es"
    # Todo en la misma moneda (la que el usuario use en su negocio).
    precio: float = Field(ge=0)                    # por cliente, por mes
    clientes_iniciales: float = Field(default=0, ge=0)
    nuevos_por_mes: float = Field(default=0, ge=0)  # sin publicidad
    churn_pct: float = Field(default=0, ge=0, le=100)
    gasto_fijo: float = Field(default=0, ge=0)     # mensual
    costo_por_cliente: float = Field(default=0, ge=0)
    gasto_ads: float = Field(default=0, ge=0)      # mensual
    cac: float = Field(default=0, ge=0)            # costo por cliente vía ads
    clave_ia: str = Field(default="", max_length=300)
    proveedor_ia: str = "claude"
    endpoint_ia: str = Field(default="", max_length=500)
    # El modelo que eligió el usuario: antes esta ruta lo ignoraba y el
    # análisis corría con el default aunque hubiera elegido otro.
    modelo_ia: str = Field(default="", max_length=100,
                           pattern=r"^$|^[A-Za-z0-9][A-Za-z0-9._:\-]{0,99}$")


@app.post("/api/analisis", dependencies=[Depends(requiere_auth)])
def analizar(entrada: AnalisisIn, request: Request):
    """Proyección financiera (matemática pura sobre los números del usuario)
    + análisis cualitativo con IA (probabilidad de éxito, mercado potencial,
    FODA de la competencia). La parte con IA usa la clave del usuario — sin
    clave no se inventa: vuelve vacía con su aviso."""
    from cliente_ia import analisis as motor_analisis

    financiero = motor_analisis.proyectar(
        precio=entrada.precio, nuevos_por_mes=entrada.nuevos_por_mes,
        churn_pct=entrada.churn_pct, gasto_fijo=entrada.gasto_fijo,
        costo_por_cliente=entrada.costo_por_cliente,
        gasto_ads=entrada.gasto_ads, cac=entrada.cac,
        clientes_iniciales=entrada.clientes_iniciales)

    if entrada.endpoint_ia:
        _exigir_host_publico(_host_de(entrada.endpoint_ia))
    cualitativo, avisos = None, []
    from cliente_ia.proveedores.llm import ErrorLLM, ProveedorLLM, hay_clave
    # La clave del usuario manda; la del servidor sólo la usa el dueño (si
    # no, cualquiera quemaría el crédito del servidor desde esta ruta).
    con_clave = bool(entrada.clave_ia) or (_es_owner(request) and hay_clave())
    if not con_clave:
        avisos.append("analisis_sin_clave")
    else:
        try:
            llm = ProveedorLLM(entrada.idioma, clave=entrada.clave_ia,
                               proveedor=entrada.proveedor_ia if entrada.clave_ia
                               else "claude",
                               endpoint=entrada.endpoint_ia,
                               modelo=entrada.modelo_ia if entrada.clave_ia else "",
                               mercado=entrada.mercado)
            cualitativo = motor_analisis.cualitativo(
                llm, entrada.empresa, entrada.competidores,
                entrada.mercado, entrada.idioma)
        except ErrorLLM as e:
            avisos.append(str(e))
    return {"financiero": financiero, "cualitativo": cualitativo,
            "avisos": avisos}


class CompetidorMarketingIn(BaseModel):
    dominio: str = Field(min_length=3, max_length=200)
    nombre: str = Field(default="", max_length=200)
    # Las cifras públicas que la corrida ya midió (redes_publicas): se
    # reusan para la cuota de voz en vez de volver a pedírselas a las redes.
    metricas: dict = Field(default_factory=dict)


class MarketingIn(BaseModel):
    dominio: str = Field(min_length=3, max_length=200)
    competidores: list[CompetidorMarketingIn] = Field(default_factory=list, max_length=10)


# Cada auditoría hace una docena de pedidos a sitios y redes de terceros: un
# tope por IP evita que la ruta sirva para martillar a alguien. En memoria y
# por instancia: en serverless es aproximado, y alcanza para eso.
# Cada cuánto se manda un latido por la transmisión de una corrida.
LATIDO_SEGUNDOS = 8.0

_MARKETING_POR_IP: dict[str, list[float]] = {}
MARKETING_TOPE, MARKETING_VENTANA = 10, 600.0
_candado_marketing = threading.Lock()


def _permitir_auditoria(ip: str) -> bool:
    ahora = time.monotonic()
    with _candado_marketing:
        recientes = [t for t in _MARKETING_POR_IP.get(ip, []) if ahora - t < MARKETING_VENTANA]
        if len(recientes) >= MARKETING_TOPE:
            _MARKETING_POR_IP[ip] = recientes
            return False
        if ip in _MARKETING_POR_IP or len(_MARKETING_POR_IP) < 50000:
            _MARKETING_POR_IP[ip] = recientes + [ahora]
        return True


@app.post("/api/marketing", dependencies=[Depends(requiere_auth)])
def auditar_marketing(entrada: MarketingIn, request: Request):
    """Pestaña Marketing digital: auditoría MEDIDA del sitio y las redes del
    cliente, la misma lectura de su competencia y los puntajes con sus pesos
    (cliente_ia/marketing.py). No usa IA: no hay nada que inventar."""
    from cliente_ia import marketing
    if not _permitir_auditoria(_ip_de(request)):
        raise HTTPException(429, "Hiciste muchas auditorías seguidas: probá en unos minutos")
    return marketing.auditar(entrada.dominio,
                             [c.model_dump() for c in entrada.competidores])


class SmtpIn(BaseModel):
    """Credenciales SMTP del usuario. Misma política que la clave de IA:
    viajan en esta petición, se usan y se descartan — nunca se guardan ni
    se escriben en un log del servidor."""
    host: str = Field(min_length=3, max_length=200)
    puerto: int = Field(default=587, ge=1, le=65535)
    usuario: str = Field(min_length=3, max_length=200)
    clave: str = Field(min_length=1, max_length=200)
    ssl: bool = False                              # True = SSL directo (465)


class CorreoEnvioIn(BaseModel):
    para: str = Field(min_length=5, max_length=200)
    asunto: str = Field(min_length=1, max_length=300)
    cuerpo: str = Field(min_length=1, max_length=20000)
    cuerpo_html: str = Field(default="", max_length=120000)
    # De qué prospecto es este correo. Viaja para que el envío quede anotado
    # en las métricas con su segmento, ola y país, y para poder atribuir
    # después la APERTURA y la RESPUESTA a la misma celda del tablero. Todo
    # opcional: sin esto el correo sale igual, sólo que no se puede medir.
    segmento: str = Field(default="", max_length=120)
    nivel: str = Field(default="", max_length=40)
    pais: str = Field(default="", max_length=4)
    idioma: str = Field(default="", max_length=4)


class AdjuntoIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=120)
    tipo: str = Field(default="application/octet-stream", max_length=100)
    # ~5 MB reales; alcanza para un banner o un PDF. Un video no va adjunto
    # (los filtros de spam lo matan): va como enlace dentro del correo.
    contenido_b64: str = Field(max_length=7_000_000)


class EnvioIn(BaseModel):
    smtp: SmtpIn
    remitente: str = Field(default="", max_length=120)   # nombre visible
    correos: list[CorreoEnvioIn] = Field(min_length=1, max_length=50)
    adjuntos: list[AdjuntoIn] = Field(default_factory=list, max_length=3)


def _exigir_host_publico(host: str) -> None:
    """En la web pública, el servidor de correo, el proveedor de LinkedIn y el
    endpoint de Copilot los escribe un visitante cualquiera y el que se conecta
    es NUESTRO servidor: sin este filtro servían para tantear su red interna y
    leer lo que contesta (el error vuelve en la respuesta).

    Sólo en la web: en el programa instalado la red es la del usuario, y un
    servidor de correo en 192.168.x.x es lo normal en una empresa."""
    if not SIN_ESTADO:
        return
    try:
        proveedor_web.revisar_host(host)
    except proveedor_web.ErrorWeb as e:
        raise HTTPException(422, str(e)) from e


def _host_de(direccion: str) -> str:
    """El host de una dirección escrita con o sin esquema y con o sin puerto."""
    d = direccion.strip()
    try:
        return urllib.parse.urlsplit(d if "://" in d else f"https://{d}").hostname or ""
    except ValueError:
        return ""


def _conectar_smtp(smtp: SmtpIn):
    import smtplib
    import ssl as modulo_ssl

    # El SMTP del servidor lo configuró el dueño por entorno: ése no se revisa.
    if smtp.host != SMTP_SERVIDOR["host"]:
        _exigir_host_publico(smtp.host)
    try:
        if smtp.ssl:
            servidor = smtplib.SMTP_SSL(smtp.host, smtp.puerto, timeout=30)
        else:
            servidor = smtplib.SMTP(smtp.host, smtp.puerto, timeout=30)
            servidor.starttls(context=modulo_ssl.create_default_context())
        servidor.login(smtp.usuario, smtp.clave)
        return servidor
    except Exception as e:                              # noqa: BLE001
        # Tipo y mensaje del servidor SMTP: nunca la clave.
        raise HTTPException(
            502, f"No se pudo conectar al SMTP: {type(e).__name__}: "
                 f"{str(e)[:200]}") from e


def _mandar_uno(servidor, smtp: SmtpIn, remitente: str, c: CorreoEnvioIn,
                adjuntos: list[AdjuntoIn]) -> dict:
    from email.message import EmailMessage
    from email.utils import formataddr, make_msgid

    m = EmailMessage()
    m["From"] = formataddr((remitente or smtp.usuario, smtp.usuario))
    m["To"] = c.para
    m["Subject"] = c.asunto
    # Message-ID propio, con un prefijo que reconocemos. Sin esto no hay forma
    # de saber si un correo de la bandeja es respuesta a algo que mandamos: la
    # respuesta trae el Message-ID original en `In-Reply-To`, así que el
    # nuestro tiene que ser nuestro y quedar anotado. Si no lo ponemos, lo
    # genera el servidor SMTP y nunca lo vemos.
    mid = make_msgid(idstring="mvcia")
    m["Message-ID"] = mid
    m.set_content(c.cuerpo)
    if c.cuerpo_html:
        m.add_alternative(c.cuerpo_html, subtype="html")
    for a in adjuntos:
        try:
            datos = base64.b64decode(a.contenido_b64)
        except Exception:                                # noqa: BLE001
            continue
        tipo, _, subtipo = (a.tipo or "application/octet-stream").partition("/")
        m.add_attachment(datos, maintype=tipo or "application",
                         subtype=subtipo or "octet-stream", filename=a.nombre)
    try:
        servidor.send_message(m)
        return {"para": c.para, "ok": True, "detalle": "", "mid": mid}
    except Exception as e:                               # noqa: BLE001
        return {"para": c.para, "ok": False,
                "detalle": f"{type(e).__name__}: {str(e)[:200]}", "mid": ""}


@app.post("/api/enviar", dependencies=[Depends(requiere_auth)])
def enviar_correos(entrada: EnvioIn):
    """Envía los correos generados por el SMTP del usuario (su casilla
    corporativa o personal). Devuelve el resultado por destinatario: un
    rebote no frena a los demás."""
    servidor = _conectar_smtp(entrada.smtp)
    resultados = []
    try:
        for c in entrada.correos:
            resultados.append(_mandar_uno(servidor, entrada.smtp,
                                          entrada.remitente, c, entrada.adjuntos))
    finally:
        try:
            servidor.quit()
        except Exception:                                # noqa: BLE001
            pass
    return {"resultados": resultados,
            "enviados": sum(1 for r in resultados if r["ok"])}


# ---------------------------------------------------------------------------
# Automatizar el flujo: un click, todo enviado, comprobante a tu casilla
# ---------------------------------------------------------------------------
class XClavesIn(BaseModel):
    """Claves de la API de X (developer.x.com). Misma política que el SMTP y
    la clave de IA: viajan, se usan y se descartan."""
    consumer_key: str = Field(min_length=3, max_length=120)
    consumer_secret: str = Field(min_length=3, max_length=120)
    access_token: str = Field(min_length=3, max_length=160)
    access_secret: str = Field(min_length=3, max_length=120)


class LinkedInClavesIn(BaseModel):
    """Credenciales del proveedor de LinkedIn del usuario. El producto no
    guarda ni maneja la sesión de LinkedIn de nadie: habla con el proveedor
    que el usuario contrató, con SU clave, y la descarta."""
    proveedor: str = Field(default="unipile", max_length=30)
    dsn: str = Field(min_length=4, max_length=200)
    api_key: str = Field(min_length=8, max_length=300)
    account_id: str = Field(min_length=3, max_length=120)


class MensajeRedIn(BaseModel):
    destinatario: str = Field(min_length=1, max_length=200)
    texto: str = Field(min_length=1, max_length=8000)
    # Sólo para mostrar en el comprobante ("Elena · Banco Sur"), no se envía.
    etiqueta: str = Field(default="", max_length=160)


class MetricasXIn(BaseModel):
    x: XClavesIn
    ids: list[str] = Field(min_length=1, max_length=100)


class AutomatizarIn(BaseModel):
    # Opcional a propósito: la pantalla tiene DOS botones —«mandar los correos»
    # y «mandar los mensajes de LinkedIn»— y el de LinkedIn no tiene por qué
    # exigir un servidor de correo configurado. Sin SMTP no hay correos ni
    # comprobante, y la respuesta lo dice en vez de fingir que se mandó.
    smtp: SmtpIn | None = None
    remitente: str = Field(default="", max_length=120)
    correos: list[CorreoEnvioIn] = Field(default_factory=list, max_length=500)
    adjuntos: list[AdjuntoIn] = Field(default_factory=list, max_length=3)
    # A qué casilla llega el comprobante (por defecto, la propia del SMTP).
    comprobante_a: str = Field(default="", max_length=200)
    # Publicación real en X, sólo si el usuario cargó sus claves de API.
    x: XClavesIn | None = None
    x_texto: str = Field(default="", max_length=280)
    # LinkedIn por el proveedor que el usuario eligió y paga (ver
    # cliente_ia/redes.py: LinkedIn no expone API pública de mensajes).
    linkedin: LinkedInClavesIn | None = None
    linkedin_mensajes: list[MensajeRedIn] = Field(default_factory=list,
                                                  max_length=500)
    # Canales SIN API de envío alcanzable (Instagram y TikTok exigen una app
    # aprobada por Meta/ByteDance). Van al comprobante como cola manual, con
    # honestidad — no se simula un envío que no existe.
    manuales: dict[str, int] = Field(default_factory=dict)


def _claves_x(x: XClavesIn) -> redes.ClavesX:
    return redes.ClavesX(x.consumer_key, x.consumer_secret,
                         x.access_token, x.access_secret)


def _anotar_envios(entrada: AutomatizarIn, resultados: list[dict]) -> None:
    """Deja en las métricas un evento por mensaje que SALIÓ.

    Sólo los que salieron: un rebote no es un envío, y contarlo bajaría todas
    las tasas por algo que nunca llegó a una casilla.

    El `mid` (Message-ID) viaja con el evento de correo; es lo que permite
    después reconocer la respuesta en la bandeja. Los de LinkedIn no tienen
    equivalente, así que se anotan sin id: cuentan para el volumen, no para la
    tasa de respuesta.
    """
    eventos: list[dict] = []
    for c, r in zip(entrada.correos, resultados, strict=False):
        if not r.get("ok"):
            continue
        eventos.append({"canal": "email", "segmento": c.segmento, "nivel": c.nivel,
                        "pais": c.pais, "idioma": c.idioma, "mid": r.get("mid", "")})
    if entrada.linkedin_mensajes and entrada.linkedin:
        eventos.extend({"canal": "linkedin"} for _ in entrada.linkedin_mensajes)
    if eventos:
        try:
            metricas.registrar_envios(eventos)
        except Exception as e:                           # noqa: BLE001
            # El correo YA salió: que falle el contador no puede convertirse
            # en un error para el usuario ni deshacer nada.
            print(f"[metricas] no se pudo anotar el envío: {type(e).__name__}",
                  flush=True)


def _mandar_linkedin(entrada: AutomatizarIn) -> dict | None:
    """Los mensajes de LinkedIn, uno por uno, por el proveedor del usuario.
    Devuelve None si no configuró proveedor: no es un fallo, es que ese canal
    no está enchufado."""
    if not entrada.linkedin or not entrada.linkedin_mensajes:
        return None
    claves = redes.ClavesLinkedIn(
        proveedor=entrada.linkedin.proveedor, dsn=entrada.linkedin.dsn,
        api_key=entrada.linkedin.api_key, account_id=entrada.linkedin.account_id)
    resultados = []
    for m in entrada.linkedin_mensajes:
        r = redes.enviar_linkedin(claves, m.destinatario, m.texto)
        resultados.append({"a": m.etiqueta or m.destinatario,
                           "ok": r["ok"], "detalle": r.get("detalle", "")})
    return {"proveedor": entrada.linkedin.proveedor,
            "total": len(resultados),
            "enviados": sum(1 for r in resultados if r["ok"]),
            "resultados": resultados}


@app.post("/api/metricas/x", dependencies=[Depends(requiere_auth)])
def metricas_x(entrada: MetricasXIn):
    """Métricas públicas de los posts ya publicados — es lo que refresca el
    panel de métricas. El historial vive en el dispositivo del usuario; acá
    sólo se consultan los números de X con sus claves."""
    return {"metricas": redes.metricas_de_x(_claves_x(entrada.x), entrada.ids)}


# ---------------------------------------------------------------------------
# Métricas de envíos y conversión (backend) — lo que Explee no da
# ---------------------------------------------------------------------------
class EventoEnvioIn(BaseModel):
    # El programa es el dominio del producto; el resto ubica el envío en una
    # celda del tablero (a qué segmento, en qué canal, con qué idioma).
    programa: str = Field(default="", max_length=253)
    canal: str = Field(default="email", max_length=20)
    segmento: str = Field(default="", max_length=120)
    nivel: str = Field(default="", max_length=20)
    pais: str = Field(default="", max_length=2)
    idioma: str = Field(default="", max_length=2)
    ts: str = Field(default="", max_length=40)
    n: int = Field(default=1, ge=1, le=100000)
    # El Message-ID del correo. Sin esto el envío se cuenta igual, pero no se
    # puede reconocer su respuesta en la bandeja: es la clave del cruce.
    mid: str = Field(default="", max_length=300)


class EnviosIn(BaseModel):
    eventos: list[EventoEnvioIn] = Field(default_factory=list, max_length=5000)


@app.post("/api/metricas/envios", dependencies=[Depends(requiere_auth)])
def registrar_envios(entrada: EnviosIn):
    """Registra del lado del servidor los envíos que salieron, para poder
    cruzarlos después con las conversiones. Es lo que le faltaba al panel:
    hasta ahora los envíos vivían sólo en el navegador y no se podían cruzar
    con nada. En serverless el disco es efímero — se guarda igual, pero para
    acumular de verdad hace falta almacenamiento durable (ver README)."""
    n = metricas.registrar_envios([e.model_dump() for e in entrada.eventos])
    return {"registrados": n}


@app.get("/api/metricas/resumen", dependencies=[Depends(requiere_auth)])
def resumen_metricas(programa: str = "", costo: float | None = None):
    """El tablero: envíos y conversión por programa, segmento, día de la
    semana, hora y canal, con el mejor de cada dimensión marcado. `costo`
    (gasto real de la campaña) habilita CPM y CPA."""
    return metricas.resumen(programa=programa, costo=costo)


@app.get("/api/ir")
def ir(t: str = ""):
    """El redirect de conversión: el enlace que va en el correo en lugar del
    directo a la landing. Cuenta el click y rebota a la web real.

    Sin autenticación a propósito: lo abre el DESTINATARIO del correo, que no
    tiene sesión. La defensa es la firma del token — sólo se cuenta y sólo se
    redirige a un enlace que firmamos nosotros (`metricas.firmar_traqueo`),
    así que no es un open-redirect ni se puede inflar la conversión a mano."""
    cuerpo = metricas.verificar_traqueo(t)
    if not cuerpo:
        raise HTTPException(400, "Enlace de seguimiento inválido o vencido")
    destino = cuerpo.get("u", "")
    # Defensa en profundidad: aunque la firma ya garantiza que la URL es
    # nuestra, se rechaza cualquier esquema que no sea http/https — un
    # `javascript:` firmado por error no puede convertirse en redirect.
    if not re.match(r"(?i)^https?://", destino):
        raise HTTPException(400, "Destino de seguimiento no permitido")
    # El nonce (`j`) es lo que impide que reproducir el enlace infle la
    # conversión: un click ya contado se ignora, pero igual se redirige (el
    # destinatario que recarga tiene que llegar a la web lo mismo).
    metricas.registrar_conversion({
        "programa": cuerpo.get("programa", ""), "canal": cuerpo.get("canal", ""),
        "segmento": cuerpo.get("segmento", ""), "nivel": cuerpo.get("nivel", ""),
        "pais": cuerpo.get("pais", ""), "idioma": cuerpo.get("idioma", ""),
        "nonce": cuerpo.get("j", ""),
    })
    # 302 y no 301: el 301 lo cachea el navegador y un segundo click no
    # volvería a pasar por acá, perdiendo la conversión repetida.
    return RedirectResponse(destino, status_code=302)


# GIF transparente de 1×1, el más chico que existe (43 bytes). Va literal para
# no depender de ninguna librería de imágenes en el borde público.
_GIF_1x1 = base64.b64decode(
    "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


@app.get("/api/abierto")
def abierto(t: str = ""):
    """El pixel de apertura del correo. Cuenta que el mensaje se abrió y
    devuelve un GIF de 1×1.

    Sin autenticación, igual que `/api/ir`: lo pide el cliente de correo del
    DESTINATARIO, que no tiene sesión. La defensa es la firma — un token de
    apertura no lleva destino (`u`), así que ni siquiera por error puede
    reutilizarse para redirigir a nadie a ninguna parte.

    **Siempre** devuelve la imagen, incluso con el token roto: si respondiera
    un error, el cliente de correo mostraría el icono de imagen rota en medio
    del mensaje. Un contador que falla no puede ensuciar el correo del
    cliente.
    """
    cuerpo = metricas.verificar_apertura(t)
    if cuerpo:
        metricas.registrar_apertura({
            "programa": cuerpo.get("programa", ""), "canal": cuerpo.get("canal", ""),
            "segmento": cuerpo.get("segmento", ""), "nivel": cuerpo.get("nivel", ""),
            "pais": cuerpo.get("pais", ""), "idioma": cuerpo.get("idioma", ""),
            "nonce": cuerpo.get("j", ""),
        })
    # `no-store` para que el proxy de imágenes de Gmail no sirva la misma
    # respuesta cacheada y se pierdan las aperturas siguientes.
    return Response(content=_GIF_1x1, media_type="image/gif",
                    headers={"Cache-Control": "no-store, no-cache, must-revalidate",
                             "Pragma": "no-cache"})


class VisitaIn(BaseModel):
    idioma: str = Field(default="", max_length=8)
    origen: str = Field(default="", max_length=200)
    programa: str = Field(default="", max_length=120)


@app.post("/api/visita")
def visita(datos: VisitaIn):
    """El contador de tráfico de la landing. Lo llama la propia página.

    Sin autenticación —lo dispara un visitante cualquiera— y sin cookie ni
    identificador de persona: se guarda el idioma de la página y de dónde
    vino el visitante, nada más. Alcanza para el KPI («¿cuánto del tráfico lo
    trae la prospección?») y no convierte esto en un rastreador.

    Devuelve 204 sin cuerpo: la página no necesita respuesta y así el pedido
    no le agrega peso a la carga.
    """
    origen = datos.origen.strip()
    if origen.startswith(("http://", "https://")):
        # Sólo el dominio de donde vino, nunca la URL entera: la ruta de
        # referencia puede llevar términos de búsqueda o datos de la sesión
        # de otro sitio, y para el KPI no aportan nada.
        try:
            origen = (urllib.parse.urlsplit(origen).hostname or "").lower()
        except ValueError:
            origen = ""
    metricas.registrar_visita({"idioma": datos.idioma, "origen": origen,
                               "programa": datos.programa})
    return Response(status_code=204)


def _html_comprobante(comp: dict) -> str:
    """El correo del comprobante. Tablas y estilos en línea, nada de flexbox
    ni <style>: Outlook no los soporta (regla de la casa)."""
    filas_correos = "".join(
        f'<tr><td style="padding:6px 12px;border-bottom:1px solid #e3e8ef">{r["para"]}</td>'
        f'<td style="padding:6px 12px;border-bottom:1px solid #e3e8ef;'
        f'color:{"#0a7d55" if r["ok"] else "#b3261e"}">'
        f'{"✔ enviado" if r["ok"] else "✘ " + (r["detalle"] or "falló")}</td></tr>'
        for r in comp["correos"]["resultados"])
    x = comp.get("x")
    fila_x = ""
    if x is not None:
        estado = (f'✔ publicado — <a href="{x["url"]}">{x["url"]}</a>'
                  if x["ok"] else f'✘ {x["detalle"] or "falló"}')
        fila_x = (f'<tr><td style="padding:6px 12px">X (Twitter)</td>'
                  f'<td style="padding:6px 12px">{estado}</td></tr>')
    li = comp.get("linkedin")
    fila_li = ""
    if li:
        fallas = [r for r in li["resultados"] if not r["ok"]]
        detalle = (f'✔ {li["enviados"]} de {li["total"]} enviados por '
                   f'{li["proveedor"]}')
        if fallas:
            detalle += (f' · ✘ {len(fallas)} fallaron '
                        f'({fallas[0]["detalle"] or "sin detalle"})')
        fila_li = (f'<tr><td style="padding:6px 12px">LinkedIn</td>'
                   f'<td style="padding:6px 12px">{detalle}</td></tr>')
    filas_manuales = "".join(
        f'<tr><td style="padding:6px 12px">{canal.title()}</td>'
        f'<td style="padding:6px 12px;color:#8a6d1a">⏳ {n} para publicar a mano '
        f'(sin API de envío)</td></tr>'
        for canal, n in (comp.get("manuales") or {}).items())
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="font-family:Arial,Helvetica,sans-serif;color:#15243c">'
        '<tr><td style="padding:18px 12px;font-size:20px;font-weight:bold">'
        "Comprobante de automatización · MV Cliente IA</td></tr>"
        f'<tr><td style="padding:0 12px 14px;color:#4a5a74">{comp["fecha"]} · '
        f'{comp["correos"]["enviados"]} de {comp["correos"]["total"]} correos '
        "enviados</td></tr>"
        '<tr><td><table role="presentation" cellpadding="0" cellspacing="0" '
        'style="font-size:14px;border:1px solid #e3e8ef;border-radius:6px" width="100%">'
        f"{filas_correos}{fila_x}{fila_li}{filas_manuales}"
        "</table></td></tr>"
        '<tr><td style="padding:14px 12px;color:#8a97ab;font-size:12px">'
        "Generado automáticamente al aprobar el flujo. Los canales sin API de "
        "envío quedan listos en la app para publicarlos con un click.</td></tr>"
        "</table>")


@app.post("/api/automatizar", dependencies=[Depends(requiere_auth)])
def automatizar_flujo(entrada: AutomatizarIn):
    """Un envío en lote, con el flujo YA aprobado por el usuario.

    La pantalla lo usa con DOS botones distintos —uno manda los correos, otro
    los mensajes de LinkedIn— y los dos entran por acá: lo que cambia es qué
    trae el pedido. Con `correos` vacío no se abre ninguna conexión SMTP, así
    que el botón de LinkedIn funciona en una máquina que nunca configuró un
    servidor de correo.

    El comprobante sale por el mismo SMTP y sólo si hay SMTP. Cuando no lo hay
    la respuesta trae `comprobante.motivo`, que la interfaz muestra: es
    preferible decir «se mandó, pero no te llega el comprobante» a mandar el
    comprobante a ningún lado y quedarse callado.
    """
    from datetime import UTC as _UTC
    from datetime import datetime as _dt

    if entrada.correos and not entrada.smtp:
        raise HTTPException(422, "Para enviar correos hay que configurar el "
                                 "servidor de salida (Configuración → Envío de correos).")
    # Antes de mandar nada: si no, saldrían los correos y recién después
    # fallaría el pedido entero.
    if entrada.linkedin and entrada.linkedin_mensajes:
        _exigir_host_publico(_host_de(entrada.linkedin.dsn))

    servidor = _conectar_smtp(entrada.smtp) if entrada.smtp else None
    resultados: list[dict] = []
    try:
        for c in entrada.correos:
            resultados.append(_mandar_uno(servidor, entrada.smtp,
                                          entrada.remitente, c, entrada.adjuntos))

        # Los envíos quedan anotados acá, no en el navegador. Es el
        # DENOMINADOR de todo el tablero: el pixel y el redirect los dispara
        # el destinatario y llegan solos, pero si nadie registra lo que salió,
        # las tasas se calculan contra cero y el panel muestra un embudo vacío
        # aunque el correo haya salido. Estuvo así hasta que se miró el panel
        # con datos reales.
        _anotar_envios(entrada, resultados)

        comp: dict = {
            "fecha": _dt.now(_UTC).strftime("%Y-%m-%d %H:%M UTC"),
            "correos": {"total": len(resultados),
                        "enviados": sum(1 for r in resultados if r["ok"]),
                        "resultados": resultados},
            "x": (redes.publicar_en_x(_claves_x(entrada.x),
                                      entrada.x_texto.strip())
                  if entrada.x and entrada.x_texto.strip() else None),
            "linkedin": _mandar_linkedin(entrada),
            "manuales": {k: v for k, v in entrada.manuales.items() if v > 0},
        }

        if not servidor:
            comp["comprobante"] = {
                "a": "", "ok": False,
                "motivo": "sin_smtp",
                "detalle": "No hay servidor de correo configurado: el envío se "
                           "hizo, pero el comprobante no se pudo mandar."}
            return comp

        # El comprobante viaja a la casilla del usuario por el mismo SMTP.
        destino = (entrada.comprobante_a or entrada.smtp.usuario).strip()
        recibo = CorreoEnvioIn(
            para=destino,
            asunto=f"Comprobante · {comp['correos']['enviados']}/"
                   f"{comp['correos']['total']} correos enviados · MV Cliente IA",
            cuerpo=(f"Automatización del {comp['fecha']}.\n"
                    f"Correos: {comp['correos']['enviados']} de "
                    f"{comp['correos']['total']} enviados.\n"
                    + (f"X: {'publicado ' + comp['x']['url'] if comp['x']['ok'] else 'falló'}\n"
                       if comp.get("x") else "")
                    + (f"LinkedIn: {comp['linkedin']['enviados']} de "
                       f"{comp['linkedin']['total']} enviados por "
                       f"{comp['linkedin']['proveedor']}\n"
                       if comp.get("linkedin") else "")
                    + "".join(f"{c.title()}: {n} para publicar a mano\n"
                              for c, n in comp["manuales"].items())),
            cuerpo_html=_html_comprobante(comp))
        r = _mandar_uno(servidor, entrada.smtp, entrada.remitente, recibo, [])
        comp["comprobante"] = {"a": destino, "ok": r["ok"], "detalle": r["detalle"]}
    finally:
        if servidor is not None:
            try:
                servidor.quit()
            except Exception:                            # noqa: BLE001
                pass
    return comp


class ImapIn(BaseModel):
    """Credenciales de LECTURA de la casilla, para contar respuestas.

    Misma política que el SMTP y que la clave de IA: viajan en esta petición,
    se usan y se descartan. No se guardan ni se escriben en ningún log.

    Es una casilla de correo entera: por eso el endpoint sólo lee las
    CABECERAS de los mensajes (`In-Reply-To`, `References`, `Date`), nunca el
    cuerpo. Para saber si alguien contestó no hace falta leer qué dijo, y no
    leerlo es la diferencia entre un contador y un lector de correo ajeno.
    """
    host: str = Field(min_length=3, max_length=200)
    puerto: int = Field(default=993, ge=1, le=65535)
    usuario: str = Field(min_length=3, max_length=200)
    clave: str = Field(min_length=1, max_length=200)
    ssl: bool = True                               # 993 con SSL es lo normal
    carpeta: str = Field(default="INBOX", max_length=100)


class RespuestasIn(BaseModel):
    imap: ImapIn
    # Cuántos días de bandeja mirar. Un mes cubre el ciclo de un correo en
    # frío con su seguimiento; más que eso es releer lo mismo cada vez.
    dias: int = Field(default=30, ge=1, le=180)
    programa: str = Field(default="", max_length=120)


# Cuántos mensajes de la bandeja se miran como mucho. Una casilla comercial
# puede tener decenas de miles y el objetivo es contar respuestas, no indexar
# el correo del usuario: se recorren los más nuevos primero.
TOPE_MENSAJES_IMAP = 2000


def _ids_de_cabecera(valor: str) -> list[str]:
    """Los Message-ID que hay en un `In-Reply-To` o un `References`.

    `References` acumula todo el hilo separado por espacios, y algunos
    clientes meten saltos de línea en el medio: hay que sacarlos entre `<` y
    `>` en vez de partir por espacios.
    """
    return re.findall(r"<[^<>\s]+>", valor or "")


@app.post("/api/respuestas", dependencies=[Depends(requiere_auth)])
def contar_respuestas(entrada: RespuestasIn):
    """Cuenta cuántos de los correos que salieron tuvieron respuesta.

    Cómo, sin guardar a quién se le escribió: cada correo sale con un
    Message-ID nuestro, que queda anotado en las métricas junto al segmento y
    el país del prospecto. Una respuesta trae ese id en `In-Reply-To` (o en
    `References`), así que alcanza con leer las CABECERAS de la bandeja y
    cruzar. El cuerpo del correo no se abre nunca.

    Se puede correr las veces que se quiera: una respuesta ya contada no
    vuelve a contar (dedup por Message-ID original), y si la persona contesta
    tres veces sigue siendo UN prospecto que respondió.
    """
    import email
    import imaplib
    import ssl as modulo_ssl
    from datetime import timedelta

    conocidos = metricas.mensajes_rastreables(entrada.programa)
    if not conocidos:
        # Ningún envío con Message-ID: puede ser que todavía no se mandó nada,
        # o que los envíos sean anteriores a esta función. Decirlo es mejor
        # que devolver "0 respuestas", que se lee como "nadie te contestó".
        return {"revisados": 0, "respuestas": 0, "nuevas": 0, "rastreables": 0,
                "motivo": "sin_mensajes",
                "detalle": "Todavía no hay correos enviados con identificador de "
                           "seguimiento. Mandá una tanda y volvé a probar."}

    _exigir_host_publico(entrada.imap.host)
    try:
        if entrada.imap.ssl:
            buzon = imaplib.IMAP4_SSL(entrada.imap.host, entrada.imap.puerto,
                                      ssl_context=modulo_ssl.create_default_context())
        else:
            buzon = imaplib.IMAP4(entrada.imap.host, entrada.imap.puerto)
        buzon.login(entrada.imap.usuario, entrada.imap.clave)
    except Exception as e:                               # noqa: BLE001
        # Tipo y mensaje del servidor, nunca la clave.
        raise HTTPException(
            502, f"No se pudo conectar al IMAP: {type(e).__name__}: "
                 f"{str(e)[:200]}") from e

    nuevas = 0
    revisados = 0
    try:
        # Sólo lectura: este endpoint no puede marcar como leído, mover ni
        # borrar nada de la casilla del usuario.
        estado, _ = buzon.select(f'"{entrada.imap.carpeta}"', readonly=True)
        if estado != "OK":
            raise HTTPException(502, f"No se pudo abrir «{entrada.imap.carpeta}».")
        desde = (datetime.now(UTC) - timedelta(days=entrada.dias)).strftime("%d-%b-%Y")
        estado, datos = buzon.search(None, "SINCE", desde)
        if estado != "OK":
            raise HTTPException(502, "El servidor IMAP rechazó la búsqueda.")
        ids = (datos[0] or b"").split()
        # Los más nuevos primero: si la casilla es enorme y hay que cortar,
        # que se corte por lo viejo.
        ids = ids[::-1][:TOPE_MENSAJES_IMAP]
        for n in ids:
            estado, partes = buzon.fetch(
                n, "(BODY.PEEK[HEADER.FIELDS (IN-REPLY-TO REFERENCES DATE)])")
            if estado != "OK" or not partes or not isinstance(partes[0], tuple):
                continue
            revisados += 1
            cab = email.message_from_bytes(partes[0][1])
            refs = (_ids_de_cabecera(cab.get("In-Reply-To", ""))
                    + _ids_de_cabecera(cab.get("References", "")))
            for mid in refs:
                meta = conocidos.get(mid)
                if meta and metricas.registrar_respuesta(mid, meta):
                    nuevas += 1
                    break                    # una respuesta por hilo, no por cita
    finally:
        for cerrar in (buzon.close, buzon.logout):
            try:
                cerrar()
            except Exception:                            # noqa: BLE001
                pass

    r = metricas.resumen(entrada.programa)
    return {"revisados": revisados, "nuevas": nuevas,
            "respuestas": r["respuestas"], "rastreables": r["rastreables"],
            "tasa_respuesta": r["tasa_respuesta"],
            "recortado": len(ids) >= TOPE_MENSAJES_IMAP}


class LicenciaIn(BaseModel):
    clave: str = Field(min_length=8, max_length=400)


@app.get("/api/licencia")
def ver_licencia():
    """Qué edición es esta copia y si su licencia está activa. La web
    (serverless) no tiene licencia: ahí manda el cupo gratis."""
    if SIN_ESTADO:
        return {"aplica": False, "edicion": "web"}
    return {"aplica": True, **licencia.estado().a_dict()}


@app.post("/api/licencia/validar")
def validar_licencia(entrada: LicenciaIn):
    """Valida una clave contra el secreto del SERVIDOR. Es lo que llama el
    programa instalado al activarse: así el secreto de firma no viaja adentro
    de ningún .exe. Sin autenticación a propósito — el que activa todavía no
    es usuario de nada, y lo único que se puede hacer acá es preguntar si una
    clave es válida."""
    r = licencia.verificar(entrada.clave)
    if not r["ok"]:
        # 200 con ok:false, no 4xx: el programa distingue «clave inválida» de
        # «no pude llegar al servidor», y un 4xx se confunde con lo segundo.
        return {"ok": False, "motivo": r["motivo"]}
    return {"ok": True, "email": r.get("email", ""), "vence": r.get("vence", "")}


@app.post("/api/licencia", dependencies=[Depends(requiere_auth)])
def activar_licencia(entrada: LicenciaIn):
    """Guarda la clave que el comprador recibió. La firma se verifica contra
    el secreto del dueño: el programa NO puede fabricar claves."""
    if SIN_ESTADO:
        raise HTTPException(400, "La web no usa licencias: usa el cupo gratis.")
    r = licencia.guardar_clave(entrada.clave)
    if not r["ok"]:
        raise HTTPException(422, r["motivo"])
    return {"ok": True, **licencia.estado().a_dict()}


@app.get("/api/geo")
def catalogo_geo(pais: str = "", idioma: str = "es"):
    """Las tres olas vistas desde el país del cliente, más el catálogo mundial
    que llena el selector de país. `pais` vacío = el que sale del idioma."""
    base = geo.resolver_base(pais, "", idioma)
    olas = []
    for nivel, prioridad, codigos in geo.orden_de_olas(base.codigo):
        olas.append({
            "nivel": nivel,
            "prioridad": prioridad,
            "peso": geo.PESO_PRIORIDAD[prioridad],
            "paises": [{"codigo": c, "nombre": geo.nombre_pais(c, idioma),
                        "idioma": geo.obtener(c).idioma} for c in codigos],
        })
    return {
        "olas": olas,
        "idiomas": list(geo.IDIOMAS),
        "pais_base": base.codigo,
        "pais_base_nombre": geo.nombre_pais(base.codigo, idioma),
        "region_base": geo.nombre_region(base.region, idioma),
        # Todos los países elegibles, agrupados por región y ordenados por
        # nombre: es lo que llena el desplegable «Tu país».
        "paises": [
            {"codigo": p.codigo, "nombre": geo.nombre_pais(p.codigo, idioma),
             "region": p.region,
             "region_nombre": geo.nombre_region(p.region, idioma),
             "idioma": p.idioma}
            for p in sorted(geo.paises_por_region(),
                            key=lambda x: (geo.REGIONES.index(x.region),
                                           geo.nombre_pais(x.codigo, idioma)))
        ],
    }


# ---------------------------------------------------------------------------
# Modelos de IA disponibles para la clave del usuario
# ---------------------------------------------------------------------------
class ModelosIaIn(BaseModel):
    proveedor: str = "claude"
    clave: str = Field(default="", max_length=300)


@app.post("/api/ia/modelos", dependencies=[Depends(requiere_auth)])
def modelos_ia(entrada: ModelosIaIn):
    """El botón «Actualizar» de Configuración: le pregunta a la API del
    proveedor elegido qué modelos puede usar ESTA clave ahora mismo, para
    que el selector nunca quede atrás de lo que el proveedor lanzó último.
    La clave viaja en el cuerpo y se descarta al terminar, igual que en una
    corrida — nunca se guarda ni se loguea."""
    from cliente_ia.proveedores.llm import ErrorLLM, listar_modelos
    try:
        return {"modelos": listar_modelos(entrada.proveedor, entrada.clave)}
    except ErrorLLM as e:
        raise HTTPException(422, str(e)) from e


# ---------------------------------------------------------------------------
# Corridas
# ---------------------------------------------------------------------------
class CorridaIn(BaseModel):
    dominio: str = Field(min_length=3, max_length=253)
    modo: str = "demo"
    # Recorte geográfico: "todos" (el país base primero, en proporción),
    # "local" (sólo ese país), "regional" (su región) o "mundo". Para productos
    # que exigen presencia física, «sólo mi país» evita gastar el cupo en
    # empresas inalcanzables.
    mercado: str = "todos"
    # País propio del cliente: el que ocupa la ola local. Vacío = deducilo del
    # TLD del dominio y, si es genérico, del idioma de la interfaz.
    pais: str = Field(default="", max_length=2)
    nombre: str = ""
    firma: str = ""
    idioma: str = "es"
    # Enlaces de los mensajes (banner, video y web), cada uno en el idioma del
    # receptor. Sin nada de esto se derivan del propio dominio del producto.
    sitio: str = ""
    videos: dict[str, str] = Field(default_factory=dict)
    video_en_landing: bool = False
    # Correo del usuario: obligatorio para las búsquedas reales gratis de la
    # web (el del dueño no descuenta). No entra en la corrida ni en logs.
    email: str = Field(default="", max_length=200)
    # Clave de IA pegada por el usuario en Configuración. Vale para esta
    # corrida: no se guarda, no se loguea y no entra en la corrida.
    clave_ia: str = Field(default="", max_length=300)
    # Clave de LICENCIA del que compró. Es lo que hace que el APK y la web
    # de un comprador funcionen igual que el programa de PC.
    #
    # Antes esto no existía y el resultado era un agujero de producto: la
    # licencia sólo la entendía el programa INSTALADO (que guarda estado en
    # disco), y `POST /api/licencia` contesta 400 en serverless — "La web no
    # usa licencias". O sea que quien pagaba y usaba el APK seguía contra el
    # cupo gratis, igual que alguien que no pagó nada. La firma se verifica
    # contra el secreto del SERVIDOR (`licencia.verificar`), así que el
    # cliente no puede fabricarse una.
    licencia_clave: str = Field(default="", max_length=600)
    # Qué modelo hay detrás de la clave: claude | openai | gemini | copilot |
    # grok. Copilot es Azure OpenAI y necesita además la URL del endpoint.
    proveedor_ia: str = "claude"
    endpoint_ia: str = Field(default="", max_length=500)
    # El modelo puntual dentro del proveedor (p. ej. "claude-sonnet-5-5"): lo
    # elige el usuario en Configuración o en Explorar para regular su propio
    # consumo de tokens. Vacío usa el default del servidor. El patrón es el
    # de `llm.RE_MODELO`: el nombre puede terminar dentro de una URL.
    modelo_ia: str = Field(default="", max_length=100,
                           pattern=r"^$|^[A-Za-z0-9][A-Za-z0-9._:\-]{0,99}$")
    # Competidores que el usuario YA conoce (dominios, hasta 10). Ningún
    # modelo conoce a todas las empresas chicas de un mercado chico: esto
    # deja que el dueño los nombre y el motor los integre y verifique
    # (pipeline._sembrar_competidores).
    competidores: list[str] = Field(default_factory=list, max_length=10)
    # Hasta mil por corrida — los tramos del selector (50/100/200/500/1000).
    # La corrida de mil pesa ~1,7 MB en JSON: entra en el límite de Vercel.
    prospectos: int = Field(default=pipeline.LIMITE_PROSPECTOS_DEFAULT, ge=5, le=1000)
    decisores: int = Field(default=pipeline.DECISORES_POR_EMPRESA_DEFAULT, ge=1, le=5)
    emails: int = Field(default=pipeline.LIMITE_EMAILS_DEFAULT, ge=1, le=300)


def _lanzar(entrada: CorridaIn, corrida_id: str) -> None:
    def guardar_avance(c: Corrida):
        with _lock:
            almacen.guardar(c)

    try:
        pipeline.ejecutar(
            entrada.dominio, modo=entrada.modo,
            limite_prospectos=entrada.prospectos,
            decisores_por_empresa=entrada.decisores,
            limite_emails=entrada.emails,
            idioma_ui=entrada.idioma, firma=entrada.firma, nombre=entrada.nombre,
            enlaces=_config_enlaces(entrada),
            al_avanzar=guardar_avance, corrida_id=corrida_id,
            clave_ia=entrada.clave_ia,
            proveedor_ia=entrada.proveedor_ia,
            endpoint_ia=entrada.endpoint_ia,
            modelo_ia=entrada.modelo_ia,
            mercado=entrada.mercado,
            pais_base=entrada.pais,
            competidores_conocidos=entrada.competidores,
        )
    finally:
        with _lock:
            _en_curso.discard(corrida_id)


def _config_enlaces(entrada: CorridaIn) -> dict:
    return {"sitio": entrada.sitio or entrada.dominio,
            "videos": {k: v for k, v in entrada.videos.items() if k in geo.IDIOMAS},
            "video_en_landing": entrada.video_en_landing}


def _ejecutar_sin_estado(entrada: CorridaIn, al_avanzar=None):
    t0 = time.monotonic()
    corrida = pipeline.ejecutar(
        entrada.dominio, modo=entrada.modo,
        limite_prospectos=entrada.prospectos,
        decisores_por_empresa=entrada.decisores,
        limite_emails=entrada.emails,
        idioma_ui=entrada.idioma, firma=entrada.firma, nombre=entrada.nombre,
        enlaces=_config_enlaces(entrada),
        clave_ia=entrada.clave_ia,
        proveedor_ia=entrada.proveedor_ia,
        endpoint_ia=entrada.endpoint_ia,
        modelo_ia=entrada.modelo_ia,
        mercado=entrada.mercado,
        pais_base=entrada.pais,
        al_avanzar=al_avanzar,
        presupuesto_ia=PRESUPUESTO_IA_SERVERLESS,
        competidores_conocidos=entrada.competidores,
    )
    # Una línea por corrida en el log del servidor (sin secretos): fue lo
    # que faltó cuando el modo IA "no funcionaba" y no se veía por qué.
    reales = sum(1 for p in corrida.prospectos if not p.sintetico)
    print(f"[corrida] modo={corrida.modo} estado={corrida.estado} "
          f"{time.monotonic() - t0:.0f}s competidores={len(corrida.competidores)} "
          f"prospectos_reales={reales}/{len(corrida.prospectos)} "
          f"avisos={corrida.avisos or 'ninguno'}", flush=True)
    return corrida


@app.post("/api/corridas", dependencies=[Depends(requiere_auth)])
def crear_corrida(entrada: CorridaIn, request: Request, stream: int = 0):
    if entrada.modo not in proveedores.MODOS:
        raise HTTPException(422, f"Modo inválido: {entrada.modo}")
    if geo.normalizar_nivel(entrada.mercado) != entrada.mercado \
            and entrada.mercado not in ("todos", "latam"):
        raise HTTPException(422, f"Mercado inválido: {entrada.mercado}")
    if entrada.proveedor_ia not in ("claude", "openai", "gemini", "copilot", "grok"):
        raise HTTPException(422, f"Proveedor de IA inválido: {entrada.proveedor_ia}")
    if entrada.endpoint_ia:
        _exigir_host_publico(_host_de(entrada.endpoint_ia))

    # Programa instalado (no serverless): manda la LICENCIA, no el cupo. La
    # demo sintética queda libre siempre — es la vidriera y no consume nada.
    if not SIN_ESTADO and entrada.modo != "demo":
        lic = licencia.estado()
        if not lic.activa:
            raise HTTPException(402, lic.motivo or
                                "La licencia de este programa no está activa.")

    if SIN_ESTADO:
        # Con clave pegada en la interfaz el modo IA corre igual: la clave
        # viaja en esta petición y no queda en ningún lado del servidor.
        if entrada.modo not in modos_en_serverless() and not entrada.clave_ia:
            raise HTTPException(422,
                "El modo de investigación con IA necesita una clave de la API "
                "de Claude: pegala en Configuración, o definí ANTHROPIC_API_KEY "
                "en el servidor. Mientras tanto usá «demo» o «leer mi sitio».")

        # Cupo gratis de la web: sólo las búsquedas reales lo gastan, y piden
        # un correo válido (el del dueño no descuenta). Con clave propia
        # pegada, el costo de la IA lo paga el usuario en su propia cuenta —
        # no el servidor — así que tampoco descuenta cupo ni pide correo.
        usadas = 0
        correo = entrada.email.strip().lower()
        cuenta = (entrada.modo != "demo" and not _es_owner(request)
                  and not entrada.clave_ia
                  # El que PAGÓ no gasta cupo ni tiene que dejar el correo:
                  # su licencia vale lo mismo en el APK que en el .exe.
                  and not _licencia_activa(entrada.licencia_clave))
        if cuenta:
            if not _EMAIL_RE.match(correo):
                raise HTTPException(422,
                    "Las búsquedas reales gratis piden un correo válido: "
                    "escribilo en el formulario de Explorar y lanzá de nuevo.")
            # El correo del dueño es público (sale en la portada): vale como
            # cortesía para «leer mi sitio», que no cuesta nada, pero no para
            # la IA que paga la clave del SERVIDOR. Si no, cualquiera que lo
            # escribiera en el formulario gastaba ese crédito sin tope. Para
            # eso el dueño tiene su código (`MVCLIENTE_OWNER`).
            if _es_owner_email(correo) and entrada.modo != "llm":
                cuenta = False
        if cuenta:
            usadas = max(_cupo_usado(request), _cupo_por_email.get(correo, 0))
            if usadas >= CUPO_GRATIS:
                raise HTTPException(402,
                    f"Se terminaron las {CUPO_GRATIS} búsquedas reales gratis "
                    "de la web. La demo sigue libre, y el programa completo "
                    "(PC + Android, sin límite y con tus claves) se compra "
                    "desde la sección Precios de la portada.")
            usadas += 1
            # Los dos dicts con el MISMO tope: la IP sale de X-Forwarded-For,
            # que el cliente controla, así que sin cota un atacante inflaba
            # _cupo_por_ip con IPs al azar hasta comerse la memoria. El de
            # correo ya tenía tope; el de IP no — quedaba la asimetría.
            ip = _ip_de(request)
            if ip in _cupo_por_ip or len(_cupo_por_ip) < 50000:
                _cupo_por_ip[ip] = usadas
            if correo in _cupo_por_email or len(_cupo_por_email) < 50000:
                _cupo_por_email[correo] = usadas

        if stream:
            # La corrida va saliendo por fases (NDJSON): el navegador pinta
            # empresa, competidores, campañas y prospectos a medida que
            # existen, en vez de mirar "Buscando…" un par de minutos.
            cola: colas.Queue = colas.Queue()

            def correr():
                try:
                    corrida = _ejecutar_sin_estado(
                        entrada, al_avanzar=lambda c: cola.put(c.a_dict()))
                    final = corrida.a_dict()
                    # Se guarda ANTES de mandarla: si el celular ya cortó la
                    # transmisión, es la única copia que va a ver.
                    if almacen_kv.activo():
                        almacen_kv.guardar_corrida(corrida.id, final)
                    cola.put(final)
                except Exception as e:                  # noqa: BLE001
                    cola.put({"estado": "error", "error": f"{type(e).__name__}: {e}"})
                finally:
                    cola.put(None)

            def generar():
                hilo = threading.Thread(target=correr, daemon=True)
                hilo.start()
                while True:
                    try:
                        item = cola.get(timeout=LATIDO_SEGUNDOS)
                    except colas.Empty:
                        # Latido: una línea vacía (el navegador la ignora).
                        # Entre fase y fase pasaba más de un minuto sin un
                        # byte, y las redes móviles cortan las conexiones
                        # calladas: la búsqueda terminaba bien en el servidor
                        # y el celular mostraba «se cortó la conexión».
                        yield "\n"
                        continue
                    if item is None:
                        break
                    yield json.dumps(item, ensure_ascii=False) + "\n"

            respuesta = StreamingResponse(generar(),
                                          media_type="application/x-ndjson")
            if cuenta:
                _poner_cookie_cupo(respuesta, usadas)
            return respuesta

        corrida = _ejecutar_sin_estado(entrada)
        if corrida.estado == "error":
            raise HTTPException(502, corrida.error or "La corrida falló")
        # La corrida entera, ya terminada: no hay dónde guardarla ni a quién
        # preguntarle después.
        respuesta = JSONResponse(corrida.a_dict())
        if cuenta:
            _poner_cookie_cupo(respuesta, usadas)
        return respuesta

    with _lock:
        if len(_en_curso) >= MAX_CORRIDAS_PARALELAS:
            raise HTTPException(429, "Hay demasiadas corridas en curso — probá en un minuto")
        corrida_id = secrets.token_hex(6)
        _en_curso.add(corrida_id)
    _ejecutor.submit(_lanzar, entrada, corrida_id)
    return {"id": corrida_id, "estado": "corriendo",
            # Con la clave pegada, `llm` corre como `llm` — sin pasarla, esto
            # informaba "web" para una corrida que sí usa IA.
            "modo": proveedores.modo_efectivo(entrada.modo, entrada.clave_ia)}


@app.get("/api/corridas", dependencies=[Depends(requiere_auth)])
def listar_corridas(limite: int = 50):
    return {"corridas": almacen.listar(max(1, min(limite, 200)))}


@app.get("/api/corridas/{corrida_id}", dependencies=[Depends(requiere_auth)])
def ver_corrida(corrida_id: str):
    try:
        corrida = almacen.cargar(corrida_id)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    if corrida is None and almacen_kv.activo():
        # Web sin estado: la corrida que terminó mientras la transmisión
        # estaba cortada (ver `almacen_kv.guardar_corrida`).
        guardada = almacen_kv.leer_corrida(corrida_id)
        if guardada:
            return guardada
    if corrida is None:
        # Recién lanzada: el primer guardado puede no haber ocurrido todavía.
        # Devolver 404 haría que el frontend abandone el sondeo apenas empieza.
        with _lock:
            arrancando = corrida_id in _en_curso
        if arrancando:
            return {"id": corrida_id, "estado": "corriendo", "pasos": [],
                    "prospectos": [], "decisores": [], "emails": [],
                    "competidores": [], "campanas": [], "empresa": None,
                    "resumen": {}, "dominio": "", "modo": "", "error": ""}
        raise HTTPException(404, "No existe esa corrida")
    return corrida.a_dict()


@app.delete("/api/corridas/{corrida_id}", dependencies=[Depends(requiere_auth)])
def borrar_corrida(corrida_id: str):
    try:
        return {"borrada": almacen.borrar(corrida_id)}
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


def _cargar_o_404(corrida_id: str) -> Corrida:
    try:
        corrida = almacen.cargar(corrida_id)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    if corrida is None:
        raise HTTPException(404, "No existe esa corrida")
    return corrida


def _nombre_descarga(corrida: Corrida, ext: str) -> str:
    """Nombre de archivo seguro para el header Content-Disposition. El dominio
    llega de la corrida (entrada de red en el POST directo) y sólo se le
    quitaba la barra: comillas o CR/LF colaban parámetros o rompían el header.
    Acá se deja sólo lo alfanumérico, punto y guiones."""
    base = f"{corrida.dominio}_{corrida.id}"
    limpio = re.sub(r"[^A-Za-z0-9._-]", "_", base).strip("._") or "corrida"
    return f"{limpio[:100]}.{ext}"


def _csv_o_422(corrida: Corrida) -> str:
    """El CSV, o 422 si la corrida (reconstruida de un cuerpo no confiable)
    tiene tipos que rompen la serialización. `a_csv` hace `round(score)` y
    `join(senales)` fuera de toda validación: un score="abc" daba 500."""
    try:
        return exportar.a_csv(corrida)
    except (TypeError, ValueError, KeyError, AttributeError) as e:
        raise HTTPException(422, f"Corrida inválida para exportar: {e}") from e


@app.get("/api/corridas/{corrida_id}/csv", dependencies=[Depends(requiere_auth)])
def exportar_csv(corrida_id: str):
    corrida = _cargar_o_404(corrida_id)
    return PlainTextResponse(
        _csv_o_422(corrida), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="{_nombre_descarga(corrida, "csv")}"'})


@app.get("/api/corridas/{corrida_id}/xlsx", dependencies=[Depends(requiere_auth)])
def exportar_xlsx(corrida_id: str):
    corrida = _cargar_o_404(corrida_id)
    return _respuesta_xlsx(corrida)


def _respuesta_xlsx(corrida: Corrida):
    try:
        destino = exportar.guardar_xlsx(corrida)
    except RuntimeError as e:
        raise HTTPException(501, str(e)) from e
    except (TypeError, ValueError, KeyError, AttributeError) as e:
        # Cuerpo reconstruido con tipos inválidos: 422, no 500.
        raise HTTPException(422, f"Corrida inválida para exportar: {e}") from e
    return FileResponse(destino, filename=destino.name,
                        media_type="application/vnd.openxmlformats-officedocument."
                                   "spreadsheetml.sheet")


def _desde_cuerpo(datos: dict) -> Corrida:
    """
    Reconstruye la corrida que manda el navegador. Sin estado no hay dónde
    buscarla: la tiene el cliente, y la manda para que el servidor arme el
    archivo. Se valida acá porque es entrada de red, no un JSON de confianza.
    """
    try:
        return modelos.desde_dict(datos)
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(422, f"Corrida inválida: {e}") from e


@app.post("/api/exportar/csv", dependencies=[Depends(requiere_auth)])
def exportar_csv_directo(corrida: dict):
    c = _desde_cuerpo(corrida)
    return PlainTextResponse(
        _csv_o_422(c), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="{_nombre_descarga(c, "csv")}"'})


@app.post("/api/exportar/xlsx", dependencies=[Depends(requiere_auth)])
def exportar_xlsx_directo(corrida: dict):
    return _respuesta_xlsx(_desde_cuerpo(corrida))


# ---------------------------------------------------------------------------
# Frontend (build de React). Va al final: las rutas /api ya quedaron tomadas.
# ---------------------------------------------------------------------------
_DIST = rutas.dir_frontend()
if (_DIST / "index.html").exists():
    app.mount("/assets", StaticFiles(directory=_DIST / "assets"), name="assets")

    @app.get("/{ruta:path}", include_in_schema=False)
    def spa(ruta: str):
        # El router de React usa hash (#/...), así que cualquier ruta que no
        # sea un archivo real devuelve el index y el navegador resuelve.
        #
        # La comprobación de contención NO es decorativa: `_DIST / ruta` con
        # un `../` en el medio apunta fuera del build y serviría cualquier
        # archivo del disco. Hoy Starlette normaliza la ruta antes de llegar
        # acá, pero eso es un detalle del framework, no una garantía de este
        # endpoint — se verifica igual.
        if ruta:
            try:
                archivo = (_DIST / ruta).resolve()
                if archivo.is_file() and archivo.is_relative_to(_DIST.resolve()):
                    return FileResponse(archivo)
            except (OSError, ValueError):
                pass                                # ruta inválida → cae al index
        return FileResponse(_DIST / "index.html")
else:                                                    # pragma: no cover
    @app.get("/", include_in_schema=False)
    def sin_build():
        return Response(
            "<h1>MV Cliente IA</h1><p>Falta compilar el frontend: "
            "<code>cd webapp/frontend && npm install && npm run build</code></p>",
            media_type="text/html")
