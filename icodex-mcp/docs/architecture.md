# Архитектура `icodex-mcp`

Документ описывает внутреннее устройство локального MCP-сервера `icodex --mcp-server`, принятые архитектурные решения и способы устранения ключевых технических блокеров.

## Структура каталога

```text
icodex-mcp/
├── README.md                    # Инструкция по локальному запуску и настройке
├── docs/                        # Документация реализованной функциональности
│   ├── architecture.md          # Этот документ
│   ├── tools.md                 # Справочник всех 12 MCP-инструментов
│   └── security-and-transports.md # Безопасность, песочница, stdio и HTTP
├── mcp.sh                       # Bash-обёртка запуска (FD-3 изоляция, PII/Langfuse, trap)
├── server.py                    # CLI-точка входа Python 3.10+ stdlib (asyncio)
├── version.py                   # Версия сервера
├── protocol.py                  # JSON-RPC 2.0 / MCP-диспетчер, прогресс, отмена
├── transport_stdio.py           # Stdio-транспорт с защитой от oversized-строк
├── transport_http.py            # Loopback-only Streamable HTTP (SSE, chunked, batch)
├── app_server_client.py         # Пул мультиплексированных процессов codex app-server
├── tools.py                     # Реализация и плоские схемы всех 12 инструментов
├── homes.py                     # Подготовка изолированных CODEX_HOME, iwiki, search и router.toml
├── jobs.py                      # Реестр джобов, авто-промоушен по таймауту, отмена
├── security.py                  # Валидация sandbox, allowed_roots, depth, HTTP Origin/Host
└── toml_lite.py                 # Минимальный TOML-парсер на Python 3.10 (без tomllib)
```

## Выбор движка: пул `codex app-server` + fallback `codex exec`

В `codex-cli 0.175+` отсутствует встроенная команда `codex mcp-server`, поэтому `icodex-mcp` реализует собственный слой управления поверх двух бэкендов:

1. **Основной бэкенд (`backend="app-server"`, по умолчанию):**
   - Пул `AppServerPool` (`icodex-mcp/app_server_client.py`) запускает один долгоживущий процесс `codex app-server --stdio` на каждую уникальную пару `(codex_home, openai_base_url)` и выгружает простаивающие процессы по `--idle-ttl` (600 с).
   - Один процесс мультиплексирует параллельные запросы (проверено детерминированными пробами), сохраняет ~0 мс тёплого старта (~230 мс холодного) и принимает per-thread параметры `model`, `effort`, `modelProvider`, inline `config.model_providers` из `router.toml`, `config.mcp_servers.<id>.enabled = false` и per-thread политики одобрения MCP-инструментов (`default_tools_approval_mode`, `tools.<name>.approval_mode`) для `iwiki` (с учётом `sandbox`) и `framework-search`, не ослабляя глобальный `approvalPolicy="never"`.
   - Обеспечивает нативный `model/list`, `command/exec`, `review/start`, `thread/resume`, `thread/fork`, `thread/delete`, `turn/steer`, `turn/interrupt`, мультимодальный `turn/start.input` (`localImage`/`image`), разделение `commentary` и чистого `final_text` (+ `structured_output` при `output_schema`), и автоматическое пересоздание воркера при аварийном завершении процесса.
   - Предотвращает гонки на одном треде: попытка запустить второй параллельный turn на активном `thread_id` отклоняется fail-closed с `thread_busy`, а устаревшие `_early_events` очищаются перед новым запуском.
   - При отмене (`asyncio.CancelledError`) гарантированно завершает запущенный дочерний процесс и очищает ожидающие `Future` (перехват `BaseException`).

2. **Опциональный fallback (`backend="exec"`):**
   - Использует одноразовый `codex exec --json` для сценариев, где нужен прямой CLI-вывод.
   - Перед пользовательским `prompt` обязательно вставляется разделитель `--` (защита от инъекции CLI-флагов и подкоманд вроде `--dangerously-bypass-approvals-and-sandbox` или `review`), и корректно пробрасываются `writable_roots`, `network_access`, `developer_instructions` и `disable_nested_mcp`.

3. **Wrapper-оркестрация (`icodex_run_task`, `icodex_orchestrate`):**
   - Запускает `lib/profile/runner.py` (эквивалент `icodex --run-task <topic> <task-id>` и `icodex --orchestrate <topic>`) в изолированном проектном MCP-доме под управлением `JobManager`, с опциональными переопределениями `model`/`reasoning_effort`/`router_preset` и отменой всей группы процессов (`SIGTERM` -> `SIGKILL`).

## Изоляция `stdout` (FD 3) и фоновых хелперов

В `icodex.sh` при обнаружении `--mcp-server` до любых проверок и логов выполняется:

```bash
exec 3>&1 1>&2
```

- Весь вывод Bash-инициализации (логи, проверки прокси/CA/бинаря) уходит строго в `stderr`.
- Фоновые помощники (`proxy_ensure` / `stunnel` и `start_pii_proxy_server`) запускаются с закрытым дескриптором `3>&-`, чтобы они не могли удержать или загрязнить MCP-канал.
- `icodex-mcp/mcp.sh` отдаёт FD 3 исключительно процессу `python3 icodex-mcp/server.py` (`>&3 3>&-`).
- Для каждого экземпляра MCP-сервера создаётся приватная временная директория `ICODEX_MCP_RUNTIME_DIR` (удаляется по `EXIT`/`INT`/`TERM`), куда изолируются `ICODEX_PII_PROXY_PID_DIR`, `ICODEX_PII_PROXY_PID_FILE`, `ICODEX_PII_PROXY_LOG_DIR` и файлы Langfuse capture — несколько харнесов могут работать параллельно без конфликтов.

## Изоляция `CODEX_HOME` и профили контекста (`minimal` / `project`)

Эмпирические проверки на `codex-cli 0.175+` выявили два критичных инварианта, которые учтены в `icodex-mcp/homes.py`:

1. **`CODEX_HOME` никогда не размещается в `/tmp`:** при `CODEX_HOME` под `/tmp` Linux `bwrap` падает на любой песочной команде с `bwrap: execvp codex-linux-sandbox: No such file or directory`. Все MCP-дома живут в `$ICODEX_HOMES_DIR/_mcp/`, а попытка разместить дом в `/tmp` отклоняется fail-closed.
2. **Общий интерактивный `$CODEX_HOME` не переиспользуется напрямую:** в нём всегда загружается 54 KB `AGENTS.md` (даже с `project_doc_max_bytes=0`), подключены `prompt.rules` (конфликтующие с `approvalPolicy="never"`) и хуки, а `ensure_iwiki_binding` создаёт неотслеживаемый `.iwiki.toml` в целевом `cwd`.

Поэтому реализованы два профиля:

- **`minimal` (по умолчанию):** `$ICODEX_HOMES_DIR/_mcp/minimal/`.
  - Симлинки только на `auth.json` и `rules -> .codex-isolated/rules-no-prompt`.
  - Минимальный `config.toml` с `apps = false`, `multi_agent = false`.
  - Отсутствуют 54 KB `AGENTS.md`, `hooks/`, плагины, скиллы и вложенные MCP-серверы (`--disable hooks --disable apps --disable plugins --disable multi_agent`).
- **`project` (opt-in через `context_profile="project"` или `--default-context project`):** `$ICODEX_HOMES_DIR/_mcp/project/<name>-<hash>/`.
  - Сериализован файловой блокировкой `fcntl.flock` (без гонок с живыми интерактивными сессиями `icodex`).
  - Синхронизирует `config.toml` из шаблона (сохраняя `[projects.*]` trust), подключает скиллы, плагины и проектный `AGENTS.md` с вырезанными секциями `caveman`.
  - Подключает `rules -> rules-no-prompt`, при наличии `ICODEX_IWIKI_*` регистрирует `[mcp_servers.iwiki-remote]` и/или `[mcp_servers.iwiki-local]` с `IWIKI_PROJECT_DIR=<project_root>`, и по умолчанию отключает вложенные MCP-серверы (`disable_nested_mcp=true`, с возможностью явно включить только `iwiki` через `enable_iwiki=true`).
  - **Никогда не создаёт `.iwiki.toml`** в целевом рабочем каталоге `cwd` (симлинкует только уже существующий `<project_root>/.iwiki.toml`).

## Гибридная модель выполнения долгих задач

Задачи с высоким уровнем размышления (`high`, `xhigh`, `max`), крупные ревью и `--orchestrate` могут выполняться дольше RPC-таймаута харнеса (обычно 60–300 с). `JobManager` (`icodex-mcp/jobs.py`) решает это без разрыва выполнения:

1. При вызове `icodex_run`, `icodex_review`, `icodex_run_task` или `icodex_orchestrate` запускается фоновая задача в `JobManager`.
2. Если `async_mode=false` (по умолчанию), сервер ждёт завершения до `timeout_seconds` (по умолчанию `120` с), попутно отправляя клиенту упорядоченные уведомления `notifications/progress` (если клиент передал `_meta.progressToken`).
3. Если задача успела завершиться — возвращается финальный ответ синхронно.
4. Если `timeout_seconds` истёк (или сразу задано `async_mode=true`) — задача **не убивается**; возвращается `status: "running"`, `job_id`, `thread_id` и накопленный `partial_text`.
5. Дальше клиент управляет выполнением через `icodex_job_status`, `icodex_job_wait` (также со стримингом прогресса), корректирует активный App Server turn через `icodex_job_steer` (`turn/steer`) без его отмены или прерывает через `icodex_job_cancel` / MCP `notifications/cancelled` (`turn/interrupt` в `app-server` или завершение группы процессов для CLI-подпроцессов).

## Совместимость с Python 3.10

Системный `/usr/bin/python3` на целевых Linux-хостах (Ubuntu 22.04) имеет версию 3.10.12 и не содержит модуль `tomllib` (появился в 3.11). Вместо внешней зависимости реализован `icodex-mcp/toml_lite.py`, покрывающий формат `.codex-isolated/router.toml` и `config.toml`; отсутствие импорта `tomllib` проверяется автоматическим тестом в `tests/test_mcp_protocol.py`.
