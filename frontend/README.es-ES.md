# Servicio Frontend

[中文](README.md) | [English](README.en.md) | Español

Frontend web personalizado para la base de conocimiento de BedtimeNews: una
aplicación de página única estática (HTML/CSS/JS) que aloja tanto el agente de
chat como el archivo de transcripciones dentro del sitio. Una pequeña
aplicación FastAPI la sirve y hace proxy del flujo de chat y de las APIs de
transcripciones al backend agente interno; la lista y el lector de
transcripciones viven en el mismo origen bajo `/transcripts`.

Consulta el [README principal](../README.es-ES.md) para la configuración
completa de la pila.

## Diseño

- **Tema:** paleta plana tipo chatbot (aspecto por defecto similar a
  ChatGPT/Claude) — oscuro `#212121` / claro `#ffffff`, un único acento verde
  `--accent`, sin degradados de fondo ni acentos decorativos dobles.
  Claro/oscuro siguen `prefers-color-scheme` por defecto; el interruptor SVG
  sol/luna del encabezado escribe una anulación en `localStorage`
  (sobrevive al recargar y en una pestaña nueva; `sessionStorage` es solo el respaldo).
- **Tokens de color** semánticos y adaptables al tema (`--bg`, `--surface`, `--line`, `--text`,
  `--text-dim`, `--muted`, `--accent`, `--user-bubble`, …), definidos para
  oscuro en `:root` y sobrescritos bajo `[data-theme="light"]`.
- **Tipografía:** pila sans CJK del sistema; monoespaciada solo para pocas
  etiquetas legibles por máquina. Sin CDN de webfonts.
- **Diseño (automático según el viewport; sin cambio manual
  escritorio/móvil):**
  - **Escritorio (>900px):** división fija en dos mitades. La izquierda tiene
    las pestañas「AI对话 | 搜索」; la derecha es el panel de lectura, que por
    defecto muestra「最新文稿」(las 50 más recientes, renderizadas en el
    servidor), o bien la lista de un programa o una transcripción. El
    encabezado muestra los enlaces de programa (睡前消息 / 参考信息 / …), un
    enlace「最新文稿」(icono de reloj) y otro「下架合集」(icono de círculo
    tachado) tras un separador vertical, y controles
    de GitHub y tema enmarcados (esquinas redondeadas). Inicios: una pregunta
    de cada una de las 8 categorías, en dos columnas y cuatro filas, más los enlaces「浏览全部文稿」.
  - **Móvil (≤900px):** 检索 (chat con IA o búsqueda) **o** archivo/lector a
    pantalla completa, de forma mutuamente excluyente; las pestañas inferiores
    「检索 | 文稿」dividen la barra por la mitad, y「检索」vuelve al chat o a la
    búsqueda que se usaba. Una transcripción abierta desde una respuesta de la
    IA o desde los resultados de búsqueda flota sobre ellos: al cerrarla se
    vuelve a la misma conversación o resultados, con el mismo desplazamiento.
    Los inicios son 8
    preguntas en dos columnas y cuatro filas (sin etiquetas de categoría ni
    enlaces「浏览全部文稿」: se usa la pestaña「文稿」). Los iconos del encabezado no tienen borde; el control de
    edición de GitHub es solo de escritorio.
- **Cromado de lectura:** ranuras de altura fija (atrás / editar / cerrar)
  para que las líneas divisorias de lista↔artículo no salten al cambiar de
  vista; las líneas divisorias de título/`h2`/notas al pie dentro del
  artículo no se renderizan.
- **Registro de adquisición de señales:** las etapas RAG (condense → … →
  generate) se muestran en vivo y se bloquean y colapsan cuando comienza la
  respuesta.

## Características

- Fuentes del apéndice: texto web archivado, vista previa de PDF e imágenes originales y descarga de otros archivos originales
- Chat anónimo (sin autenticación)
- Tema claro/oscuro consciente del sistema con interruptor SVG
- Preguntas de muestra (por categoría en escritorio, planas en móvil) y
  「浏览全部文稿」 en escritorio
- El panel「搜索」: búsqueda por palabras clave en todas las transcripciones,
  coincidencias resaltadas y fragmentos que enlazan a la sección. En reposo
  muestra el logo y 10 inicios de búsqueda al azar; el texto de ejemplo del
  campo rota entre inicios cada 5 s
- La búsqueda tiene dirección propia: `/search` abre la página「搜索」vacía
  (igual que pulsar la pestaña「搜索」), cada búsqueda actualiza la dirección a
  `/search?q=<palabra>` y abrir esa dirección ejecuta la búsqueda al instante.
  En escritorio, con una transcripción abierta en el panel derecho, la
  dirección sigue siendo la de esa transcripción. Los navegadores pueden
  añadir el sitio como buscador mediante `/opensearch.xml`
- 「最新文稿」tiene dirección propia, `/latest` (igual que el inicio en
  escritorio; lista a pantalla completa en móvil)
- Las transcripciones cuyo vídeo original de Bilibili fue retirado llevan la
  insignia「下架」tras el título en las listas de programa y en「最新文稿」. La
  marca es el campo `| 下架` de la línea de fecha en el repositorio de
  transcripciones (`发布日期 YYYY-MM-DD | 下架 | …`)
- 「下架合集」(`/taken-down`) reúne las transcripciones retiradas de todos los
  programas, de más nueva a más vieja. El
  enlace del encabezado es solo de escritorio; la dirección también funciona
  en móvil
- Chips de canal, listas de archivo ordenadas de más nueva a más vieja (sin
  fecha al final), lector de artículos
- Enlace de edición de GitHub en las páginas de transcripción (escritorio), hacia
  el repositorio Transcripts (`edit/main/contents/…`)
- Streaming SSE en tiempo real con pasos del pipeline visibles
- Respuestas en Markdown vía markdown-it incluido localmente (`html:false`)
  y navegación de citas dentro de la aplicación
- Abrir `/transcripts/<URI>#<anchor>` directamente, o seguir un enlace interno
  que solo cambia el hash de la transcripción abierta, desplaza el panel de
  lectura hasta ese título. Si el id no existe, el panel se queda arriba. El
  desplazamiento es del panel de lectura, no el scroll nativo del navegador
- Conversación efímera, dentro de la página (se borra al refrescar)
- Accesible por teclado; respeta `prefers-reduced-motion`

## Arquitectura

![Arquitectura de peticiones del frontend](../docs/diagrams/frontend-architecture.svg)

El frontend:

- Se ejecuta en un contenedor Docker que sirve HTTP puro en el puerto 8080
  (sin TLS — la exposición pública y la terminación TLS se gestionan fuera de
  este repositorio)
- En el despliegue normal es el único servicio publicado al host (`FRONTEND_PORT`, por defecto 8080)
- Hace proxy de `/chat` y de las APIs de transcripciones al agente a través
  de la red interna de Docker; el overlay de muestras vincula el agente a loopback para desarrollar la API

## Componentes

- **server.py** — aplicación FastAPI: sirve `static/`, renderiza en el
  servidor la página de inicio, las de programa y las de transcripción, expone
  `/api/starters`, proxy de las APIs de transcripciones y búsqueda por palabras,
  proxy del SSE de
  `/chat`, las páginas `/search`, `/latest` y `/taken-down`, instantáneas de fuentes del
  apéndice, robots/sitemap/OpenSearch/enlaces cortos y endpoints de salud
- **starters.py** — datos de preguntas de muestra (categorías + preguntas) e
  inicios de búsqueda
- **static/index.html** — marcado de la página, script de arranque de tema,
  barra de pestañas móvil, plantillas de turnos
- **static/styles.css** — tokens de color planos y diseño escritorio/móvil
- **static/app.js** — enrutado, archivo/lector, inicios, compositor, tema,
  SSE, Markdown
- **static/markdown-it.min.js** — renderizador Markdown incluido localmente
  (MIT), cargado bajo demanda
- **static/bedtimenews.webp** — favicon / logo de marca
- **static/BingSiteAuth.xml** — verificación del sitio para Bing Webmaster Tools
- **pyproject.toml** — dependencias (`fastapi`, `uvicorn`, `httpx`)

## Endpoints

| Método | Ruta                             | Propósito                                                                                                 |
| ------ | -------------------------------- | --------------------------------------------------------------------------------------------------------- |
| GET    | `/`                              | Inicio: el armazón de la SPA (`static/index.html`) con metadatos canónicos/SEO                            |
| GET    | `/latest`                        | Últimas transcripciones (el panel de lectura del inicio, con datos estructurados `ItemList`)              |
| GET    | `/taken-down`                    | Transcripciones de todos los programas cuyo vídeo original de Bilibili fue retirado                                |
| GET    | `/search?q={keyword}`            | Abre la pestaña「搜索」; con `q`, la rellena y busca al instante (resultados `noindex`, sin canónica)      |
| GET    | `/transcripts?channel={channel}` | Lista de un programa renderizada en el servidor (`/transcripts` sin programa: `308` a `/`)                |
| GET    | `/transcripts/{doc_id}`          | Página de transcripción renderizada en el servidor                                                        |
| GET    | `/api/starters`                  | JSON de preguntas de muestra e inicios de búsqueda (`categories`, `search`)                               |
| GET    | `/api/search`                    | Búsqueda por palabras clave (proxy al agente con `sort`, `channel`, `year`; los códigos de estado se mantienen) |
| POST   | `/api/search/click`              | Registra de forma anónima un clic en un resultado (en el log; responde 204; cuerpo de más de 2048 bytes: `413`) |
| GET    | `/api/transcripts`               | Índice de transcripciones (proxy)                                                                         |
| GET    | `/api/transcripts/{doc_id}`      | Una transcripción (proxy; un `doc_id` mal formado da `404` sin llamar al agente)                          |
| POST   | `/chat`                          | Hace proxy del flujo SSE del agente al navegador (cuerpo de más de 128 KiB: `413`)                        |
| GET    | `/healthz`                       | Vitalidad de `web` por sí solo (nunca llama al agente): `status`, `version`, `instance`                   |
| GET    | `/readyz`                        | Disponibilidad de esta instancia: código de estado del `/health` del agente (200 / 503), cuerpo recortado |
| GET    | `/index.html`                    | Redirección `308` a `/`                                                                                   |
| GET    | `/robots.txt`                    | Permite el rastreo salvo `/snapshots/`; apunta al sitemap                                                 |
| GET    | `/snapshots/{shard}/{name}`      | Instantánea de una fuente del apéndice: texto renderizado, o un PDF/imagen/archivo original (`noindex`; `404` si `SNAPSHOTS_DIR` no está definido) |
| GET    | `/sitemap.xml`                   | Inicio, `/latest`, `/taken-down`, listas por programa y cada transcripción                                |
| GET    | `/opensearch.xml`                | Descripción OpenSearch; la búsqueda del navegador apunta a `/search?q=`                                   |
| GET    | `/s/{short_id}`                  | Enlace corto, `302` a la transcripción                                                                    |

Este servicio traslada `/api/search` al `GET /search` del agente; el panel
「搜索」se basa en él. Consulta la
[API de búsqueda](../agent/README.es-ES.md#get-search). El panel ofrece orden
(relevancia o fecha), filtros de canal y año (opciones de `facets`, guardadas en
la dirección `/search?q=…&sort=…&channel=…&year=…`), un enlace «quizá quisiste
decir» y, en cada resultado, «缺少：…» (palabras ausentes) o «语义相关» (hallado
por significado). Al abrir un resultado se envía una baliza anónima a
`/api/search/click` (consulta, transcripción, posición, tipo de coincidencia,
modo y snapshot; sin identidad ni dirección), que el servidor valida y registra
como `search_click {json}`; `scripts/search_clicks.py` la resume.
Todas las respuestas de `/api/` llevan `X-Robots-Tag: noindex` para que los
endpoints de datos no se indexen; no se bloquean en robots.txt, así los
rastreadores pueden seguir renderizando las páginas que los usan.
El acceso localhost en el puerto 18001 pertenece al overlay de muestras, no a
una ruta del frontend.

## Flujo de Desarrollo

El contenedor ejecuta `uvicorn server:app`. Tras cambiar archivos Python o
estáticos, reconstruye y reinicia:

```bash
# El frontend se publica en el host (FRONTEND_PORT, por defecto 8080)
docker compose build web
docker compose up -d web
open http://localhost:8080
```

> Usa `--no-cache` si una reconstrucción parece servir código obsoleto.

### Ejecutar sin Docker

```bash
cd frontend
pip install .
# Apunta a un backend agente alcanzable:
AGENT_BACKEND_HOST=localhost AGENT_BACKEND_PORT=8000 \
  uvicorn server:app --reload --port 8080
```

### Personalización

- **Preguntas de inicio / categorías:** edita `starters.py` (`CATEGORIES`).
- **Estilos:** edita `static/styles.css` (los tokens de diseño viven en
  `:root`).
- **Textos / disposición:** edita `static/index.html`.
- **Logo / favicon:** reemplaza `static/bedtimenews.webp`. Se renderiza a
  unos 1.85rem, así que mantenlo pequeño — 128px cuadrados bastan para
  hi-DPI, y el archivo queda cacheado una semana por `CachedStaticFiles`.

## Configuración

| Variable                     | Por defecto            | Propósito                                                                                                                                                      |
| ---------------------------- | ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `AGENT_BACKEND_HOST`         | `agent`                | Nombre del servicio agente en la red Docker                                                                                                                    |
| `AGENT_BACKEND_PORT`         | `8000`                 | Puerto del agente                                                                                                                                              |
| `APP_PORT` / `FRONTEND_PORT` | `8080`                 | Puerto del host donde se publica el frontend: `APP_PORT` por instancia (blue-green), o `FRONTEND_PORT` de `.env` si no se define                               |
| `APP_VERSION`                | (vacío)                | Versión en la cabecera y en `/healthz`; compose la toma de `APP_IMAGE_TAG`, o de `IMAGE_TAG` si no se define (`latest`/vacío recurre a la versión del paquete) |
| `APP_INSTANCE`               | `local`                | Etiqueta de instancia que informa `/healthz` (el nombre del proyecto compose en despliegues blue-green)                                                        |
| `PUBLIC_BASE_URL`            | `https://bedtime.blog` | Origen de las URL canónicas, del sitemap y de robots, y de los enlaces del sitio en una respuesta copiada (la página lo lee de una etiqueta meta `public-base-url`)                                                                                                          |
| `SNAPSHOTS_DIR`              | (sin definir)          | Directorio de instantáneas de fuentes del apéndice; `/snapshots/…` responde `404` si no está definido. Compose lo fija en `/snapshots`                                    |

### Endpoints de salud

Ambos son públicos a través del proxy de borde, como cualquier otra ruta:

- `GET /healthz` lo responde `web` por sí solo y nunca llama al agente:
  `{"status":"ok","version":"0.4.0","instance":"bedtimenews-app-green"}`. Que el
  agente o la base de datos fallen no debe hacer que un orquestador reinicie `web`.
- `GET /readyz` llama al `/health` del agente de esta instancia (3 s de
  timeout) y devuelve su código de estado: 200 si el agente alcanza la base de
  datos y sirve un snapshot, si no 503. El cuerpo se recorta a `ready`,
  `reason` (si no está listo) y el `id`, `format_version` y `embedding_space`
  del snapshot; el cuerpo completo del agente, que incluye el último error del
  indexador, nunca se reenvía. Las herramientas de despliegue deciden el
  cambio de tráfico con él.

El archivo compose comprueba la salud de `web` con `/healthz` (con `urllib` de
Python: la imagen no incluye `curl`).

### Endurecimiento

- Solo se sirven las rutas de la tabla y los archivos de `static/`: `/docs`, `/redoc` y `/openapi.json` de
  FastAPI están desactivados, y el proxy de transcripciones solo reenvía una
  URI de transcripción validada, de modo que ningún otro endpoint del agente es
  accesible desde fuera.
- `/chat` lee como máximo 128 KiB y `/api/search/click` como máximo 2048 bytes
  (`413` antes de conservar el resto del cuerpo); el agente valida los límites
  de la pregunta y del historial.
- Los fallos del upstream llegan al navegador como un mensaje genérico; los
  detalles solo se registran en el log.
- Cada respuesta lleva Content-Security-Policy (`frame-ancestors 'none'`,
  `object-src 'none'`, `base-uri 'none'`, ...), `X-Content-Type-Options`,
  `X-Frame-Options` y `Referrer-Policy`.

### Parada ordenada

Con SIGTERM, uvicorn deja de aceptar conexiones y permite que las peticiones en
curso, incluido un `/chat` en streaming (como mucho el límite de 240 s del
agente), terminen durante hasta 270 s; el `stop_grace_period` de compose es de
300 s. Por eso un `docker compose stop` o una recreación en el sitio espera
hasta 5 minutos mientras haya un stream abierto.

## Depuración

```bash
# Logs
docker compose logs -f web
# Los nombres de contenedor siguen al proyecto compose (p. ej. bedtimenews-app-green-web-1);
# usa el nombre del servicio:
docker compose ps web
curl -s localhost:8080/readyz

# Conectividad del backend desde dentro del contenedor (la imagen slim no
# tiene ping/curl; usa el Python + httpx incluidos en su lugar)
docker compose exec web python -c "import httpx; print(httpx.post(
    'http://agent:8000/chat', json={'question': '测试'}, timeout=120).text)"
```

## Contrato de API

El frontend hace proxy del endpoint `/chat` del agente.

### Solicitud

```json
{
  "question": "string (required)",
  "history": [{"question": "…", "answer": "…", "grounded": true}],
  "stream": true
}
```

`history` es opcional; el navegador envía como máximo sus tres turnos más
recientes.

### Respuesta en streaming (SSE)

```json
{"type": "step", "step": "condense|route|rewrite|retrieve|grade|generate", "content": "…"}
{"type": "citations", "urls": {"ShuiQianXiaoXi/0501-0600/0588.md#城投债": {"title": "睡前消息588", "url": "/transcripts/ShuiQianXiaoXi/0501-0600/0588.md#%E5%9F%8E%E6%8A%95%E5%80%BA"}, "ShuiQianXiaoXi/0501-0600/0588.md": {"title": "睡前消息588", "url": "/transcripts/ShuiQianXiaoXi/0501-0600/0588.md"}, "CanKaoXinXi/0401-0500/0490.md": {"title": "参考信息490", "url": "/transcripts/CanKaoXinXi/0401-0500/0490.md"}}}
{"type": "answer_chunk", "content": "…"}
{"type": "answer_final", "content": "…", "grounded": true}
{"type": "answer_meta", "grounded": true}
{"type": "followups", "items": ["…"]}
{"type": "error", "content": "…"}
```

El servidor puede emitir comentarios SSE `: ping` entre eventos y termina
cada flujo con `data: [DONE]`. Un turno exitoso envía exactamente uno de
`answer_final` o `answer_meta`. Las URLs de cita son rutas dentro de la
aplicación `/transcripts/…` (no GitHub Pages).

## Limitaciones (MVP)

- **Sin autenticación** — solo anónimo
- **Sin persistencia** — la conversación se borra al refrescar
- **Sesión por pestaña** — sin historial entre pestañas ni del lado del
  servidor

## Solución de Problemas

**Puerto 8080 en uso:** establece `FRONTEND_PORT` en `.env` a otro puerto del
host y recrea el servicio (`docker compose up -d web`).

**No se puede conectar al backend:**

- `docker compose ps agent` y `docker compose logs agent`
- Comprobación de conectividad desde dentro del contenedor (consulta
  [Depuración](#depuración))

**Los cambios no aparecen:** reconstruye (`--no-cache`) y recarga forzadamente
el navegador (Cmd/Ctrl+Shift+R).
