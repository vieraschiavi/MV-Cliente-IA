# CLAUDE.md — MV Cliente IA

> Contexto persistente para Claude Code. Leelo al iniciar cada sesión.

## Qué es
**MV Cliente IA** replica el flujo *auto-GTM* de explee.com sobre el stack y el
diseño de **MV Kobra AI**: se le pasa la URL de un producto y recorre seis fases
—investigar, competencia, campañas, prospectos, decisores, correos— priorizando
**el país del cliente → su región → resto del mundo** y escribiendo en **es/pt/en**.

## Stack
- **Motor:** Python 3.11, sólo biblioteca estándar (`cliente_ia/`)
- **Backend:** FastAPI + uvicorn (`webapp/backend/api.py`)
- **Frontend:** React 18 + Vite + react-router (HashRouter) (`webapp/frontend/`)
- **PC:** Electron (`electron/`) · **Android:** Capacitor (`android/`)
- **Export:** openpyxl · **Tests:** pytest · **Lint:** ruff

## Comandos
| Acción | Comando |
|--------|---------|
| Instalar | `pip install -r requirements-dev.txt` |
| Pipeline | `python3 -m cliente_ia.pipeline mvkobranzaia.com --modo demo` |
| **Tests** | `python3 -m pytest -q tests/` |
| **Linter** | `ruff check .` |
| Backend | `python3 -m uvicorn webapp.backend.api:app --port 8810` |
| Build web | `npm run build:web` |
| APK | `npm run apk:debug` (necesita `ANDROID_HOME`) |
| Edición BAT | `python3 packaging/armar_bat.py --edicion demo --vendor 3.11,3.12,3.13` |
| **Humo (motor vivo)** | `python3 packaging/humo.py --url http://127.0.0.1:8810 --edicion demo` |
| Landing | `python3 -m marketing.generar_landing` |
| Banners | `python3 -m marketing.generar_banners` |
| Video demo (16:9) | `python3 -m marketing.generar_video` |
| Reels redes (9:16) | `python3 -m marketing.generar_reel` |

## Reglas que no se rompen
1. **El país del cliente primero, y es RELATIVO.** El cliente elige su país
   (cualquiera del mundo: `geo.CATALOGO` tiene ~100) y de ahí salen las tres
   olas: su país, el resto de su región, el resto del mundo. Los pesos
   (1.00 / 0.72 / 0.45) viven en `geo.py` y el orden lo impone
   `scoring.ordenar_prospectos`, que ordena **por ola antes que por puntaje**.
   **Nunca vuelvas a cablear un país** — Uruguay lo estuvo y el producto no
   servía para nadie más. Si tocás pesos u olas, corré `tests/test_geo.py` y
   `tests/test_scoring.py`: hay tests que existen sólo para impedir que un
   prospecto de afuera se cuele delante de uno del mercado propio, y otros que
   verifican que la regla se dé vuelta al cambiar el país base.
   El nombre viejo de la ola regional era `latam`; `geo.normalizar_nivel` lo
   sigue aceptando para las corridas guardadas.
2. **El nombre del producto cambia con el idioma**: MV Cliente IA en es/pt,
   **MV SearchCostumer AI** en inglés. Vive en `common.marca` / `marca_texto` /
   `titulo_pagina` de cada JSON de i18n, en `TEXTOS` del generador de landing y
   en `android/app/src/main/res/values-en/strings.xml`. No lo cablees.
3. **El idioma del receptor manda en todo el mensaje**: texto, banner, video y
   enlace a la web (`cliente_ia/enlaces.py`). Si no hay video configurado, el
   mensaje no lo menciona — nunca prometas un recurso que no existe.
4. **El idioma del correo lo decide el país del decisor**, no la interfaz. Todo
   texto que entre a un correo tiene que existir en los tres idiomas
   (`Empresa.textos`, `Prospecto.dolor`). Regresión ya arreglada una vez: los
   correos en PT/EN llevaban un párrafo en español.
5. **Los datos sintéticos se dicen sintéticos.** `sintetico=True` viaja en cada
   registro del proveedor demo, la interfaz muestra el cartel y el CSV lleva la
   columna. Nunca generar personas reales con datos de contacto.
6. **El proveedor LLM no hace la fase 5.** Propone organizaciones, nunca
   personas. Está documentado en `proveedores/llm.py` y es a propósito.
7. **Determinismo del modo demo.** La semilla sale del dominio. Si dejás de ser
   determinista, se cae medio `tests/test_pipeline.py`.
8. **Dos formas de correr, UNA sola interfaz.** El programa se entrega con
   instalador `.exe` (Electron) y como edición BAT (`.bat` + el navegador,
   para las empresas que bloquean ejecutables). Las dos sirven la **misma**
   app React desde el mismo `webapp/frontend/dist`. Nunca escribas una segunda
   interfaz —Streamlit ni ninguna— para la edición BAT: se desincroniza a la
   semana y hay que mantener dos productos. Y no le pongas un `venv`: copia
   `python.exe` a una carpeta del usuario, que es justo lo que AppLocker
   prohíbe ejecutar en las máquinas donde esta edición existe para funcionar
   (por eso `pip --target`). Está explicado en `packaging/bat/MVClienteIA.bat`.
9. **Un `.bat` no se prueba leyéndolo.** `tests/test_edicion_bat.py` atrapa lo
   que se puede desde Linux (etiquetas inexistentes, acentos, CRLF, `pause`
   sin escape), pero que el programa ARRANQUE lo verifica el CI en una Windows
   de verdad: corre el `.bat`, instala sin internet desde `vendor/`, hace las
   seis fases por HTTP (`packaging/humo.py`), instala y desinstala. Si tocás
   empaquetado, mirá que esos pasos sigan en verde antes de publicar.

10. **La huella dice QUÉ ES el producto; el sector dice QUIÉN lo compra.**
    `segmento.huella_de` se arma con el texto real del sitio + la categoría, y
    **nunca** con `sectores_objetivo`: esos describen al comprador. Mezclarlos
    rompía dos cosas a la vez — las «palabras que definen tu segmento» pasaban
    a listar rubros de clientes, y verificar a un competidor le exigía nombrar
    nuestros sectores objetivo, que su web no tiene por qué mencionar. Por la
    misma razón, en `busqueda_social` la consulta de **empresas** usa el
    SECTOR (una empresa que habla como nuestra web es un competidor, no un
    cliente) y sólo la de **intención** usa el dolor y las palabras del
    producto. Está cubierto por `tests/test_segmento.py`.
    **A la competencia se la mide con el vocabulario del RUBRO, por idioma**
    (`Empresa.terminos_rubro`, del perfil de la IA o del catálogo): la huella
    sacada sólo de la portada en español descartaba como «otro segmento» a
    competidores reales que escriben en portugués o inglés. Una web que no se
    puede leer (poca letra, otro idioma) da -1 «no medido», nunca cero. Y a
    los **prospectos no se los descarta** por no hablar del producto: son
    compradores; la mención del rubro sólo los sube en la lista.
11. **Medir sólo cuando hay con qué.** `segmento.huella_verificable` devuelve
    `None` sin `resumen_sitio`: con una huella hecha de dos etiquetas, todo
    sitio da afinidad casi cero y el filtro descarta a todos por igual. Eso
    también mantiene el modo demo determinista (regla 7) porque no sale a la
    red. Se apaga entero con `MVCLIENTE_VERIFICAR_SEGMENTO=0`.
12. **Las búsquedas por redes son consultas, no listas.** LinkedIn e Instagram
    prohíben y bloquean el scraping: devolver perfiles "automáticos" sería
    inventarlos o romperse. Se automatiza escribir la consulta correcta, que
    es donde estaba el trabajo. No convertir esto en un scraper de personas.
    **Excepción decidida por el dueño (nov. 2026):** las cifras PÚBLICAS
    (seguidores, publicaciones, me gusta) de los perfiles de EMPRESA que cada
    competidor enlaza en su propia web se miden en `redes_publicas.py`, con
    estos límites que no se tocan: una visita anónima por perfil con el
    User-Agent de la app, sin sesión, sin proxies, sin rotar identidades y
    sin esquivar bloqueos — si la red pide login o limita, queda
    «no disponible» y esa red no se vuelve a tocar en la corrida. Cada cifra
    lleva `fuente` y `fecha`. Nunca personas. Se apaga con
    `MVCLIENTE_METRICAS_REDES=0`. Cubierto por `tests/test_redes_publicas.py`.

13. **Marketing digital mide, no estima.** `cliente_ia/marketing.py` audita el
    sitio y las redes del cliente (y de su competencia) con reglas visibles:
    el puntaje es un promedio con `PESOS` declarados que viajan a la interfaz,
    cada recomendación es una regla con código traducido en es/pt/en, y lo
    que no se pudo leer vuelve `None` («no se pudo medir»), nunca cero. No usa
    IA y corre sólo cuando el usuario aprieta «Auditar»: el modo demo sigue
    sin salir a la red (regla 7). Cubierto por `tests/test_marketing.py`.

## Convenciones
- Español en el dominio y en los nombres de módulo, igual que MV Kobra AI.
- Comentarios que expliquen **por qué**, no qué. Los que están dicen qué falló
  antes — no los borres al refactorizar.
- El tema visual sale de `webapp/frontend/src/theme.css`, que son los tokens de
  Kobra. No inventar colores nuevos.
- Un solo CSS para web, PC y APK: el modo móvil es un `@media (max-width: 860px)`
  del mismo archivo, no una hoja aparte.

## Flujo de trabajo
1. Cambio acotado.
2. `ruff check .` y `python3 -m pytest -q tests/`. Nunca declarar algo listo sin
   tests verdes.
3. Si tocaste el frontend: `npm run build:web` y probalo de verdad en el
   navegador (Playwright sirve).
4. Si tocaste la landing: regenerarla, no editar los tres HTML a mano.

## Do / Don't
- ✅ Tests antes de commitear · ✅ Datos sintéticos marcados · ✅ Semilla fija.
- ❌ `rm -rf` ni `git push --force` · ❌ Leer o loguear secretos · ❌ Listas de
  personas reales · ❌ Editar `landing/*/index.html` a mano · ❌ HTML de correo
  con flexbox o `<style>` (Outlook no los soporta: tablas y estilos en línea).
