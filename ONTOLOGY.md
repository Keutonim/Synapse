# Онтология графа знаний (v1)

Источник истины — git-версионируемые файлы `graph/nodes/*.jsonl` и `graph/edges/*.jsonl`
(опционально — досье в `dossiers/`, которые вы создаёте сами). Neo4j — производный индекс
(загружается детерминированным лоадером, без LLM-извлечения — точность важнее магии).

Каждая производная запись (документ SurrealDB, связь SurrealDB, узел и связь Neo4j) несёт
провенанс: `src_file`, `src_line`, `content_hash`, `src_line_id`. Эти поля пишут лоадеры;
в каноне их нет, и руками их не правят.

## Правила качества (обязательны для всех узлов/рёбер)

1. **Evidence**: каждый узел/ребро имеет `evidence: [{src, note}]`, где `src` — путь к файлу
   (локальный проект или сервер) и опционально секция/строка. Нет доказательства — нет узла.
   У правила есть машинный «брат»: производные записи хранят `src_line_id` и `content_hash`
   (sha256 канонического JSON записи канона, `sha256-canonjson-v1`), поэтому любую строку
   хранилища можно сверить с конкретной строкой канона. `src_line` — локатор текущей ревизии,
   для сравнения он не используется.
2. **Секреты в граф не заносятся никогда.** Пароли, токены, ключи, содержимое .env — только
   указатели вида «credentials: в локальном secret store / vault». Значения не цитировать даже
   частично. Это правило распространяется и на поля провенанса: они содержат только
   идентификаторы, хэши, относительные пути и числа — текста полезной нагрузки канона в них нет.
3. **confidence**: `verified` (собрано из кода/документов проекта напрямую) | `documented`
   (из документации проекта) | `inferred` (выведено, требует проверки).
4. **Read-only**: ничего не менять в исходных проектах/серверах; все пути — source pointers.
5. **Имена**: snake_case id с пространством имён домена: `proj:demo-app`, `pat:demo-hwid-guard`,
   `tech:neo4j`, `srv:demo-host`, `find:demo-finding-1`, `comp:demo-app/license-server`.

## Labels (узлы)

| Label | Назначение | Ключевые свойства |
|---|---|---|
| `Project` | Проект/система | name, path/local, status(active/legacy), stack, summary |
| `Server` | Хостинг/машина | host, access, role(shared/prod), os, projects |
| `Component` | Подсистема проекта | name, purpose, tech, entrypoints |
| `Tech` | Технология/инструмент | name, category(language/framework/db/service/tool/model), version |
| `Pattern` | Повторяемое решение (ядро базы) | name, kind(backend/frontend/security/seo/ai/automation/ux), problem, solution, steps, caveats |
| `Dossier` | MD-документ с полным разбором | path, topic, project |
| `Finding` | Результат ресёрча/пентеста | title, class, severity, technique, status |
| `Asset` | Внешний актив (сайт, домен, бот, таблица) | name, kind(site/domain/tgbot/sheet), url |
| `Runbook` | Пошаговая процедура | name, trigger, steps, risks |

## Relationships (рёбра)

| Тип | Семантика |
|---|---|
| `HAS_COMPONENT` | Project → Component |
| `USES` | Project/Component → Tech; Pattern → Tech (реализация) |
| `DEPLOYED_ON` | Project/Asset → Server |
| `IMPLEMENTED_BY` | Pattern → Project/Component (где реализовано в бою) |
| `DOCUMENTED_IN` | всё → Dossier |
| `DISCOVERED_IN` | Finding → Project/Asset |
| `SOLVES` | Pattern → Pattern (проблемный паттерн), `PROTECTED_BY` (Component → security-Pattern) |
| `DEPENDS_ON` | Component/Project → Component/Project |
| `RELATED_TO` | любое ↔ любое (слабая связь, reason в props) |
| `SUPERSEDES` | Pattern → Pattern (устаревание, напр. demo-site → m.demo-site) |
| `PART_OF` | Dossier → Project |

Таблицы меток и типов связей не изменились. Связи в производных хранилищах, как и узлы, несут
четыре поля провенанса (`src_file`, `src_line`, `content_hash`, `src_line_id`).

## Примеры Pattern-кластеров (как организовать базу)

- **licensing**: генерация ключей, лицензионная защита, trial-лимиты, учёт токенов,
  email-авторизация/сессии, деплой-панель.
- **browser-automation**: работа с браузерами, капчи (анти-детект, флаги), CDP/Playwright, прогрев.
- **backend**: API-inventory, кэши, очереди, парсинг, подписки/счётчики.
- **security**: приватность/согласия, поддержка-агент, логирование, surface reduction.
- **seo**: микроразметка, метатеги, alt, sitemap/robots.
- **ai-readiness**: llms.txt, markdown-роуты, AI-crawler friendly.
- **leads**: брошенная заявка (алгоритм), popup-форма через 20с.
- **security-research**: методологии bug bounty, фаззинг, SSRF/байпассы, рекогносцировка.
- **local-ai**: ollama, локальный дообучение, прокси, эмбеддинги.
- **messaging-data**: tg-боты, google sheets интеграции.
