# Servicio Agente

[中文](README.md) | [English](README.en.md) | Español

Servicio RAG agente que implementa enrutamiento, optimización de consultas,
recuperación semántica, generación de respuestas condicionada por documentos
y citas de episodios.

Consulta el [README principal](../README.es-ES.md) para las instrucciones de
configuración.

## Arquitectura

### Flujo de Trabajo RAG Agente

![Flujo de trabajo RAG agente](../docs/diagrams/agent-workflow.svg)

**Componentes:**

- `agent.py`: API pública (`agent_query()`, `agent_stream_query()`)
- `graph.py`: Flujo de trabajo LangGraph con enrutamiento inteligente
- `retriever.py`: Búsqueda semántica (embeddings + pgvector) sobre un snapshot;
  las claves de la caché de resultados incluyen el ID del snapshot, así que un
  cambio de snapshot nunca sirve resultados obsoletos
- `search.py` / `search_db.py` / `search_query.py` / `search_semantic.py`: Búsqueda por palabras (índice invertido, frases y alias, umbral de relevancia, puntuación, sugerencias, filtros y orden), fusión semántica para preguntas, fragmentos y cursores de snapshot
- `cache.py`: Caché LRU para resultados de consultas
- `chat.py`: Manejadores de endpoints FastAPI
- `main.py`: Servidor FastAPI (`/chat`, `/search`, `/transcripts`, `/health`)
- `snapshots.py`: Qué snapshot RAG leer: regla de selección, sondeo del
  registro cada 15 segundos, disponibilidad
- `vector_db.py`: Consultas de solo lectura a PostgreSQL + pgvector; cada
  consulta recibe explícitamente el esquema del snapshot (sin `search_path`)

### Snapshots RAG

El indexador publica la base de conocimiento como snapshots inmutables
(esquemas `rag_s<id>`) registrados en `rag_meta.snapshots`; ver el
[README del indexador](../indexer/README.es-ES.md#esquema-de-base-de-datos). El agente:

- **selecciona** el snapshot publicado cuyo `format_version` admite
  (`SUPPORTED_FORMATS` es `{1, 2, 3, 4, 5}`) y cuyo espacio vectorial
  (`<embedding.model>@<EMBEDDING_DIM>`, o `embedding.space_id`) coincide con el
  suyo: primero el formato más alto y después el publicado más recientemente. Los formatos 2–5
  tienen anclas de sección; el formato 5 añade búsqueda por palabras segmentadas (`search_postings`). Un proceso que solo admite `{1}` sigue leyendo el
  formato 1. Si el snapshot elegido sigue siendo formato 1, no tiene
  `heading_anchor` y sus citas no llevan hash. `RAG_SNAPSHOT` fija un ID de
  snapshot. Antes de que el indexador cree `rag_meta`, el esquema
  `rag` original se lee como el snapshot implícito `legacy`;
- mantiene el snapshot actual **en memoria** y vuelve a aplicar la regla cada
  15 segundos en un hilo en segundo plano, de modo que un snapshot recién
  publicado o revertido surte efecto sin reiniciar. El chat y el lector usan
  esta selección; la paginación de búsqueda consulta `rag_meta` para validar el cursor;
- **fija cada petición** al snapshot vigente cuando empieza: todas las
  recuperaciones de una respuesta de `/chat`, y cada respuesta del lector, leen
  un único snapshot aunque se publique otro mientras tanto;
- sigue en marcha si la base de datos o un snapshot legible no están
  disponibles. Sin un snapshot seleccionado, `/health`, `/chat` y `/transcripts`
  devuelven `503` y el sondeo sigue reintentando. Después de seleccionar uno,
  un error posterior de la base de datos conserva ese snapshot: `/health`
  devuelve `503`, `/transcripts` y `/search` devuelven `503`, y `/chat` falla
  como un error normal del pipeline (`500`, o el evento `error` del flujo);
- se conecta con el rol de solo lectura `rag_agent` cuando
  `POSTGRES_AGENT_PASSWORD` está definido (no puede modificar datos ni bajo
  inyección de prompts); si no, recurre al superusuario y registra un aviso.

### Comportamiento de Enrutamiento

El enrutador clasifica la entrada del usuario en tres categorías, que alimentan
dos rutas de ejecución:

**Ruta Directa - Saludo** (sin recuperación):

- Saludos simples: "hi", "hello", "你好"
- Meta-preguntas: "quién eres", "qué puedes hacer"

**Ruta Directa - Fuera de Alcance** (sin recuperación):

- Conocimiento general: "1+1等于几", "法国首都是哪里"
- Temas no relacionados: "今天天气怎么样", "怎么煮面"
- Datos en tiempo real: clima, precios de acciones, actualidad
- El asistente no responde estas desde el conocimiento del modelo; en su lugar
  explica brevemente que quedan fuera del archivo de transcripciones y
  redirige a los temas del archivo

**Ruta RAG** (recuperación aumentada):

- Preguntas relacionadas con BedtimeNews (por defecto)
- Asuntos internos de China, política, economía
- Relaciones internacionales, geopolítica, conflictos
- Tecnología, ciencia, IA, infraestructura
- Problemas sociales, educación, salud, demografía

Antes de enrutar, un paso de condensación resuelve las referencias de las
preguntas de seguimiento contra hasta ocho turnos de historial proporcionados
por el cliente. Una consulta RAG sin documentos relevantes se reescribe y se
reintenta una vez antes de que el generador devuelva una respuesta sin
resultados.

### Límites de Fundamentación (Grounding)

- El prompt de generación indica al modelo respaldar las afirmaciones
  factuales con los documentos recuperados para el turno actual. La
  conversación anterior es contexto de referencia, no evidencia.
- La ruta sin recuperación indica al modelo rechazar respuestas factuales
  fuera del archivo.
- El post-procesamiento de citas repara enlaces de episodios conocidos y
  añade una lista de fuentes si el modelo no emite ninguna cita.
- Esta es una fundamentación basada en prompts y citas, no una verificación
  por afirmación. El servicio no comprueba si cada afirmación generada está
  implicada por su cita. El indicador `grounded` de la API significa que se
  proporcionaron documentos relevantes a la generación; no es una puntuación
  de implicación.

## Referencia de API

### POST /chat

**Solicitud:**

```json
{
  "question": "独山县的债务问题有多严重？",
  "history": [],
  "stream": false
}
```

**Parámetros:**

- `question` (obligatorio): Consulta del usuario
- `history` (opcional, por defecto: `[]`): Hasta ocho turnos previos de
  `{question, answer, grounded}`
- `stream` (opcional, por defecto: false): Habilita el streaming SSE

**Respuesta (sin streaming):**

```json
{
  "answer": "根据[[睡前消息588 · 城投债]](/transcripts/ShuiQianXiaoXi/0501-0600/0588.md#%E5%9F%8E%E6%8A%95%E5%80%BA)…另见[[参考信息490]](/transcripts/CanKaoXinXi/0401-0500/0490.md)。",
  "followups": ["独山县后来如何化解债务？"],
  "grounded": true
}
```

**Respuesta (streaming):**

```plaintext
data: {"type": "step", "step": "route", "content": "..."}
data: {"type": "citations", "urls": {"ShuiQianXiaoXi/0501-0600/0588.md#城投债": {"title": "睡前消息588", "label": "睡前消息588 · 城投债", "url": "/transcripts/ShuiQianXiaoXi/0501-0600/0588.md#%E5%9F%8E%E6%8A%95%E5%80%BA"}, "ShuiQianXiaoXi/0501-0600/0588.md": {"title": "睡前消息588", "label": "睡前消息588 · 城投债", "url": "/transcripts/ShuiQianXiaoXi/0501-0600/0588.md"}, "CanKaoXinXi/0401-0500/0490.md": {"title": "参考信息490", "label": "参考信息490", "url": "/transcripts/CanKaoXinXi/0401-0500/0490.md"}}}
data: {"type": "answer_chunk", "content": "根据"}
data: {"type": "answer_chunk", "content": "睡前"}
data: {"type": "answer_meta", "grounded": true}
data: {"type": "followups", "items": ["独山县后来如何化解债务？"]}
...
data: [DONE]
```

El flujo también puede contener `answer_final` cuando el post-procesamiento
modificó la respuesta transmitida, `error` en caso de fallo, y comentarios de
latido `: ping` durante las etapas silenciosas del pipeline.

Sin un snapshot legible, la respuesta sin streaming es `503` y una respuesta en
streaming lleva un evento `error` (`知识库暂时不可用，请稍后重试。`); cualquier
otro fallo es un `500` (`Chat processing failed`) o un evento `error`
(`回答生成失败，请稍后重试。`). El texto de la excepción solo se registra en el
log, nunca se devuelve.

**Límite de tiempo.** Un `/chat` puede durar como mucho 240 segundos
(`CHAT_TIME_LIMIT_S` en `src/chat.py`). Un stream que lo alcanza termina con un
evento `error` (`回答超时，请缩小问题范围后重试。`) seguido de `[DONE]`; una
petición sin streaming recibe `504`. Es la capa más interna de los tiempos de
parada (límite de 240 s < 270 s de parada ordenada de uvicorn < 300 s de
`stop_grace_period` de compose < 5 minutos de drenaje del proxy), así que
detener o sustituir el agente nunca corta una respuesta; ver
[el diseño blue-green](../docs/designs/20261008_blue-green-deployment.md).

### GET /search

Búsqueda de palabras en el cuerpo completo, incluidos pasajes cortos descartados
por embeddings, sobre la tabla `search_postings` del formato de snapshot 5. La
segmentación usa el diccionario fijado más 1.617 palabras descubiertas en el
corpus y revisadas (中芯国际, 宁德时代…); los nombres que aún se parten en
caracteres sueltos se vuelven a unir en una frase contigua (阿尔忒弥斯 nunca
coincide por un 斯 aislado). Los nombres de `search_aliases.txt` son equivalentes
(川普 = 特朗普, 国内生产总值 = GDP). Las palabras de pregunta y los caracteres
sueltos solo suman puntos; las palabras clave más raras deben alcanzar un umbral
de cobertura, se descartan los resultados por debajo del 20 % de la mejor
puntuación del cuerpo y el título solo reordena. Si una palabra no aparece en el
corpus, `suggestion` propone una corrección (阿尔特弥斯 → 阿尔忒弥斯).

Las preguntas (为什么, 哪些, …吗, o palabras como 问题 y 影响) añaden una búsqueda
semántica (una llamada de embedding; `search_semantic` la desactiva) fusionada por
rango recíproco; `match` de cada resultado indica keyword, semantic o both. El
reordenador opcional (`rerank.model`) está desactivado por defecto: en las preguntas
etiquetadas bajó el MRR de 0,910 a 0,717.

Parámetros: `q`, `limit` (1–50), `cursor`, `sort` (`relevance` / `date`),
`channel`, `year`. La respuesta añade `mode`, `reranked`, `suggestion` y `facets`
(resultados por canal y año antes de filtrar). El cursor fija consulta, tamaño
de página, orden y filtros. Véase el
[diseño de búsqueda](../docs/designs/20261029_keyword-search-precision.md).

**Endpoint interno:** `/search` permanece en la red interna; el servicio web lo
traslada como `/api/search` para el panel「搜索」. El puerto
normal del agente es privado; el overlay
de muestras lo vincula a `127.0.0.1:18001` (`SAMPLE_AGENT_PORT` cambia el puerto).

```sh
# Despliegue normal: acceder a la API desde el contenedor del agente.
docker compose exec agent curl -G 'http://localhost:8000/search' \
  --data-urlencode 'q=贵州 债务' --data-urlencode 'limit=20'

# Solo overlay de muestras: acceso directo desde localhost.
curl -G 'http://127.0.0.1:18001/search' \
  --data-urlencode 'q=贵州 债务' --data-urlencode 'limit=20'
```

| Parámetro | Obligatorio | Contrato                                                                                                                     |
| --------- | ----------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `q`       | Sí          | 1–512 caracteres Unicode; texto natural segmentado; máximo 64 palabras analizables distintas de hasta 64 caracteres; sin NUL |
| `limit`   | No          | 1–50 resultados por página; 20 por defecto                                                                                   |
| `cursor`  | No          | El `next_cursor` recibido, hasta 16.384 caracteres; conservar orden de palabras analizadas y tamaño de página                |

La respuesta incluye `query` original, `terms` normalizados, `snapshot_id`,
`total` exacto, `results` ordenados por relevancia y `next_cursor` nullable. Cada
resultado contiene `doc_id`, `title` estandarizado, `source_title` real, programa,
fecha, puntuación sin redondear, palabras coincidentes `matched_terms` y hasta tres fragmentos. Cada resultado puede coincidir solo con parte de `terms`. Los fragmentos incluyen
anclas de tema existentes (vacías para el preámbulo) y partes de texto literal
con indicadores de resaltado, sin generar HTML. Ejemplo con valores ilustrativos:

```json
{
  "query": "贵州 债务",
  "terms": ["贵州", "债务"],
  "snapshot_id": "s20261018t095951z_3f23dda",
  "total": 1,
  "results": [
    {
      "doc_id": "ShuiQianXiaoXi/0501-0600/0588.md",
      "title": "睡前消息588",
      "source_title": "【睡前消息588】城投债四大网红",
      "channel": "ShuiQianXiaoXi",
      "publication_date": "2023-05-12",
      "score": 3.82,
      "matched_terms": ["贵州", "债务"],
      "snippets": [
        {
          "heading": "城投债",
          "heading_anchor": "城投债",
          "parts": [
            {"text": "贵州", "highlight": true},
            {"text": "的", "highlight": false},
            {"text": "债务", "highlight": true}
          ]
        }
      ]
    }
  ],
  "next_cursor": null
}
```

Envía `next_cursor` como `cursor` para continuar sobre el snapshot publicado
original aunque aparezca uno nuevo. El cursor no amplía la retención ni permite
eludir `RAG_SNAPSHOT`. Un cursor nulo indica que no hay otra página.

| Estado HTTP | Significado                                                                                                   |
| ----------- | ------------------------------------------------------------------------------------------------------------- |
| `200`       | Resultados, o `results` vacío con `total = 0` sin coincidencias                                               |
| `410`       | Snapshot del cursor inexistente, retirado, eliminado o incompatible; reiniciar búsqueda                       |
| `422`       | Consulta/límites/cursor inválidos, sin palabras analizables, o cambio de orden normalizado o tamaño de página |
| `503`       | Índice no listo (incluidos formatos 1–4), o base de datos/servicio no disponible                              |

El [diseño backend completado](../docs/designs/20261018_keyword-search-backend.md)
explica el índice GIN por palabras, la verificación exacta, la puntuación y el ciclo de vida de los snapshots. Desde la raíz,
el primer comando verifica muestras localhost sin escrituras; `--lifecycle`
publica además un snapshot de muestra y comprueba retirada, rollback y restauración:

```sh
uv run --no-sync python scripts/test_keyword_search_e2e.py
uv run --no-sync python scripts/test_keyword_search_e2e.py --lifecycle
```


### GET /transcripts

Índice de navegación del lector a partir de la tabla `transcripts` del snapshot actual:
`{"items": [{doc_id, canonical_title, source_title, channel, publication_date, source_hash, updated_at}, ...]}`,
ordenado por programa y, dentro de cada uno, por `publication_date` de más
reciente a más antigua. Las respuestas llevan `ETag` (`Cache-Control: no-cache`)
y responden a `If-None-Match` con `304`. `503` si la base de datos o un
snapshot legible no están disponibles.

### GET /transcripts/{doc_id}

Una transcripción renderizada por su URI exacta (p. ej.
`/transcripts/ShuiQianXiaoXi/0501-0600/0588.md`): los mismos campos más
`body_html` y, cuando el snapshot tiene la columna, `body_markdown`. Solo se aceptan URIs relativas canónicas `.md`; cualquier otra
entrada o una URI desconocida devuelve `404`. Mismo comportamiento `ETag`/`304`/`503`.

### GET /health

Sonda de disponibilidad. `200` cuando la base de datos es accesible y hay un
snapshot legible seleccionado; si no, `503` con un `reason` (base de datos
inaccesible, ningún snapshot publicado en el espacio vectorial del agente,
snapshot fijado retirado o inexistente, ...). Se sirve desde el último resultado
del sondeo de snapshots (como mucho de hace 15 s): no consulta la base de datos
ni llama a ningún modelo.

```json
{
  "ready": true,
  "snapshot": {
    "id": "s20261007t091512z_a1b2c3d",
    "schema": "rag_s20261007t091512z_a1b2c3d",
    "format_version": 1,
    "embedding_space": "Qwen/Qwen3-Embedding-4B@2560",
    "published_at": "2026-10-07T09:15:40Z",
    "data_age_seconds": 3600,
    "source_commit": "a1b2c3d..."
  },
  "embedding_space": "Qwen/Qwen3-Embedding-4B@2560",
  "supported_formats": [1, 2, 3, 4, 5],
  "pinned_by_config": null,
  "checked_at": "2026-10-07T10:15:38Z",
  "indexer_status": {
    "last_run_at": "...",
    "last_result": "no_change",
    "last_error": null,
    "last_published_at": "...",
    "consecutive_failures": 0
  }
}
```

`indexer_status` no afecta a la disponibilidad (un snapshot más antiguo sigue
sirviendo); úsalo para alertas, p. ej. 3 fallos consecutivos o más de 3 horas
sin ejecución. El archivo compose usa `/health` como comprobación de salud del
contenedor del agente.

En el despliegue normal el cuerpo completo es interno. El overlay de muestras también publica el agente en loopback para desarrollo. `web` expone
públicamente una forma recortada como `GET /readyz`: el mismo código de estado,
pero solo `ready`, `reason` y el `id`, `format_version` y `embedding_space` del
snapshot, nunca `indexer_status` (su `last_error` puede contener texto de
errores internos).

## Evaluación

Estos son arneses de evaluación manuales (acceden a una base de datos/LLM
real), no pruebas unitarias automatizadas. Para las pruebas unitarias consulta
el directorio `tests/` de este componente (ejecuta con
`cd agent && uv run pytest`).

### Evaluar el Agente (Flujo RAG Agente Completo)

```bash
# Probar una sola consulta personalizada
docker compose exec agent python -m src.eval_agent -q "独山县的债务问题"
docker compose exec agent python -m src.eval_agent --query "王文银的创业故事有哪些可疑之处"

# Listar categorías de consultas
docker compose exec agent python -m src.eval_agent --list-categories

# Probar una categoría específica
docker compose exec agent python -m src.eval_agent --category education

# Muestra aleatoria
docker compose exec agent python -m src.eval_agent --random 10

# Limitar a las primeras N consultas
docker compose exec agent python -m src.eval_agent --limit 3
```

### Evaluar el Recuperador (Solo Recuperación)

```bash
# Puntúa el conjunto fijo de 20 consultas etiquetadas. Se ejecuta contra la API
# de embeddings y la base de datos en vivo, luego añade recall@k y los rangos
# por consulta al historial rastreado agent/eval_results/retriever.json en el
# host.
docker compose run --rm --build \
  --volume ./agent/eval_results:/app/eval_results \
  agent python -m src.eval_retriever --labelled

# Opcionalmente identifica una ejecución en el historial.
docker compose run --rm --build \
  --volume ./agent/eval_results:/app/eval_results \
  agent python -m src.eval_retriever --labelled --run-label grader-change

# Probar una sola consulta personalizada
docker compose exec agent python -m src.eval_retriever -q "独山县"
docker compose exec agent python -m src.eval_retriever --query "你的问题"

# Probar la recuperación con parámetros personalizados
docker compose exec agent python -m src.eval_retriever \
  --category education \
  --match-count 10 \
  --threshold 0.3

# Muestra aleatoria
docker compose exec agent python -m src.eval_retriever --random 20
```

## Configuración

### Selección de Modelos

El chat y los embeddings son cada un grupo «endpoint compatible con OpenAI +
modelo + clave», configurados de forma independiente bajo `generation` /
`embedding` en `config.yml` (independiente del proveedor: DeepSeek,
SiliconFlow, OpenAI o una pasarela propia solo cambian tres líneas):

```yaml
generation:
  api_key: "..."
  base_url: "https://api.deepseek.com"
  model: "deepseek-v4-flash"        # modelo de generación (respuesta final)
  fast_model: "deepseek-v4-flash"   # modelo rápido (condensación, enrutamiento, reescritura, calificación)

embedding:
  api_key: "..."
  base_url: "https://api.siliconflow.com/v1"
  model: "Qwen/Qwen3-Embedding-4B"
```

**Notas:**

- Cambiar de proveedor (OpenAI, una pasarela propia, ...) solo cambia los
  valores de `base_url` / `model` / `api_key` — sin cambios de código.
- **El espacio vectorial debe coincidir con el del snapshot.** Los vectores de
  consulta deben venir del modelo con el que se construyó el snapshot, así que
  el agente solo lee snapshots de su propio espacio vectorial:
  `<embedding.model>@<EMBEDDING_DIM>` (`.env`, por defecto `2560` para
  `Qwen/Qwen3-Embedding-4B`), o `embedding.space_id` si está definido. Cambiar
  de modelo implica que el indexador construya antes un nuevo snapshot —
  consulta el manual "Cambiar el Modelo de Embedding" en
  `indexer/README.es-ES.md`.

**Base de datos y snapshots** (variables de entorno que pasa `compose.app.yml`:
las dos primeras de `.env`, `RAG_SNAPSHOT` por instancia en la línea de
comandos):

- `POSTGRES_AGENT_PASSWORD`: conectar con el rol de solo lectura `rag_agent`
  (recomendado). Sin definir → se usa `POSTGRES_USER` con un aviso
- `EMBEDDING_DIM`: dimensión de los vectores de consulta (parte del espacio vectorial)
- `RAG_SNAPSHOT`: ID de snapshot opcional que fijar (diagnóstico, fijación a
  largo plazo); el agente deja de seguir snapshots nuevos y pasa a no estar
  listo si ese snapshot se retira o se borra

**Ajustes de Recuperación:**

- `match_count`: Por defecto 30 (`retrieval_match_count` en `config.yml`), aumenta para mejor
  recall
- `match_threshold`: Por defecto 0.4 (`match_threshold` en `config.yml`), aumenta para mayor
  precisión (pero menos resultados)
- `top_k`: Por defecto 15 (`retrieval_top_k` en `config.yml`), máximo de chunks únicos
  enviados a calificación
- El reintento de refinamiento de consultas está fijado actualmente a un solo
  reintento en `create_initial_state()`; no se configura mediante una variable
  de entorno

## Desarrollo

### Estructura del Proyecto

```plaintext
agent/src/
├── main.py            # Servidor FastAPI
├── chat.py            # Manejadores de endpoints
├── agent.py           # API RAG agente
├── graph.py           # Flujo de trabajo LangGraph
├── retriever.py       # Búsqueda semántica con caché por snapshot
├── search.py          # Búsqueda, fragmentos y cursores
├── search_query.py    # Unidades de consulta: frases, alias, palabras clave, preguntas
├── search_semantic.py # Búsqueda semántica de preguntas, fusión, reordenación
├── search_aliases.txt # Nombres equivalentes
├── search_words.txt   # Palabras descubiertas (idénticas a las del indexador)
├── search_text.py     # Análisis chino compartido y fijado
├── search_db.py       # Índice invertido, SQL de relevancia, cuerpos de página
├── cache.py           # Implementación de caché LRU
├── snapshots.py       # Selección de snapshot, sondeo, disponibilidad
├── vector_db.py       # Consultas de solo lectura cualificadas por snapshot
├── models.py          # Modelos Pydantic
├── settings.py        # Configuración
├── uri_mapping.py     # Título de cita de respaldo a partir de la URI
├── eval_agent.py      # Arnés de evaluación manual del pipeline
├── eval_retriever.py  # Arnés de evaluación manual de recuperación
├── eval_search.py     # Regresión de búsqueda por palabras (eval_search_labels.json)
└── eval_queries.py    # Categorías y ejemplos de consultas de evaluación
```

### Acceso de Red

El despliegue normal mantiene el agente en las redes internas de Docker. El
overlay de muestras vincula además la API a `127.0.0.1:18001` (el puerto se cambia con
`SAMPLE_AGENT_PORT`):

```bash
# Acceso desde el host (vía docker exec)
docker compose exec agent curl http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"question": "test"}'

# Acceso desde otro contenedor (vía nombre de servicio)
curl http://agent:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"question": "test"}'
```

En el despliegue normal, el frontend web es el único servicio publicado al host — HTTP puro en el
puerto 8080, sin TLS (la exposición pública y la terminación TLS se gestionan
fuera de este repositorio). Hace proxy de `/chat` al agente a través de la red
interna de Docker; solo el overlay localhost publica el puerto del agente.

El agente está en dos redes: la red privada de su instancia de aplicación,
compartida solo con el `web` de esa instancia (donde `agent` resuelve solo a
este agente), y la red de la capa de datos, para alcanzar `postgres`. Durante
un despliegue blue-green el agente de cada instancia está en la red de datos,
así que allí el alias `agent` resuelve a todos ellos: **nada en la red de la
capa de datos puede llamar a `agent`** (postgres y el indexador nunca lo
hacen). Ver `compose.app.yml`.

**Parada ordenada.** Con SIGTERM, uvicorn (iniciado con `exec`, así que recibe
la señal como PID 1) deja de aceptar conexiones y permite que las peticiones en
curso, incluidos los streams, terminen durante hasta 270 s; el
`stop_grace_period` de compose es de 300 s. Por eso un `docker compose stop` o
una recreación en el sitio espera hasta 5 minutos mientras haya un stream
abierto.

### Depuración

```bash
# Ver logs
docker compose logs -f agent

# Acceder al contenedor
docker compose exec agent sh

# Los nombres de contenedor siguen al proyecto compose (p. ej.
# bedtimenews-app-green-agent-1); usa el nombre del servicio:
docker compose ps agent

# Disponibilidad y snapshot servido
docker compose exec agent curl -s http://localhost:8000/health

# Probar la conexión a la base de datos (el helper vive en el servicio indexer)
docker compose exec indexer python -m src.debugger test

# Probar una sola consulta
docker compose exec agent python -m src.eval_agent --limit 1
```

## De dónde vienen los títulos de las citas

Cada sección es una fuente propia. El id es `URI#ancla`, compuesto en la recuperación a partir de `doc_id` y `heading_anchor`. El modelo no escribe el título normalizado ni la URL. Como mucho copia el id de la fuente. La reparación escribe como texto del enlace el título normalizado seguido de ` · ` y el nombre de la sección (el encabezado en texto plano, de 12 caracteres como máximo, recortado con un único `…` si es más largo) y deja el ancla en el enlace. Un enlace a todo el documento muestra solo el título. El evento `citations` lleva `title` y `label`, y las citas adyacentes que apuntan al mismo enlace se muestran una sola vez. Cada grupo de citas se coloca dentro de la frase que respalda, entre paréntesis de ancho completo y antes de la puntuación final de la frase (`……很激烈（[参考信息29 · 招生]）。`); se aplica tras la generación y durante el streaming, sin depender del modelo. Dentro de un párrafo, una fuente citada por varias frases consecutivas (o cláusulas separadas por punto y coma) sin otra fuente entre ellas se muestra una sola vez, en la última. Si el modelo escribe únicamente el nombre del episodio, el enlace abre una sección de esta recuperación: la que coincide con el texto anterior o, si no hay coincidencia, la de mayor similitud. No abre el inicio de la transcripción. Un preámbulo sin ancla de tema sigue siendo un enlace al documento entero.

Los títulos provienen de `documents.title` del snapshot, unido con LEFT JOIN durante la
recuperación (escrito por el indexador desde el `URI映射.md` de origen). Si falta
esa fila, se aplica una regla general:

| Directorio         | Prefijo del título |
| ------------------ | ------------------ |
| `ShuiQianXiaoXi/`  | 睡前消息           |
| `CanKaoXinXi/`     | 参考信息           |
| `GaoJian/`         | 高见               |
| `JiangDianHeiHua/` | 讲点黑话           |
| `ChanJingPoBiJi/`  | 产经破壁机         |

Las 29 excepciones documentadas (los especiales de `misc/` y similares) no se
pueden derivar; en ese caso se muestra el propio URI: una etiqueta fea sobre un
enlace que sigue funcionando.

Los enlaces de las citas apuntan al lector de la aplicación:
`/transcripts/<URI>` o `/transcripts/<URI>#<anchor>` (fuente en GitHub `blob/main/contents/<URI>`)
