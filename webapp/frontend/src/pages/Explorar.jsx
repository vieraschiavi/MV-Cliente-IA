import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, apiStream, descargar, ErrorApi, fmtScore, getClaveIA, getEmail, getEndpointIA, getLicenciaClave, getModeloIA, getProveedorIA, setEmail, setModeloIA, urlSegura } from "../api.js";
import { Aviso, etiquetasOla, Idioma, Kpis, Ola, Vacio } from "../componentes/Comunes.jsx";
import { Icono } from "../componentes/Iconos.jsx";
import SelectorModelo from "../componentes/SelectorModelo.jsx";
import { getCorridaId, setCorridaId, setCorridaLocal, useCorrida } from "../estado.js";
import { getIdioma, mensajeDeError, t } from "../i18n/index.js";

// El orden es el del pipeline (cliente_ia/modelos.py:FASES) y es el que se
// numera 1..6 en pantalla.
const FASES = ["investigar", "competencia", "campanas", "prospectos", "decisores", "emails"];
const CUANTOS_EN_RESUMEN = 6;
// Un icono por red, compartido entre las búsquedas de clientes (fase 3) y
// las redes que un competidor declara en su propio sitio (fase 2): la
// misma red se dibuja igual en los dos lugares.
const ICONO_RED = { linkedin: "maletin", facebook: "pulgar", instagram: "camara",
                    tiktok: "musica", x: "equis", reddit: "burbuja", buscador: "globo",
                    web: "globo" };

function Fase({ n, clave, paso, abierta, alternar, children }) {
  const estado = paso?.estado || "pendiente";
  const hay = (paso?.items || 0) > 0;
  return (
    <section className={`fase ${estado} ${abierta ? "abierta on" : ""}`}>
      <button className="fase-cab" onClick={alternar} aria-expanded={abierta}>
        <span className="fase-num">
          {estado === "listo" ? <Icono nombre="chequeo" tam={14} /> : n}
        </span>
        <span className="fase-txt">
          <b>{t(`fase.${clave}.n`)}</b>
          <small>{paso?.detalle || t(`fase.${clave}.d`)}</small>
        </span>
        <span className="fase-meta">
          {estado === "corriendo" ? <i className="latido" /> : null}
          {hay ? <span className="tnum">{paso.items}</span> : null}
          {paso?.ms ? <span className="ms tnum">{paso.ms} ms</span> : null}
          <span className="chev"><Icono nombre="chevron" tam={16} /></span>
        </span>
      </button>
      {abierta ? <div className="fase-cuerpo">{children}</div> : null}
    </section>
  );
}

/** La afinidad medida en una palabra. Los cortes son los del motor
 *  (cliente_ia/segmento.py): si se tocan allá, se tocan acá. */
function claseAfinidad(v) {
  if (v >= 0.30) return "alta";
  if (v >= 0.15) return "media";
  return "baja";
}

/**
 * Una tarjeta de competidor, con las redes que ÉL MISMO declara en su
 * sitio (web/linkedin/instagram/facebook/tiktok, leídas sin visitar
 * ninguna de esas redes — ver cliente_ia/proveedores/contactos.py). «web»
 * no se repite acá: el dominio ya es el título de la tarjeta.
 */
function compacto(n) {
  try {
    return new Intl.NumberFormat(getIdioma(), { notation: "compact", maximumFractionDigits: 1 }).format(n);
  } catch {
    return String(n);
  }
}

/**
 * El detalle de cada cifra, con su fuente y su fecha: es una foto pública de
 * ese día (cliente_ia/redes_publicas.py), no un número del modelo. Cuando la
 * red pidió iniciar sesión se dice eso, sin estimar nada.
 */
function ayudaMetrica(red, m) {
  if (!m) return `${red} · ${t("competencia.redes_ayuda")}`;
  if (m.estado !== "ok") return `${red} · ${t("competencia.metrica_nd")}`;
  const partes = [`${m.seguidores.toLocaleString(getIdioma())} ${t("competencia.seguidores")}`];
  if (m.publicaciones != null) partes.push(`${m.publicaciones.toLocaleString(getIdioma())} ${t("competencia.publicaciones")}`);
  if (m.me_gusta != null) partes.push(`${m.me_gusta.toLocaleString(getIdioma())} ${t("competencia.me_gusta")}`);
  return `${red} · ${partes.join(" · ")}\n${t("competencia.metrica_fuente", { fecha: m.fecha })}`;
}

function TarjetaCompetidor({ c }) {
  const redes = Object.entries(c.redes || {}).filter(([red]) => red !== "web");
  return (
    <div className="comp">
      <div className="comp-cab">
        <span className="fav">{(c.nombre || c.dominio)[0].toUpperCase()}</span>
        <span className="dom" title={c.posicionamiento}>{c.dominio}</span>
        {/* El país a la vista: es lo que permite VER que el filtro de
            mercado se aplicó (o leer el aviso si ningún competidor tiene
            base local). */}
        {c.pais ? <span className="pill mundo">{c.pais}</span> : null}
        {/* Dos números distintos a propósito: el gris es el solapamiento
            que DECLARA el modelo; el verde es la afinidad MEDIDA sobre la
            web del competidor. Cuando no coinciden, el que vale es el
            medido. */}
        {c.afinidad >= 0 ? (
          <span className={`afin ${claseAfinidad(c.afinidad)}`}
                title={t("competencia.afinidad_ayuda")}>
            {t(`competencia.afin_${claseAfinidad(c.afinidad)}`)}
          </span>
        ) : null}
        <span className="sol tnum" title={t("competencia.solapamiento_ayuda")}>
          {Math.round((c.solapamiento || 0) * 100)}%
        </span>
      </div>
      {c.barrio || c.ciudad ? (
        <div className="comp-lugar con-ico" title={c.direccion || ""}>
          <Icono nombre="pin" tam={13} />
          <span>{[c.barrio, c.ciudad].filter(Boolean).join(" · ")}</span>
        </div>
      ) : null}
      {redes.length ? (
        <div className="comp-redes">
          {redes.map(([red, url]) => {
            const m = (c.metricas || {})[red];
            const ok = m && m.estado === "ok";
            return (
              <a key={red} href={urlSegura(url)} target="_blank" rel="noreferrer"
                 className={`red-met${m && !ok ? " nd" : ""}`} title={ayudaMetrica(red, m)}>
                <Icono nombre={ICONO_RED[red] || "globo"} tam={14} />
                {ok ? <span className="tnum">{compacto(m.seguidores)}</span> : null}
                {m && !ok ? <span>—</span> : null}
              </a>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

/**
 * Los competidores agrupados por ola geográfica — la misma noción que ya
 * tienen campañas y prospectos (cliente_ia/modelos.py:Competidor.nivel).
 * Los que llegaron sin país conocido (una corrida vieja, o un proveedor que
 * no lo supo) van aparte, sin inventarles una zona.
 */
/**
 * Dentro de cada ola, por ciudad (y en la tarjeta, el barrio): «por zona»
 * quería decir hasta el barrio. Las ciudades con más competidores primero;
 * los que no publican dirección van al final, sin encabezado inventado.
 */
function porCiudad(lista) {
  const grupos = new Map();
  for (const c of lista) {
    const k = c.ciudad || "";
    if (!grupos.has(k)) grupos.set(k, []);
    grupos.get(k).push(c);
  }
  const conCiudad = [...grupos.entries()].filter(([k]) => k);
  // Si nadie publicó ciudad, la ola queda como estaba: una grilla sola.
  if (!conCiudad.length) return [["", lista]];
  conCiudad.sort((a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0]));
  for (const [, l] of conCiudad) l.sort((a, b) => (a.barrio || "").localeCompare(b.barrio || ""));
  return grupos.has("") ? [...conCiudad, ["", grupos.get("")]] : conCiudad;
}

function CompetenciaPorZona({ corrida }) {
  const etiquetas = etiquetasOla(corrida);
  const niveles = ["local", "regional", "mundo"];
  const porNivel = { local: [], regional: [], mundo: [] };
  const sinZona = [];
  for (const c of corrida.competidores) {
    (porNivel[c.nivel] || sinZona).push(c);
  }
  const hayZonas = niveles.some((n) => porNivel[n].length);
  return (
    <>
      {niveles.filter((n) => porNivel[n].length).map((n) => (
        <div className="comp-zona" key={n}>
          <h4 className="sub"><Ola nivel={n} etiquetas={etiquetas} /></h4>
          {porCiudad(porNivel[n]).map(([ciudad, lista], i, grupos) => (
            <div className="comp-ciudad" key={ciudad || "-"}>
              {ciudad ? (
                <h5 className="con-ico"><Icono nombre="pin" tam={13} />{ciudad}
                  <span className="tnum">{lista.length}</span></h5>
              ) : grupos.length > 1 ? (
                // Sin rótulo quedaban pegados a la última ciudad, como si
                // estuvieran ahí.
                <h5>{t("competencia.sin_direccion")}
                  <span className="tnum">{lista.length}</span></h5>
              ) : null}
              <div className="comp-grid">
                {lista.map((c) => <TarjetaCompetidor c={c} key={c.dominio} />)}
              </div>
            </div>
          ))}
        </div>
      ))}
      {sinZona.length ? (
        <div className="comp-zona">
          {hayZonas ? <h4 className="sub">{t("competencia.sin_zona")}</h4> : null}
          <div className="comp-grid">
            {sinZona.map((c) => <TarjetaCompetidor c={c} key={c.dominio} />)}
          </div>
        </div>
      ) : null}
    </>
  );
}

/**
 * Buscar MÁS clientes del mismo segmento en las redes.
 *
 * Son consultas, no resultados: LinkedIn e Instagram prohíben el scraping y lo
 * bloquean, así que una lista "automática" sería inventada o frágil. El porqué
 * completo está en cliente_ia/busqueda_social.py. Lo que sí se automatiza es
 * escribir la consulta correcta — que es donde estaba el trabajo: nadie sabe
 * de memoria el operador de búsqueda de gente por rubro de LinkedIn.
 */
function BusquedasRedes({ corrida }) {
  const bloques = corrida.busquedas || [];
  const [abierto, setAbierto] = useState("");
  if (!bloques.length) return null;
  const ICONO = ICONO_RED;
  return (
    <div className="busquedas">
      <h4 className="sub">{t("busquedas.titulo")}</h4>
      <p className="nota" style={{ marginTop: 0 }}>{t("busquedas.ayuda")}</p>
      {(corrida.palabras_segmento || []).length ? (
        <p className="nota">
          {t("busquedas.palabras")}{" "}
          {corrida.palabras_segmento.slice(0, 6).map((w) => (
            <span className="clave" key={w}>{w}</span>
          ))}
        </p>
      ) : null}
      {bloques.map((b) => (
        <div className="bloque-busqueda" key={b.campana_id}>
          <button type="button" className="desplegar con-ico"
                  aria-expanded={abierto === b.campana_id}
                  onClick={() => setAbierto(abierto === b.campana_id ? "" : b.campana_id)}>
            <Icono nombre="chevron" tam={15}
                   className={abierto === b.campana_id ? "" : "cuarto"} />
            {b.sector}
            <Ola nivel={b.nivel} etiquetas={etiquetasOla(corrida)} />
          </button>
          {abierto === b.campana_id ? (
            <div className="lista-busqueda">
              {b.busquedas.map((q) => (
                <a key={`${q.red}-${q.etiqueta}`} className="busq con-ico"
                   href={urlSegura(q.url)} target="_blank" rel="noreferrer"
                   title={q.consulta}>
                  <Icono nombre={ICONO[q.red] || "globo"} tam={15} />
                  <span className="red">{q.red}</span>
                  <span className="que">{q.etiqueta}</span>
                  <Icono nombre="enlace_externo" tam={13} />
                </a>
              ))}
            </div>
          ) : null}
        </div>
      ))}
    </div>
  );
}

function DatoEmpresa({ etiqueta, valor }) {
  if (!valor || (Array.isArray(valor) && !valor.length)) return null;
  return (
    <p style={{ margin: "0 0 10px", fontSize: 13 }}>
      <span style={{ color: "var(--muted)", fontWeight: 700 }}>{etiqueta}: </span>
      {Array.isArray(valor) ? valor.join(" · ") : valor}
    </p>
  );
}

export default function Explorar() {
  const nav = useNavigate();
  const [id, setId] = useState(getCorridaId());
  const { corrida, error } = useCorrida(id);
  const [form, setForm] = useState({
    dominio: "mvkobranzaia.com", nombre: "MV Kobra AI", modo: "demo", prospectos: 50,
    // Recorte geográfico: "todos" mantiene el país propio primero en
    // proporción; "local" es para productos que exigen presencia física.
    mercado: "todos",
    // País propio del cliente: el que va primero en las tres olas. Vacío = que
    // lo deduzca el backend del TLD del dominio.
    pais: "",
    // Enlaces del mensaje: el banner, el video y la web que llevan el correo y
    // el mensaje de LinkedIn, cada uno en el idioma del receptor.
    sitio: "", video_en_landing: true, videos: { es: "", pt: "", en: "" },
    // Competidores que el usuario YA conoce (dominios separados por coma).
    // Ningún modelo conoce a todas las empresas chicas de un mercado chico:
    // el que mejor conoce a su competencia es el dueño del producto.
    competidores: "",
  });
  const [verEnlaces, setVerEnlaces] = useState(false);
  // El backend dice qué modos puede correr de verdad: sin ANTHROPIC_API_KEY
  // el modo con IA no se ofrece (caería en silencio a «leer mi sitio» y el
  // usuario creería que la IA no busca nada — pasó en el despliegue público).
  const [salud, setSalud] = useState(null);
  useEffect(() => { api("/api/salud").then(setSalud).catch(() => {}); }, []);
  // Catálogo mundial de países y las olas vistas desde el elegido. Se vuelve a
  // pedir al cambiar el país porque las etiquetas del filtro de mercado dicen
  // el nombre del país y el de SU región, no "LATAM" para todo el mundo.
  const [geo, setGeo] = useState(null);
  useEffect(() => {
    api(`/api/geo?idioma=${getIdioma()}`
        + (form.pais ? `&pais=${form.pais}` : ""))
      .then(setGeo).catch(() => {});
  }, [form.pais]);
  const nombrePais = geo?.pais_base_nombre || "";
  const nombreRegion = geo?.region_base || "";
  // Los países del selector llegan ya ordenados por región; se agrupan acá
  // para poder pintarlos en <optgroup> sin recorrer la lista tres veces.
  const porRegion = (geo?.paises || []).reduce((acc, p) => {
    (acc[p.region_nombre] ||= []).push(p);
    return acc;
  }, {});
  // Cupo gratis de la web pública: cuántas búsquedas reales quedan. Se pide
  // con el correo guardado para que el del dueño se vea sin límite.
  const [cupo, setCupo] = useState(null);
  const [email, setEmailLocal] = useState(getEmail());
  const traerCupo = () => api("/api/cupo"
    + (getEmail() ? `?email=${encodeURIComponent(getEmail())}` : ""))
    .then(setCupo).catch(() => {});
  useEffect(() => { traerCupo(); }, []);
  // El modo IA se ofrece si el servidor puede correrlo (tiene clave propia) o
  // si el usuario pegó la suya en Configuración: en ese caso la clave viaja
  // con la corrida. Antes de la respuesta de salud se muestra, como siempre.
  const hayLLM = !salud || Boolean(salud.modos?.includes("llm")) || Boolean(getClaveIA());
  // Con clave propia pegada, el costo de la IA lo paga el usuario en su
  // propia cuenta: el servidor no cobra cupo ni pide correo por esa corrida
  // (webapp/backend/api.py:crear_corrida). La interfaz refleja lo mismo para
  // no pedir de más ni mostrar un aviso de límite que no aplica.
  const propiaClave = form.modo === "llm" && Boolean(getClaveIA());
  // Si el servidor no ofrece IA y el modo elegido era «llm», se baja a «web»
  // en vez de dejar el select apuntando a una opción que ya no existe.
  useEffect(() => {
    if (salud && !hayLLM) {
      setForm((f) => (f.modo === "llm" ? { ...f, modo: "web" } : f));
    }
  }, [salud, hayLLM]);
  const [modeloIA, setModeloIALocal] = useState(() => getModeloIA(getProveedorIA()));
  const [lanzando, setLanzando] = useState(false);
  const [errLanzar, setErrLanzar] = useState("");
  const [abierta, setAbierta] = useState("investigar");
  const [tocada, setTocada] = useState(false);

  const pasos = Object.fromEntries((corrida?.pasos || []).map((p) => [p.clave, p]));
  const hechas = (corrida?.pasos || []).filter((p) => p.estado === "listo").length;
  const corriendo = corrida?.estado === "corriendo" || corrida?.estado === "pendiente";

  // Mientras corre, la fase abierta sigue a la que está trabajando — es lo que
  // hace que se vea como un proceso y no como una lista estática. En cuanto el
  // usuario abre una a mano deja de moverse solo (`tocada`).
  useEffect(() => {
    if (tocada || !corrida) return;
    const activa = (corrida.pasos || []).find((p) => p.estado === "corriendo");
    if (activa) setAbierta(activa.clave);
    else if (corrida.estado === "listo") setAbierta("prospectos");
  }, [corrida, tocada]);

  const lanzar = async (e) => {
    e.preventDefault();
    setErrLanzar("");
    setLanzando(true);
    setEmail(email);                     // queda para la próxima visita
    // La búsqueda con IA dura un par de minutos: con la pantalla apagada el
    // celular suelta la conexión. Donde el navegador lo permite, se la
    // mantiene encendida mientras busca.
    let pantalla = null;
    try {
      pantalla = await navigator.wakeLock?.request("screen");
    } catch {
      pantalla = null;                   // sin permiso o sin soporte: sigue igual
    }
    try {
      const cuerpo = {
        dominio: form.dominio.trim(),
        nombre: form.nombre.trim(),
        modo: form.modo,
        mercado: form.mercado,
        pais: form.pais,
        // El idioma de la interfaz: los nombres de olas, regiones y fases
        // que arma el servidor salen en este idioma (antes iba «es» fijo).
        idioma: getIdioma(),
        prospectos: Number(form.prospectos) || 60,
        sitio: form.sitio.trim() || form.dominio.trim(),
        video_en_landing: form.video_en_landing,
        videos: Object.fromEntries(
          Object.entries(form.videos).filter(([, v]) => v.trim())),
        competidores: form.competidores.split(",")
          .map((c) => c.trim()).filter(Boolean).slice(0, 10),
        // El correo sólo hace falta para las búsquedas reales de la web
        // pública (cuenta el cupo gratis; el del dueño no descuenta).
        ...(form.modo !== "demo" && email.trim() ? { email: email.trim() } : {}),
        // La clave sólo viaja cuando la corrida la necesita; el proveedor, el
        // endpoint (Copilot/Azure) y el modelo elegido acompañan para que el
        // servidor sepa a qué API y con qué modelo llamar con ella.
        ...(form.modo === "llm" && getClaveIA()
          ? { clave_ia: getClaveIA(), proveedor_ia: getProveedorIA(),
              endpoint_ia: getEndpointIA(), modelo_ia: getModeloIA(getProveedorIA()) }
          : {}),
        // La licencia del comprador: en el APK y en la web es lo que lo
        // exime del cupo gratis (el .exe la activa contra su disco, pero
        // el backend serverless no guarda estado — ver api.js:getLicenciaClave).
        ...(getLicenciaClave() ? { licencia_clave: getLicenciaClave() } : {}),
      };
      let r;
      if (salud?.sin_estado) {
        // Sin estado, la corrida llega POR FASES (streaming NDJSON): cada
        // línea es la corrida hasta ese momento, se guarda y la pantalla se
        // va pintando — empresa, competidores, campañas, prospectos…
        setTocada(false);
        r = await apiStream("/api/corridas?stream=1", cuerpo, (parcial) => {
          if (parcial && parcial.id) {
            setCorridaLocal(parcial);
            setCorridaId(parcial.id);
            setId(parcial.id);
          }
        });
        if (r && r.estado === "error") {
          throw new ErrorApi(r.error || "La corrida falló", 502);
        }
      } else {
        r = await api("/api/corridas", { metodo: "POST", cuerpo });
        if (r.estado === "listo" || r.pasos?.length) setCorridaLocal(r);
      }
      if (r && r.id) {
        setCorridaId(r.id);
        setId(r.id);
      }
      setTocada(false);
      setAbierta(r && r.estado === "listo" ? "prospectos" : "investigar");
      traerCupo();                       // la búsqueda real pudo gastar cupo
    } catch (e2) {
      const recuperada = e2.cortada && e2.parcial?.id
        ? await recuperar(e2.parcial.id) : null;
      if (recuperada) {
        setErrLanzar("");
        setAbierta(recuperada.estado === "listo" ? "prospectos" : "investigar");
      } else {
        setErrLanzar(`${t("explorar.error")}: ${mensajeDeError(e2.message)}`);
      }
    } finally {
      setLanzando(false);
      pantalla?.release?.().catch(() => {});
    }
  };

  // Se cortó la transmisión, pero el servidor sigue calculando y guarda el
  // resultado una hora (cliente_ia/almacen_kv.py): se le pregunta cada pocos
  // segundos. Antes la búsqueda terminaba bien en el servidor y en el
  // celular sólo quedaba «se cortó la conexión».
  const recuperar = async (corridaId) => {
    setErrLanzar(t("explorar.recuperando"));
    let noEsta = 0;
    for (let i = 0; i < 60; i += 1) {
      await new Promise((ok) => setTimeout(ok, 5000));
      try {
        const d = await api(`/api/corridas/${corridaId}`);
        if (d && (d.estado === "listo" || d.estado === "error")) {
          setCorridaLocal(d);
          setCorridaId(d.id);
          setId(d.id);
          return d;
        }
        noEsta = 0;
      } catch (e3) {
        // Dos 404 seguidos después de dar tiempo: el servidor no guarda
        // corridas (sin almacén) y no tiene sentido seguir esperando.
        if (e3.status === 404 && (noEsta += 1) >= 2 && i >= 5) return null;
      }
    }
    return null;
  };

  const nuevo = () => {
    setCorridaId("");
    setId("");
    setTocada(false);
  };

  const alternar = (clave) => {
    setTocada(true);
    setAbierta((a) => (a === clave ? "" : clave));
  };

  const r = corrida?.resumen || {};
  const porNivel = r.prospectos_por_nivel || {};

  return (
    <>
      <h1 className="page-title">{t("explorar.titulo")}</h1>
      <p className="page-sub">{t("explorar.subtitulo")}</p>

      <form className="card arranque" onSubmit={lanzar}>
        <div className="campo crece">
          <label htmlFor="dominio">{t("explorar.dominio")}</label>
          <input id="dominio" type="text" value={form.dominio} required
                 placeholder={t("explorar.dominio_ph")} autoCapitalize="none" autoCorrect="off"
                 onChange={(e) => setForm({ ...form, dominio: e.target.value })} />
        </div>
        <div className="campo">
          <label htmlFor="nombre">{t("explorar.nombre")}</label>
          <input id="nombre" type="text" value={form.nombre}
                 placeholder={t("explorar.nombre_ph")}
                 onChange={(e) => setForm({ ...form, nombre: e.target.value })} />
        </div>
        <div className="campo">
          <label htmlFor="modo">{t("explorar.modo")}</label>
          <select id="modo" value={form.modo}
                  onChange={(e) => setForm({ ...form, modo: e.target.value })}>
            <option value="demo">{t("explorar.modo_demo")}</option>
            <option value="web">{t("explorar.modo_web")}</option>
            {hayLLM ? <option value="llm">{t("explorar.modo_llm")}</option> : null}
          </select>
        </div>
        {/* El modelo, a mano donde se busca: antes había que ir a
            Configuración para cambiarlo. Es el mismo valor guardado (lo
            usa la corrida vía getModeloIA). Copilot no: su modelo lo fija
            el deployment de Azure. */}
        {form.modo === "llm" && getClaveIA() && getProveedorIA() !== "copilot" ? (
          <div className="campo">
            <label htmlFor="modelo-explorar">{t("config.modelo_explorar")}</label>
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
              <SelectorModelo id="modelo-explorar" proveedor={getProveedorIA()}
                              valor={modeloIA}
                              onChange={(m) => { setModeloIA(getProveedorIA(), m); setModeloIALocal(m); }} />
            </div>
          </div>
        ) : null}
        <div className="campo">
          <label htmlFor="pais">{t("explorar.pais")}</label>
          <select id="pais" value={form.pais}
                  onChange={(e) => setForm({ ...form, pais: e.target.value })}>
            <option value="">{t("explorar.pais_auto")}</option>
            {Object.entries(porRegion).map(([region, paises]) => (
              <optgroup key={region} label={region}>
                {paises.map((p) => (
                  <option key={p.codigo} value={p.codigo}>{p.nombre}</option>
                ))}
              </optgroup>
            ))}
          </select>
        </div>
        <div className="campo">
          <label htmlFor="mercado">{t("explorar.mercado")}</label>
          {/* Las etiquetas nombran el país y la región del cliente: decir
              "sólo LATAM" a alguien que vende en Alemania no significaba nada. */}
          <select id="mercado" value={form.mercado}
                  onChange={(e) => setForm({ ...form, mercado: e.target.value })}>
            <option value="todos">{t("explorar.mercado_todos", { pais: nombrePais })}</option>
            <option value="local">{t("explorar.mercado_local", { pais: nombrePais })}</option>
            <option value="regional">{t("explorar.mercado_regional", { region: nombreRegion })}</option>
            <option value="mundo">{t("explorar.mercado_mundo")}</option>
          </select>
        </div>
        <div className="campo">
          <label htmlFor="cuantos">{t("explorar.prospectos")}</label>
          <select id="cuantos" value={form.prospectos}
                  onChange={(e) => setForm({ ...form, prospectos: e.target.value })}>
            {[50, 100, 200, 500, 1000].map((n) => <option key={n} value={n}>{n}</option>)}
          </select>
        </div>
        {/* Las búsquedas reales gratis de la web piden un correo válido:
            cuenta el cupo por correo además de por navegador/IP. Con clave
            propia no hay cupo que cuidar, así que tampoco hace falta. */}
        {cupo?.pide_email && form.modo !== "demo" && !propiaClave ? (
          <div className="campo crece">
            <label htmlFor="email-cupo">{t("explorar.email")}</label>
            <input id="email-cupo" type="email" value={email} required
                   placeholder="vos@tuempresa.com" autoCapitalize="none"
                   autoCorrect="off" spellCheck="false"
                   onChange={(e) => setEmailLocal(e.target.value)} />
          </div>
        ) : null}
        <button className="btn cta" type="submit" disabled={lanzando || corriendo}>
          {lanzando || corriendo ? t("explorar.lanzando") : t("explorar.lanzar")} →
        </button>
        {corrida ? (
          <button className="btn ghost" type="button" onClick={nuevo}>{t("explorar.otra")}</button>
        ) : null}

        <div className="enlaces-cfg">
          <button type="button" className="desplegar con-ico"
                  onClick={() => setVerEnlaces(!verEnlaces)} aria-expanded={verEnlaces}>
            <Icono nombre="chevron" tam={15} className={verEnlaces ? "" : "cuarto"} />
            {t("explorar.enlaces")}
          </button>
          {verEnlaces ? (
            <div className="enlaces-cuerpo">
              <div className="campo crece">
                <label htmlFor="competidores">
                  {t("explorar.competidores")} <i>({t("explorar.opcional")})</i>
                </label>
                <input id="competidores" type="text" value={form.competidores}
                       autoCapitalize="none" autoCorrect="off"
                       placeholder="mozart.com.uy, otra.com"
                       onChange={(e) => setForm({ ...form, competidores: e.target.value })} />
                <p className="nota" style={{ marginTop: 6, marginBottom: 0 }}>
                  {t("explorar.competidores_ayuda")}
                </p>
              </div>
              <div className="campo crece">
                <label htmlFor="sitio">{t("explorar.sitio")} <i>({t("explorar.opcional")})</i></label>
                <input id="sitio" type="text" value={form.sitio} inputMode="url"
                       autoCapitalize="none" autoCorrect="off"
                       placeholder={form.dominio || "mvkobranzaia.com"}
                       onChange={(e) => setForm({ ...form, sitio: e.target.value })} />
              </div>
              <label className="checkbox">
                <input type="checkbox" checked={form.video_en_landing}
                       onChange={(e) => setForm({ ...form, video_en_landing: e.target.checked })} />
                <span>{t("explorar.usar_video")}</span>
              </label>
              {["es", "pt", "en"].map((i) => (
                <div className="campo crece" key={i}>
                  <label htmlFor={`video-${i}`}>
                    {t("explorar.video_url", { idioma: i.toUpperCase() })}{" "}
                    <i>({t("explorar.opcional")})</i>
                  </label>
                  <input id={`video-${i}`} type="text" inputMode="url"
                         autoCapitalize="none" autoCorrect="off"
                         value={form.videos[i]} placeholder="https://…"
                         onChange={(e) => setForm({
                           ...form, videos: { ...form.videos, [i]: e.target.value } })} />
                </div>
              ))}
              <p className="nota" style={{ marginTop: 0 }}>{t("explorar.ayuda_video")}</p>
            </div>
          ) : null}
        </div>
      </form>

      {salud && !hayLLM ? <p className="nota">{t("explorar.modo_llm_falta")}</p> : null}

      {/* Aviso del cupo gratis de la web: cuántas búsquedas reales quedan y
          qué pasa cuando se terminan. El dueño no lo ve, y con clave propia
          tampoco aplica — la corrida no gasta cupo del servidor. */}
      {propiaClave ? (
        <p className="nota">{t("explorar.cupo_clave_propia")}</p>
      ) : cupo?.aplica && !cupo.owner ? (
        cupo.usadas >= cupo.gratis ? (
          <p className="nota">
            {t("explorar.cupo_agotado", { total: cupo.gratis })}{" "}
            <a href="/#precios">{t("explorar.cupo_comprar")}</a>
          </p>
        ) : (
          <p className="nota">
            {t("explorar.cupo_restante", { quedan: cupo.gratis - cupo.usadas, total: cupo.gratis })}
          </p>
        )
      ) : null}

      {/* La corrida con IA es una sola petición larga: sin este cartel el
          usuario ve "Buscando…" un par de minutos y asume que se colgó. */}
      {lanzando && form.modo === "llm" ? (
        <p className="nota">{t("explorar.llm_esperando")}</p>
      ) : null}

      {errLanzar ? <p className="error-note">{errLanzar}</p> : null}
      {error ? <p className="error-note">{mensajeDeError(error)}</p> : null}
      {/* El error de la corrida ya viene adentro de `errLanzar` cuando la
          búsqueda se cortó al lanzarla: mostrarlo de nuevo debajo era el
          mismo párrafo dos veces seguidas (captura del dueño). */}
      {corrida?.error && !errLanzar.includes(mensajeDeError(corrida.error))
        ? <p className="error-note">{mensajeDeError(corrida.error)}</p> : null}

      {corrida ? (
        <>
          <div className="progreso" aria-label={t("explorar.progreso", { hechas, total: 6 })}>
            <i style={{ width: `${(hechas / FASES.length) * 100}%` }} />
          </div>

          {corrida.estado === "listo" ? (
            <div style={{ marginTop: 18 }}>
              <Kpis items={[
                { label: t("kpi.prospectos"), valor: r.prospectos || 0,
                  delta: `${t("kpi.uruguay")}: ${porNivel.local || 0}` },
                { label: t("kpi.decisores"), valor: r.decisores || 0 },
                { label: t("kpi.correos"), valor: r.correos ?? r.emails ?? 0,
                  delta: Object.entries(r.emails_por_idioma || {})
                    .map(([k, v]) => `${k.toUpperCase()} ${v}`).join(" · ") },
                { label: t("kpi.competidores"), valor: r.competidores || 0 },
                { label: t("kpi.campanas"), valor: r.campanas || 0 },
              ]} />
            </div>
          ) : null}

          {corrida.estado === "listo" && (corrida.prospectos || []).some((p) => p.sintetico) ? (
            <div style={{ marginTop: 16 }}><Aviso>{t("aviso.sintetico")}</Aviso></div>
          ) : null}

          {/* Los avisos van SEPARADOS POR CLASE, cada uno bajo su propio
              cartel. Antes era una sola lista abajo de «algunas fases con IA
              fallaron y se cubrieron con datos sintéticos», y ahí adentro
              caían cosas que no eran ni un fallo ni datos sintéticos: que
              ningún competidor tuviera base en el mercado elegido, y hasta
              resultados buenos como «Contactos públicos: 23 de 50 empresas
              REALES publican correo». El programa se acusaba de haber fallado
              y declaraba sintéticos datos reales que él mismo había
              verificado. `a.t` viene del backend (modelos.Aviso). */}
          {["fallo", "ajuste", "dato"].map((tipo) => {
            const grupo = (corrida.avisos || []).filter(
              // Corridas viejas: strings pelados sin clase → al grupo neutro.
              (a) => (typeof a === "string" ? "ajuste" : a.t) === tipo);
            if (!grupo.length) return null;
            return (
              <div key={tipo} style={{ marginTop: 16 }}>
                <Aviso>
                  {t(`aviso.avisos_${tipo}`)}
                  <ul style={{ margin: "8px 0 0", paddingLeft: 18 }}>
                    {grupo.map((a, i) => (
                      <li key={i} style={{ marginBottom: 4 }}>
                        {typeof a === "string" ? a : a.m}
                      </li>
                    ))}
                  </ul>
                </Aviso>
              </div>
            );
          })}

          <div className="fases">
            {/* 1 · investigar */}
            <Fase n={1} clave="investigar" paso={pasos.investigar}
                  abierta={abierta === "investigar"} alternar={() => alternar("investigar")}>
              {corrida.empresa ? (
                <>
                  <DatoEmpresa etiqueta={t("empresa.categoria")} valor={corrida.empresa.categoria} />
                  <DatoEmpresa etiqueta={t("empresa.propuesta")} valor={corrida.empresa.propuesta} />
                  <DatoEmpresa etiqueta={t("empresa.mercado")}
                               valor={corrida.pais_base_nombre || corrida.empresa.pais} />
                  <DatoEmpresa etiqueta={t("empresa.tamano")} valor={corrida.empresa.tamano_objetivo} />
                  <DatoEmpresa etiqueta={t("empresa.sectores")} valor={corrida.empresa.sectores_objetivo} />
                  <DatoEmpresa etiqueta={t("empresa.diferenciales")} valor={corrida.empresa.diferenciales} />
                </>
              ) : <Vacio texto={t("common.cargando")} />}
            </Fase>

            {/* 2 · competencia */}
            <Fase n={2} clave="competencia" paso={pasos.competencia}
                  abierta={abierta === "competencia"} alternar={() => alternar("competencia")}>
              {(corrida.competidores || []).length ? (
                <CompetenciaPorZona corrida={corrida} />
              ) : <Vacio texto={t("common.cargando")} />}
            </Fase>

            {/* 3 · campañas */}
            <Fase n={3} clave="campanas" paso={pasos.campanas}
                  abierta={abierta === "campanas"} alternar={() => alternar("campanas")}>
              <p className="nota" style={{ marginTop: 0, marginBottom: 12 }}>
                {t("ola.explicacion")}
              </p>
              {(corrida.campanas || []).length ? (
                <div className="camp-grid">
                  {corrida.campanas.map((c) => (
                    <div className="camp" key={c.id}>
                      <b>{c.sector} <Ola nivel={c.nivel} etiquetas={etiquetasOla(corrida)} /></b>
                      <p>{c.angulo}</p>
                    </div>
                  ))}
                </div>
              ) : <Vacio texto={t("common.cargando")} />}
              <BusquedasRedes corrida={corrida} />
            </Fase>

            {/* 4 · clientes potenciales */}
            <Fase n={4} clave="prospectos" paso={pasos.prospectos}
                  abierta={abierta === "prospectos"} alternar={() => alternar("prospectos")}>
              {(corrida.prospectos || []).length ? (
                <>
                  <div className="pers-lista">
                    {corrida.prospectos.slice(0, CUANTOS_EN_RESUMEN).map((p) => (
                      <div className="pers" key={p.id}>
                        <span className="ini">{p.pais}</span>
                        <span className="info">
                          <b>{p.nombre}</b>
                          <small>{p.sector} · {[p.barrio, p.ciudad].filter(Boolean).join(", ")} · {p.empleados} emp.</small>
                        </span>
                        <Ola nivel={p.nivel} etiquetas={etiquetasOla(corrida)} />
                        <span className="sc tnum">{fmtScore(p.score)}</span>
                      </div>
                    ))}
                  </div>
                  <button className="btn ghost" style={{ marginTop: 12 }}
                          onClick={() => nav("/prospectos")}>
                    {t("common.ver_todos")} ({corrida.prospectos.length}) →
                  </button>
                </>
              ) : <Vacio texto={t("common.cargando")} />}
            </Fase>

            {/* 5 · decisores */}
            <Fase n={5} clave="decisores" paso={pasos.decisores}
                  abierta={abierta === "decisores"} alternar={() => alternar("decisores")}>
              {(corrida.decisores || []).length ? (
                <>
                  <div className="pers-lista">
                    {corrida.decisores.slice(0, CUANTOS_EN_RESUMEN).map((d) => (
                      <div className="pers" key={d.id}>
                        <span className="ini">
                          {d.nombre.split(" ").map((x) => x[0]).slice(0, 2).join("")}
                        </span>
                        <span className="info">
                          <b>{d.nombre}</b>
                          <small>{d.cargo} · {d.empresa}</small>
                        </span>
                        <Idioma codigo={d.idioma} />
                        <span className="sc tnum">{fmtScore(d.score)}</span>
                      </div>
                    ))}
                  </div>
                  <button className="btn ghost" style={{ marginTop: 12 }}
                          onClick={() => nav("/decisores")}>
                    {t("common.ver_todos")} ({corrida.decisores.length}) →
                  </button>
                </>
              ) : <Vacio texto={t("common.cargando")} />}
            </Fase>

            {/* 6 · correos */}
            <Fase n={6} clave="emails" paso={pasos.emails}
                  abierta={abierta === "emails"} alternar={() => alternar("emails")}>
              {(corrida.emails || []).length ? (
                <>
                  {corrida.emails.slice(0, 2).map((e) => (
                    <div className="mail" key={e.id}>
                      <div className="cab">
                        <span className="asunto">{e.asunto}</span>
                        <Idioma codigo={e.idioma} />
                      </div>
                      <pre>{e.cuerpo}</pre>
                    </div>
                  ))}
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginTop: 4 }}>
                    <button className="btn ghost" onClick={() => nav("/correos")}>
                      {t("common.ver_todos")} ({corrida.emails.length}) →
                    </button>
                    <button className="btn ghost con-ico"
                            onClick={() => descargar("/api/exportar/csv", `${corrida.dominio}.csv`, corrida)}>
                      <Icono nombre="descargar" tam={15} /> {t("common.exportar_csv")}
                    </button>
                    <button className="btn ghost con-ico"
                            onClick={() => descargar("/api/exportar/xlsx", `${corrida.dominio}.xlsx`, corrida)}>
                      <Icono nombre="descargar" tam={15} /> {t("common.exportar_xlsx")}
                    </button>
                  </div>
                </>
              ) : <Vacio texto={t("common.cargando")} />}
            </Fase>
          </div>
        </>
      ) : null}
    </>
  );
}
