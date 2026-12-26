# Frontend 服务

中文 | [English](README.en.md) | [Español](README.es-ES.md)

睡前消息知识库的自定义 Web 前端：聊天问答与站内文稿阅读一体的单页应用
（HTML/CSS/JS），由轻量 FastAPI 服务托管，并将聊天流与文稿 API 代理到内部
agent 后端；文稿列表与正文阅读器同源托管于 `/transcripts`。

全栈安装说明参见[主 README](../README.md)。

## 设计

- **主题：** 纯色 chatbot 配色（近 ChatGPT / Claude 默认观感）——深色底
  `#212121`、浅色底 `#ffffff`，单一绿色主强调色 `--accent`，无背景渐变、
  无双强调色装饰。浅/深默认跟随 `prefers-color-scheme`；页头 SVG 太阳/
  月亮切换写入 `localStorage`（刷新和新开标签都保留；`sessionStorage` 仅作后备）。
- **颜色令牌**语义化、可换肤（`--bg`、`--surface`、`--line`、`--text`、
  `--text-dim`、`--muted`、`--accent`、`--user-bubble` 等），深色在
  `:root`，浅色在 `[data-theme="light"]`。
- **字体：** 系统 CJK 无衬线栈；等宽仅用于少量机器标签。不加载 webfont CDN。
- **布局（自动按视口宽度，无手动切换）：**
  - **桌面（>900px）：** 常驻左右各半的双栏。左栏顶部是「AI对话 | 搜索」
    两个 tab；右栏是阅读栏，默认显示「最新文稿」（最近 50 篇，服务端渲染），
    也显示栏目列表或文稿正文。页头显示栏目链接（睡前消息 / 参考信息 / …）、
    以竖线隔开的「最新文稿」（时钟图标）和「下架合集」（圆圈斜线图标），
    以及 GitHub 与主题按钮（圆角方框）。
    示例区按 8 类各 1 题、两列四行，下方有「浏览全部文稿」栏目入口。
  - **手机（≤900px）：** 检索（AI对话或搜索）与文稿全屏互斥；底栏「检索 | 文稿」
    左右半分，「检索」回到上次使用的 AI对话或搜索。从 AI 回答或搜索结果打开的
    文稿悬浮其上，关闭后回到原来的会话或结果（滚动位置不变）。示例区不显示
    类名，8 个 starter 两列四行；无「浏览全部文稿」入口（用底栏文稿）。
    页头图标无边框；Edit 链接仅桌面显示。
- **阅读栏：** 固定高度槽位（返回 / Edit / 关闭），列表↔正文切换时顶部分割线
  不跳动；正文内不渲染标题/`h2`/脚注分隔横线。
- **信号采集日志：** RAG 阶段（condense → … → generate）实时显示，回答开始后
  锁定并折叠。

## 功能

- 附录来源快照：网页文字存档、PDF/图片原件预览，以及其它原文件下载
- 匿名聊天（无需登录）
- 系统感知浅/深主题 + SVG 手动切换
- 示例问题（桌面按类、手机扁平）与桌面「浏览全部文稿」栏目入口
- 「搜索」面板：按词搜索全部正文，命中词高亮，摘要直达对应段落。空闲时
  显示 logo 与随机 10 个搜索 starter，输入框占位文字每 5 秒轮换一个 starter
- 搜索有独立地址：`/search` 打开空白的「搜索」页（点击「搜索」tab 同理）；每次搜索把地址更新为
  `/search?q=<关键词>`，直接访问该地址会立即执行搜索。桌面右栏已打开文稿时，
  地址保持为该文稿，不被搜索覆盖。浏览器可通过 `/opensearch.xml` 把本站
  添加为站内搜索
- 「最新文稿」有独立地址 `/latest`（桌面与首页相同；手机直接全屏显示列表）
- B站原视频已下架的文稿，在栏目列表和「最新文稿」的标题后显示「下架」徽章。
  标记来自文稿仓日期行的 `| 下架` 字段（`发布日期 YYYY-MM-DD | 下架 | …`）
- 「下架合集」（`/taken-down`）把全部栏目的下架文稿列在一个列表里，发布时间新→旧。
  页头入口仅桌面显示；手机可直接打开该地址
- 栏目 chips + 文稿列表（发布时间新→旧，无日期沉底）+ 正文阅读
- 桌面文稿页 GitHub Edit（指向 Transcripts 仓库 `edit/main/contents/…`）
- 实时 SSE 流式输出与可见流水线步骤
- markdown-it 渲染回答（本地内置，`html:false`）与应用内引用跳转
- 直接打开 `/transcripts/<URI>#<anchor>`，或在已打开的文稿里只改 hash，都会把阅读栏滚到对应标题。找不到该 id 时停在正文开头。滚动的是阅读栏，不是浏览器对 hash 的默认滚动
- 会话仅存当前页（刷新清空）
- 键盘可用；尊重 `prefers-reduced-motion`

## 架构

![Frontend 请求架构](../docs/diagrams/frontend-architecture.svg)

Frontend：

- 运行在 Docker 容器中，通过纯 HTTP 对外提供服务，端口 8080（无 TLS——
  公网暴露与 TLS 终止由本仓库之外处理）
- 默认部署中是唯一发布到宿主机的服务（`FRONTEND_PORT`，默认 8080）
- 通过内部 Docker 网络将 `/chat` 与文稿 API 代理给 agent；sample overlay 会另将 Agent 绑定到 loopback 供 API 开发

## 组件

- **server.py** — FastAPI：托管 `static/`，服务端渲染首页、栏目页与文稿页，
  `/api/starters`、文稿与关键词搜索 API 代理、`/chat` SSE 代理、
  `/search`、`/latest`、`/taken-down` 页面、附录来源快照、robots/sitemap/OpenSearch/短链接、健康检查端点
- **starters.py** — 示例问题数据（类别 + 问题）与搜索 starter
- **static/index.html** — 标记、主题引导脚本、底栏 tab、对话模板
- **static/styles.css** — 纯色设计令牌与桌面/手机布局
- **static/app.js** — 路由、栏目/列表/正文、示例、composer、主题、SSE、Markdown
- **static/markdown-it.min.js** — 本地 Markdown 渲染器（MIT），按需加载
- **static/bedtimenews.webp** — favicon / 品牌 logo
- **static/BingSiteAuth.xml** — Bing 站长工具的站点验证文件
- **pyproject.toml** — 依赖（`fastapi`、`uvicorn`、`httpx`）

## 端点

| 方法 | 路径                             | 用途                                                                       |
| ---- | -------------------------------- | -------------------------------------------------------------------------- |
| GET  | `/`                              | 首页：带规范链接与 SEO 元数据渲染的 SPA 外壳（`static/index.html`）        |
| GET  | `/latest`                        | 最新文稿（同首页的阅读栏，带 `ItemList` 结构化数据）                       |
| GET  | `/taken-down`                    | 下架合集（全部栏目中B站原视频已下架的文稿）                                |
| GET  | `/search?q={keyword}`            | 打开「搜索」tab；带 `q` 时预填并立即搜索（结果页 `noindex`、无 canonical） |
| GET  | `/transcripts?channel={channel}` | 服务端渲染的栏目列表（不带 channel 的 `/transcripts`：`308` 到 `/`）       |
| GET  | `/transcripts/{doc_id}`          | 服务端渲染的文稿页                                                         |
| GET  | `/api/starters`                  | 示例问题与搜索 starter JSON（`categories`、`search`）                      |
| GET  | `/api/search`                    | 关键词搜索（代理 agent，含 `sort`、`channel`、`year`；状态码透传）        |
| POST | `/api/search/click`              | 匿名记录一次搜索结果点击（写入日志，返回 204；请求体超过 2048 字节：`413`） |
| GET  | `/api/transcripts`               | 文稿索引（代理 agent）                                                     |
| GET  | `/api/transcripts/{doc_id}`      | 单篇文稿（代理 agent；格式不合法的 `doc_id` 直接返回 `404`，不调用 agent） |
| POST | `/chat`                          | 将 agent 的 SSE 流代理给浏览器（请求体超过 128 KiB：`413`）                |
| GET  | `/healthz`                       | 仅 `web` 自身的存活检查（从不调用 Agent）：`status`、`version`、`instance` |
| GET  | `/readyz`                        | 本实例的就绪检查：Agent `/health` 的状态码（200 / 503），响应体经裁剪      |
| GET  | `/index.html`                    | `308` 重定向到 `/`                                                         |
| GET  | `/robots.txt`                    | 允许抓取，但禁止 `/snapshots/`，并指向 sitemap                             |
| GET  | `/snapshots/{shard}/{name}`      | 附录来源快照：渲染的网页文本，或原始 PDF/图片等文件（`noindex`；未设置 `SNAPSHOTS_DIR` 时 `404`） |
| GET  | `/sitemap.xml`                   | 首页、`/latest`、`/taken-down`、各栏目列表及全部文稿                       |
| GET  | `/opensearch.xml`                | OpenSearch 描述，浏览器站内搜索指向 `/search?q=`                           |
| GET  | `/s/{short_id}`                  | 短链接，`302` 跳转到文稿                                                   |

本服务把 `/api/search` 代理给 agent 的 `GET /search`，「搜索」面板即基于它。
参数和返回值见 [Agent 搜索 API](../agent/README.md#get-search)。面板提供排序（相关度/时间）、
频道和年份筛选（选项来自 `facets`，写入地址 `/search?q=…&sort=…&channel=…&year=…`）、
“你是不是要找”纠错、每条结果的“缺少：…”或“语义相关”说明。打开结果时，面板向
`/api/search/click` 发送匿名信标（查询、文稿、名次、匹配方式、模式与快照，不含身份或地址），
服务端校验后以 `search_click {json}` 写入日志，可用 `scripts/search_clicks.py` 汇总。
所有 `/api/` 响应都带 `X-Robots-Tag: noindex`，不进入搜索引擎索引，但不在
robots.txt 中屏蔽，以免影响爬虫渲染页面。
localhost 的 18001 端口由 sample overlay 直接发布，不是前端路由。

## 开发流程

容器运行 `uvicorn server:app`。修改 Python 或静态文件后，重新构建并
重启：

```bash
# Frontend 发布在宿主机上（FRONTEND_PORT，默认 8080）
docker compose build web
docker compose up -d web
open http://localhost:8080
```

> 如果重新构建后似乎仍在提供旧代码，使用 `--no-cache`。

### 不使用 Docker 运行

```bash
cd frontend
pip install .
# 指向一个可达的 agent 后端：
AGENT_BACKEND_HOST=localhost AGENT_BACKEND_PORT=8000 \
  uvicorn server:app --reload --port 8080
```

### 自定义

- **示例问题 / 类别：** 编辑 `starters.py`（`CATEGORIES`）。
- **样式：** 编辑 `static/styles.css`（设计令牌位于 `:root`）。
- **文案 / 布局：** 编辑 `static/index.html`。
- **Logo / favicon：** 替换 `static/bedtimenews.webp`。它以约 1.85rem 渲染，
  保持小体积即可——128px 见方足以覆盖 hi-DPI，且该文件被
  `CachedStaticFiles` 缓存一周。

## 配置

| 变量                         | 默认值                 | 用途                                                                                                                |
| ---------------------------- | ---------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `AGENT_BACKEND_HOST`         | `agent`                | Docker 网络上的 agent 服务名                                                                                        |
| `AGENT_BACKEND_PORT`         | `8000`                 | Agent 端口                                                                                                          |
| `APP_PORT` / `FRONTEND_PORT` | `8080`                 | Frontend 发布到的宿主机端口：蓝绿部署时每个实例用 `APP_PORT`，未设置时回退为 `.env` 中的 `FRONTEND_PORT`            |
| `APP_VERSION`                | （空）                 | 页头与 `/healthz` 显示的版本；compose 取自 `APP_IMAGE_TAG`，未设置时回退为 `IMAGE_TAG`（`latest`/空时回退为包版本） |
| `APP_INSTANCE`               | `local`                | `/healthz` 报告的实例标签（蓝绿部署时为 compose 项目名）                                                            |
| `PUBLIC_BASE_URL`            | `https://bedtime.blog` | canonical、sitemap 与 robots 中 URL 的源站，也是复制回答时站内链接的前缀（页面从 `public-base-url` meta 标签读取）                                                                        |
| `SNAPSHOTS_DIR`              | （未设置）         | 附录来源快照目录；未设置时 `/snapshots/…` 返回 `404`。compose 设为 `/snapshots`                               |

### 健康检查端点

两者都和其它路径一样经边缘代理对外公开：

- `GET /healthz` 只由 `web` 自身应答，从不调用 Agent：
  `{"status":"ok","version":"0.4.0","instance":"bedtimenews-app-green"}`。Agent 或数据库故障不应导致编排工具重启 `web`。
- `GET /readyz` 调用本实例 Agent 的 `/health`（超时 3 秒）并返回其状态码：Agent 可连接数据库且有可服务的快照时为 200，否则为 503。
  响应体裁剪为 `ready`、`reason`（未就绪时）以及快照的 `id`、`format_version`、`embedding_space`；
  Agent 的完整响应体（含 Indexer 最近的错误文本）从不转发。部署工具据此决定是否切流量。

compose 文件以 `/healthz` 作为 `web` 的健康检查（镜像中没有 `curl`，因此使用 Python 的 `urllib`）。

### 安全加固

- 只提供上表中的路径与 `static/` 中的文件：FastAPI 的 `/docs`、`/redoc` 与 `/openapi.json` 已关闭；
  文稿代理只转发校验过的文稿 URI，因此外部无法访问 agent 的其他端点。
- `/chat` 最多读取 128 KiB 请求体，`/api/search/click` 最多读取 2048 字节（超出都在读完之前返回 `413`）；问题与历史的长度由 agent 校验。
- 上游故障只以通用提示返回给浏览器，细节仅写入日志。
- 每个响应都带有 Content-Security-Policy（`frame-ancestors 'none'`、
  `object-src 'none'`、`base-uri 'none'` 等）、`X-Content-Type-Options`、
  `X-Frame-Options` 与 `Referrer-Policy`。

### 优雅停止

收到 SIGTERM 后 uvicorn 停止接受新连接，并让进行中的请求（包括流式 `/chat`，最长为 Agent 的 240 秒上限）最多再运行 270 秒；
compose 的 `stop_grace_period` 为 300 秒。因此有流尚未结束时，`docker compose stop` 或原地重建最多会等待 5 分钟。

## 调试

```bash
# 日志
docker compose logs -f web
# 容器名随 compose 项目而定（如 bedtimenews-app-green-web-1），请按服务名操作：
docker compose ps web
curl -s localhost:8080/readyz

# 从容器内检查后端连通性（slim 镜像没有 ping/curl；
# 用自带的 Python + httpx 代替）
docker compose exec web python -c "import httpx; print(httpx.post(
    'http://agent:8000/chat', json={'question': '测试'}, timeout=120).text)"
```

## API 契约

Frontend 代理 agent 的 `/chat` 端点。

### 请求

```json
{
  "question": "string (required)",
  "history": [{"question": "…", "answer": "…", "grounded": true}],
  "stream": true
}
```

`history` 可选；浏览器最多发送最近三轮对话。

### 流式响应（SSE）

```json
{"type": "step", "step": "condense|route|rewrite|retrieve|grade|generate", "content": "…"}
{"type": "citations", "urls": {"ShuiQianXiaoXi/0501-0600/0588.md#城投债": {"title": "睡前消息588", "url": "/transcripts/ShuiQianXiaoXi/0501-0600/0588.md#%E5%9F%8E%E6%8A%95%E5%80%BA"}, "ShuiQianXiaoXi/0501-0600/0588.md": {"title": "睡前消息588", "url": "/transcripts/ShuiQianXiaoXi/0501-0600/0588.md"}, "CanKaoXinXi/0401-0500/0490.md": {"title": "参考信息490", "url": "/transcripts/CanKaoXinXi/0401-0500/0490.md"}}}
{"type": "answer_chunk", "content": "…"}
{"type": "answer_final", "content": "…", "grounded": true}
{"type": "answer_meta", "grounded": true}
{"type": "followups", "items": ["…"]}
{"type": "error", "content": "…"}
```

服务器可能在事件之间发送 `: ping` SSE 注释，并以 `data: [DONE]` 结束每条
流。成功的一轮恰好发送 `answer_final` 或 `answer_meta` 之一。引用 URL 为
应用内路径 `/transcripts/…`（不是 GitHub Pages）。

## 限制（MVP）

- **无鉴权** — 仅匿名使用
- **无持久化** — 刷新即清空会话
- **会话仅限单标签页** — 没有跨标签页或服务端历史

## 故障排查

**8080 端口被占用：** 在 `.env` 中把 `FRONTEND_PORT` 设为其它宿主机端口，
并重建服务（`docker compose up -d web`）。

**无法连接后端：**

- `docker compose ps agent` 与 `docker compose logs agent`
- 从容器内检查连通性（见[调试](#调试)）

**修改未生效：** 重新构建（`--no-cache`）并强制刷新浏览器
（Cmd/Ctrl+Shift+R）。
