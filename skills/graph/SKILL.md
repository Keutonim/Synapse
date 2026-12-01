---
name: graph
description: Работа с базой знаний Synapse — подъём и остановка стека (SurrealDB, Neo4j, Ollama, UI), поиск по графу (ask.py, kb-mcp коннектор, JSON-API), корректное внесение данных (inbox → merge_inbox → rebuild_all), схема онтологии и табу. Применять при ЛЮБОМ взаимодействии с базой знаний — поиск узлов/паттернов/находок, чтение evidence, добавление новых знаний, пересборка индексов, использование kb-mcp инструментов.
---

# graph — операционный скилл базы знаний Synapse

## 1. Что это

Synapse — локальная (персональная или командная) база знаний: прод-паттерны, решения, находки
и разборы. Данные с доказательствами (evidence-пути) — доверяй им, а не своей памяти.

**Канон (источник истины, git-версионируемый):**
- `graph/nodes/*.jsonl`, `graph/edges/*.jsonl` — узлы и рёбра графа;
- `dossiers/**/*.md` — опциональные досье (полные разборы), на них могут ссылаться
  evidence-пути канона.

**Производные индексы** (никогда не правятся руками, пересобираются за секунды из канона):

| Служба | Порт | Роль |
|---|---|---|
| SurrealDB | 8123 | основной «спроси что угодно»: морфологический RU+EN BM25 + семантический kNN (Ollama `embeddinggemma:300m`, 768d), SurrealQL |
| Neo4j CE | 7687 bolt / 7474 http | структурные обходы: соседи, SOLVES-цепочки, DEPLOYED_ON-карты, cycles; полный Cypher, для агентов — read-only |
| Ollama | 11434 | эмбеддинги `embeddinggemma:300m` (768d) для векторной ноги поиска |
| UI-сервер | 8321 | веб-интерфейс для человека + read-only JSON-API |
| kb-mcp | — (stdio) | read-only MCP-коннектор для агентов: пять инструментов `kb_*` (см. §5) |

Все службы слушают только 127.0.0.1. Схема графа — `ONTOLOGY.md`, решения по стеку —
`ADR-001-stack.md`.

Роль сплита (ADR-001): **Surreal** — морфологический RU/EN BM25 + kNN; **Neo4j** — обходы/структурные
запросы (агентам через `ask.py neo` или `kb_neo`, read-only). Оба — производные от канона.

## 2. Запуск и остановка

### Запуск — весь стек одной командой (из любого каталога)

```
powershell -NoProfile -ExecutionPolicy Bypass -File "<repo-root>\tools\start-all.ps1"
```

- Скрипт идемпотентен (уже поднятое помечает `[skip]`); поднимает SurrealDB → Neo4j (до 2 минут) → Ollama → UI
  и открывает окно интерфейса. Если SurrealDB потеряла namespace `kb` — автоматически пересобирает её из канона.
- У агентов stdin перенаправлен — скрипт отрабатывает и завершается сам, ничего не останавливая.
- При интерактивном запуске (ярлык/живой терминал) консоль становится панелью управления: `stop` — остановить
  весь стек и выгрузить из памяти; `status` — службы и порты; Ctrl+C — то же, что `stop`. Закрытие окна
  крестиком службы НЕ останавливает — они продолжают работать в фоне (агенты продолжают обращаться к базе).
- Косметика: русский текст в выводе ps1-скриптов под Git Bash может отображаться как `?` — коды выхода и
  статусы при этом корректны.

По компонентам (точечно, из `<repo-root>`):

```
powershell -File tools\surreal.ps1 start
powershell -File tools\neo4j.ps1 start        # нужен JDK 21 в C:\Program Files\Eclipse Adoptium
powershell -File ui\ui.ps1 start
powershell -File tools\ollama.ps1 start       # редко нужен: tray-приложение Ollama само держит serve :11434
```

**Linux/WSL:** те же команды через bash-скрипты: `tools/start-all.sh [--headless|--agent]`,
`tools/stop-all.sh`, `tools/surreal.sh|neo4j.sh|ollama.sh start|stop|status`, `ui/ui.sh`;
контракты (включая headless-JSON и коды выходов) идентичны ps1.

**Готовность стека:** порты 8123/7687/7474/11434/8321 слушаются; `ollama list` содержит
`embeddinggemma:300m`; `GET http://127.0.0.1:8321/api/stats` возвращает ненулевые счётчики.
Актуальные количества узлов/рёбер НЕ запоминать и не хардкодить — проверяй через `kb_stats` / `ask.py stats`.

### Запуск для агентов (headless / agent mode)

```
powershell -NoProfile -ExecutionPolicy Bypass -File "<repo-root>\tools\start-all.ps1" -Headless
```

Алиас: `-Agent`. Поднимает только SurrealDB + Neo4j + Ollama (с автопересборкой при пустом `kb` — теперь
после подъёма всех трёх зависимостей); UI-сервер, браузер и интерактивная консоль НЕ стартуют.
Последняя строка stdout — машиночитаемый JSON (пример реального запуска 2026-12-01):

```json
{"mode":"headless","ok":true,"surreal":true,"neo4j":true,"ollama":true,"model":"embeddinggemma:300m","model_available":true,"ns_kb":"populated","rebuild_ok":null,"ports":{"8123":true,"7687":true,"7474":true,"11434":true},"ts":"2026-12-01T23:23:12"}
```

- Код выхода: `0` при `ok:true`, `1` — если хоть одна из трёх служб не поднялась. Стек после запуска
  остаётся работать (это и есть цель): агент сразу работает через `kb_*` / `ask.py`.
- Поля: `ns_kb` = `populated` | `rebuilt` | `empty_after_rebuild`; `rebuild_ok` = `null` (пересборка не
  нужна) | `true` | `false`; `ports` — фактическая достижимость четырёх сервисных портов.
- Проверка готовности: MCP `kb_stats()` (`health: {surreal: ok, neo4j: ok}`) или
  `uv run python ask.py stats` (из `loader/`).
- Остановка после headless-запуска: `powershell -File ui\ui.ps1 stop` — без запущенного UI печатает
  `nothing to stop`, exit 0 (толерантно); затем постатейно `tools\neo4j.ps1 stop`, `tools\surreal.ps1 stop`
  (Ollama обычно остаётся tray-приложению).
- Сценарий агента: поднять стек `-Headless` → `kb_stats` → `kb_search`/`kb_node`/`kb_neighbors`/`kb_neo`
  (или эквиваленты `ask.py`).

### Остановка

- В консоли запущенного `start-all.ps1`: `stop` (или Ctrl+C) — остановит весь стек в порядке
  UI → Neo4j → SurrealDB → Ollama. Крестик стек НЕ останавливает.
- По компонентам, из `<repo-root>`:

```
powershell -File ui\ui.ps1 stop
powershell -File tools\neo4j.ps1 stop
powershell -File tools\surreal.ps1 stop
powershell -File tools\ollama.ps1 stop        # гасит и serve, и tray-приложение Ollama
```

- Повторный `stop` по уже остановленной службе печатает безобидное информационное сообщение (не ошибка).
- Neo4j останавливается жёстким завершением JVM — следующий холодный старт ~9 с, это норма, данные целы.
- Tray Ollama стоит в автозапуске Windows: при следующем входе в систему поднимется снова; поднять в текущем
  сеансе — `tools\ollama.ps1 start`.

**Пароли:** `runtime/surreal.pass`, `runtime/neo4j.pass` — читать в рантайме при необходимости,
НИКОГДА не печатать в выводы/логи/отчёты.

## 3. Поиск данных

### 3.1 CLI `loader/ask.py` (пароль Surreal подхватывается из `runtime/surreal.pass` сам, env не нужен)

```
cd <repo-root>\loader
powershell -NoProfile -ExecutionPolicy Bypass -File ..\tools\start-all.ps1 -Headless   # стек не поднят? поднять без UI/браузера (exit 0/1, JSON-итог)
uv run python ask.py search "заявка"               # гибрид BM25+вектор, топ-12 с id
uv run python ask.py node pat:demo-hwid-guard
uv run python ask.py neighbors proj:aurora-notes   # все рёбра ин/аут через все типы
uv run python ask.py stats
uv run python ask.py sql "SELECT * FROM pattern WHERE search_txt @@ 'привязка'"   # сырой SurrealQL
uv run python ask.py neo "MATCH (a)-[r:SOLVES]->(b) RETURN a.id AS src, b.id AS dst ORDER BY src, dst LIMIT 10"   # read-only Cypher
```

- `neo` — только чтение: мутационные слова инструмент запрещает (блок-лист с нормализацией регистра/пробелов).
- Прямой полнотекстовый поиск по узлам: Surreal `SELECT * FROM pattern WHERE search_txt @@ '<текст>'` /
  Neo4j `CALL db.index.fulltext.queryNodes('pattern_ftx','<текст>') YIELD node,score ...`.

### 3.2 kb-mcp (MCP-инструменты `kb_*`, read-only)

| Инструмент | Контракт |
|---|---|
| `kb_search(text, limit=12)` | гибрид BM25+вектор; при 0 попаданий BM25 — CONTAINS-fallback; возвращает `{results:[{id,label,name,score,snippet}], contains_used, warnings}` |
| `kb_node(id)` | полная запись узла (без embedding): key/labels/props/evidence[]/confidence; ошибки `not_found` / `invalid_id` |
| `kb_neighbors(id)` | `{id, out:{type:[ids]}, in:{type:[ids]}}` — направления классифицируются на сервере |
| `kb_stats()` | `{labels, confidence, edge_types, health:{surreal,neo4j}}` из живых сторов |
| `kb_neo(cypher)` | read-only guard + выполнение; `{rows}` или `{error: read_only / store_unavailable / query_error}` |

Примеры вызовов (по одному на инструмент):

```
kb_search     {"text": "привязка лицензии", "limit": 5}
kb_node       {"id": "pat:demo-hwid-guard"}
kb_neighbors  {"id": "proj:aurora-notes"}
kb_stats      {}
kb_neo        {"cypher": "MATCH (a)-[r:SOLVES]->(b) RETURN a.id AS src, b.id AS dst ORDER BY src, dst LIMIT 10"}
```

- Свежесть: кэша нет — после rebuild данные видны без перезапуска сессии.
- `kb_sql` НЕ реализован (raw SurrealQL доступен через `ask.py sql`). При недоступности стора:
  `{"error":"store_unavailable", "hint":"tools/start-all.ps1 start"}` — подними стек (§2) и повтори запрос.

### 3.3 Что выбрать

- **kb-mcp** (если зарегистрирован в конфиге MCP-клиента, §5) — дефолт для агента: структурный
  JSON-контракт, гарантированный read-only guard, не нужны shell/uv/каталог `loader`.
- **ask.py** — универсальный путь из шелла; обязателен, когда нужен `sql` (SurrealQL — в MCP отсутствует)
  или MCP ещё не зарегистрирован.
- **JSON-API UI** — read-only HTTP без паролей, из любого HTTP-клиента:
  `GET http://127.0.0.1:8321/api/search?q=привязка` (топ-15),
  `/api/node?id=proj:aurora-notes`, `/api/neighbors?id=proj:aurora-notes&depth=1` (depth 1..2), `/api/graph`, `/api/stats`.

### 3.4 Особенности RU-поиска (критично для вердикта «найдено/не найдено»)

- BM25 морфологический (RU+EN): обычные словоформы матчатся через стемминг.
- Жёсткие формы (класс «заявка») могут не попасть в BM25-ногу — тогда срабатывает CONTAINS-fallback;
  в `kb_search` это видно по флагу `contains_used`, в `/api/search` по `contains_fallback`.
- Контракт потребителя (проверено 2026-10-28): результаты считать релевантными ТОЛЬКО при выключенном
  fallback (ft > 0); бессмысленный запрос возвращает список fallback-строк с `ft=0.0`.
  «Нашлись строки» ≠ «найдено».
- `neighbors` возвращает и входящие, и исходящие рёбра (в `kb_neighbors` — раздельно out/in по типам).

## 4. Корректное внесение данных

**Единственный разрешённый для агентов путь:**

1. Collector output → `inbox/<name>/graph/` — файлы `nodes.jsonl` и `edges.jsonl` по схеме `ONTOLOGY.md`.
2. Из корня `<repo-root>`: `loader\.venv\Scripts\python.exe tools\merge_inbox.py`
   (инкрементный merge в канон; канон не затирается, резервная копия — в `runtime\merge-backup\`,
   отчёт — `graph/MERGE-REPORT.md`).
3. Контроль валидатора: `loader\.venv\Scripts\python.exe loader\validate.py` → `problems=0`.
   Валидатор — обязательный гейт: блокирует дубли id, ссылки в никуда, секрет-подобные строки.
4. Пересборка сторов — из каталога `loader`: `.venv\Scripts\python.exe rebuild_all.py [--skip-embed]`
   (полный конвейер: merge inbox → validate → surreal → embed → neo4j; требует поднятых Surreal+Neo4j).
   Флаг `--skip-embed` — когда эмбеддинги Ollama трогать нельзя (например, параллельная загрузка):
   новые узлы останутся без векторов, полнотекстовый поиск не затрагивается.
5. Проверка извлекаемости: `kb_stats` / `ask.py stats` / `GET /api/stats` — счётчики выросли;
   `kb_node("<новый id>")` возвращает узел с evidence.

**Дефекты инструмента (не наступать):**

- `tools/merge_inbox.py` и `loader/rebuild_all.py` НЕ разбирают аргументы командной строки: вызов с
  `--help` НЕОБРАТИМО исполняет слияние всех pending инбоксов с каноном. Этим скриптам флаги не передавать
  (кроме документированного `--skip-embed` у `rebuild_all.py`).
- Системный python не содержит драйвера `neo4j` и рвёт пересборку на шаге `load_neo4j` — использовать
  ТОЛЬКО `loader\.venv\Scripts\python.exe` (или `uv run python` из каталога `loader`).
- Merge забирает СРАЗУ ВСЕ pending инбоксы (итерирует `inbox/*/graph/*.jsonl`) — счётчик канона растёт
  сильнее вклада одной загрузки; это норма. Слияние идемпотентно, канон не уменьшается.

**Схема записи (ONTOLOGY.md + `loader/validate.py`):**

- `id` — snake_case с kind-префиксом из набора `proj|srv|comp|tech|pat|dos|find|asset|rb|domain`
  (примеры: `proj:demo-app`, `pat:demo-hwid-guard`, `find:demo-finding-1`, `comp:demo-app/license-server`).
- Label узла — один из 9: `Project, Server, Component, Tech, Pattern, Dossier, Finding, Asset, Runbook`
  (ключевые свойства каждого — таблица в ONTOLOGY.md).
- Тип ребра — один из 12: `HAS_COMPONENT, USES, DEPLOYED_ON, IMPLEMENTED_BY, DOCUMENTED_IN, DISCOVERED_IN,
  SOLVES, PROTECTED_BY, DEPENDS_ON, RELATED_TO, SUPERSEDES, PART_OF`.
- `evidence: [{src, note}]` ОБЯЗАТЕЛЕН при confidence `verified`/`documented` (`src` — путь к файлу проекта
  или сервера, опционально секция/строка). Нет доказательства — нет узла. Для `inferred` evidence не требуется.
- `confidence`: `verified` (собрано из кода/документов проекта напрямую) | `documented` (из документации
  проекта) | `inferred` (выведено, требует проверки).
- Секреты в граф не заносятся НИКОГДА — валидатор сканирует deny-list + эвристики, любое совпадение = FAIL.
- Досье: файл в `dossiers/<область>/`, затем узел `dos:<id>` + рёбра `PART_OF` / `DOCUMENTED_IN`.
- Правка канон-файлов руками — осознанное исключение; стандартный путь — inbox → merge → validate →
  rebuild. Спорные случаи — обсуждать с сопровождающим репозитория.

## 5. kb-mcp коннектор

- **Что это:** `loader/kb_mcp.py` — read-only MCP-сервер поверх FastMCP (stdio, pin `mcp>=1.30.0,<2`),
  оборачивает поверхность запросов `ask.py`. Ровно пять инструментов: `kb_search, kb_node, kb_neighbors,
  kb_stats, kb_neo`. Мутационных инструментов нет.
- **Регистрация** (разово, вручную — действие администратора машины): в конфиге MCP-клиента → `mcp.servers`
  добавить (пути — из вашего окружения):

```json
"kb": {
  "command": "<repo-root>\\loader\\.venv\\Scripts\\python.exe",
  "args": ["<repo-root>\\loader\\kb_mcp.py"]
}
```

  После правки конфига нужен **перезапуск MCP-клиента**, чтобы инструменты появились. Env-блок не нужен:
  pass-файлы читаются в рантайме, `SURREAL_URL`/`NEO4J_URI` по умолчанию loopback. stdio = spawn на клиента,
  без демона.
- **Read-only гарантия:** `kb_neo` фильтрует мутации до любого соединения (word-boundary блок-лист с
  нормализацией: `SET` через перенос строки/таб/регистр не проходит; CALL-записи вида `db.createLabel`,
  `apoc.create.*`, `apoc.merge.*` блокируются; read-процедуры и литералы с «write-словами» остаются
  разрешены). Проверено 13 вариантами мутаций over-the-wire → `{error:read_only}`.
  Оговорка: guard — блок-лист, не allow-list; экзотические write-процедуры вне namespaces `db`/`apoc`
  теоретически могут пройти — но стор производный и пересобирается из канона, а мутация Neo4j агентами
  запрещена табу (§6).
- **Тесты/проверки:** `loader/tests/test_kb_mcp.py` (из `loader/`: `uv run pytest tests/ -q` — живой
  контракт-сьют, требует поднятый стек).

## 6. Табу (критичные правила)

- Правки исходных проектов/серверов — только чтение; удалению/перемещению файлов в проектах — нет.
- Секреты (пароли, токены, дампы утечек) — никогда в граф/файлы/логи; только `<redacted: путь>`.
- Ручные правки в базах — нет (пересборка всё затрёт; канон вечный).
- Neo4j/`ask.py neo` — не мутировать; прямое `neo4j`-соединение с записью агентам запрещено.

Дополнительно:

- Пароли из `runtime/*.pass` — не светить в выводах/логах/отчётах (читать в рантайме).
- Neo4j Browser: http://127.0.0.1:7474/browser/ (человек, пароль `runtime/neo4j.pass`). Bloom НЕ
  использовать — лицензия только Aura/коммерческий.
- Порт 8123 в браузере открывать бесполезно — там API (корень редиректит на surrealdb.com).
- Коммитить/пушить только по явному разрешению сопровождающего репозитория.

## 7. Указатели

| Что | Где |
|---|---|
| Схема графа (labels, рёбра, evidence/confidence) | `<repo-root>\ONTOLOGY.md` |
| Стек-решения (почему SurrealDB + Neo4j, версии, ops-находки) | `<repo-root>\ADR-001-stack.md` |
| Быстрый старт и agent mode | `<repo-root>\README.md` |

Спорные и выходящие за скилл случаи (правка канона руками, коммиты, правки конфигов, миграция mcp 2.x,
смена embed-модели) — эскалировать сопровождающему проекта.
