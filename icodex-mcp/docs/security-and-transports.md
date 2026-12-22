# Безопасность и транспорты `icodex-mcp`

## Модель безопасности (Fail-Closed)

Сервер спроектирован для неинтерактивного (headless) запуска из любых локальных агентных харнесов, где нельзя зависать на ручных запросах подтверждения и нельзя допускать скрытой эскалации прав.

### 1. Политика песочницы и потолок прав
- По умолчанию каждый вызов работает с `sandbox="read-only"` и `approvalPolicy="never"`.
- Сервер принудительно ограничивает запрашиваемый `sandbox` потолком `--max-sandbox` (по умолчанию `workspace-write`). Для разрешения `danger-full-access` пользователь обязан явно запустить сервер с `--max-sandbox danger-full-access`.
- Все MCP-дома (`CODEX_HOME`) размещаются под `$ICODEX_HOMES_DIR/_mcp/` (никогда в `/tmp`), что гарантирует реальную работу Linux `bwrap`-изоляции (проверено живым тестом `tests/test_mcp_live_smoke.sh`: запись в `read-only` блокируется ядром с `Read-only file system`, запись в `workspace-write` работает).

### 2. Ограничение директорий (`--allowed-root`)
- При передаче `--allowed-root <path>` (или `ICODEX_MCP_ALLOWED_ROOTS`) сервер проверяет каждый `cwd`, каждый элемент `writable_roots` и каждый локальный путь в `images` через строгое разрешение симлинков (`Path.resolve(strict=True)` для `cwd` и `images`).
- Попытка выйти за разрешённые корни (включая symlink-escape или `..`) отклоняется до запуска любого процесса с кодом `cwd_outside_allowed_roots` / `writable_root_outside_allowed_roots` / `image_outside_allowed_roots`; небезопасные URL-схемы (`file://`, `ftp://`) в `images` отклоняются с `invalid_image`.

### 3. Защита от вложенной рекурсии и подмены окружения
- Сервер отслеживает переменную `ICODEX_MCP_DEPTH` (увеличивает на `+1` в окружении дочерних воркеров) и отказывает при `current_depth >= max_depth` (по умолчанию `2`).
- В `icodex_exec_command.env` заблокировано переопределение зарезервированных ключей `ICODEX_MCP_DEPTH`, `ICODEX_MCP_MAX_DEPTH` и `CODEX_HOME`.
- В `backend="exec"` пользовательский `prompt` всегда отделяется от опций через `--`, исключая инъекцию флагов CLI.
- В числовых параметрах (`timeout_ms`, `output_bytes_cap`, `limit`) строго отклоняются `bool` (`True`/`False`) и отрицательные значения.

### 4. Fail-Closed обработка `ServerRequest`
Если `codex app-server` в headless-режиме неожиданно присылает запрос подтверждения или интерактивного ввода, `AppServerProcess` немедленно отвечает валидным по JSON-схеме Codex отказом (не зависает и не возвращает `-32601`):
- `item/commandExecution/requestApproval`, `item/fileChange/requestApproval` -> `{"decision": "decline"}`
- `applyPatchApproval`, `execCommandApproval` -> `{"decision": {"denied": {"rejection": "..."}}}` (с атрибуцией и по `threadId`, и по `conversationId`)
- `item/permissions/requestApproval` -> `{"permissions": {}, "scope": "turn"}`
- `mcpServer/elicitation/request` -> `{"action": "decline"}`
- `item/tool/requestUserInput` -> `{"answers": {}}`
- `item/tool/call` -> `{"contentItems": [], "success": false}`
- `account/chatgptAuthTokens/refresh` -> ошибка `-32601` (без несанкционированного обновления токенов).

### 5. Защита секретов, политика веб-поиска и одобрение MCP-инструментов (`codex-cli 0.176+`)
- `icodex_list_models` и `icodex_status` никогда не возвращают значения API-ключей, токенов роутера, `iwiki` или `framework-search` — только булевы флаги готовности и имена отсутствующих переменных `missing_env_keys`.
- Секреты `ICODEX_IWIKI_*` и `ICODEX_SEARCH_API_ENV_KEY` (`FRAMEWORK_WEBSEARCH_TOKEN`) пробрасываются дочерним процессам строго через переменные окружения (`env_vars`), никогда не записываются в `config.toml` и маскируются в диагностике.
- В режиме `search_mode="framework"` конечная точка `ICODEX_SEARCH_API_URL` строго валидируется (`https://<host>/v1/websearch` без userinfo/query/fragment), inline-серверу `[mcp_servers.framework-search]` назначается `default_tools_approval_mode="approve"` для headless-работы, а конфликтующие настройки `framework-search` или `web_search` отклоняются fail-closed.
- Для явно включённых серверов `iwiki` (`enable_iwiki=true` или `disable_nested_mcp=false`) политики одобрения инструментов передаются строго на уровне треда/вызова без ослабления `approvalPolicy="never"` и без изменения fail-closed отклонения shell/file/patch/elicitation `ServerRequest`:
  - `prepare_project_home` записывает безопасный read-only baseline (`default_tools_approval_mode="auto"`, allowlist read-only + `wiki_bind`, гранты в `"prompt"`) в управляемый блок `config.toml`, поэтому headless `icodex_run_task` / `icodex_orchestrate` также читают `iwiki` без ошибок одобрения.
  - `sandbox="read-only"`: `default_tools_approval_mode="auto"` + явный allowlist read-only инструментов и `wiki_bind` (`approval_mode="approve"`), любые нестандартные per-tool записи из `config.toml` вне allowlist принудительно зажимаются в `"prompt"`, а мутации и неизвестные инструменты без `readOnlyHint=true` отклоняются Codex.
  - `sandbox="workspace-write"` / `"danger-full-access"`: `default_tools_approval_mode="approve"`, но административные мутации грантов (`wiki_set_domain_grant`, `wiki_revoke_domain_grant`) принудительно остаются в `approval_mode="prompt"` (отклоняются в headless-режиме).
  - При `icodex_run` / `icodex_review` с `thread_id` и изменившимся `sandbox` / MCP-конфигом персистентный тред предварительно выгружается из памяти `codex app-server` через `thread/unsubscribe`, чтобы `thread/resume` применил новые `mcp_servers` правила; попытка сменить `sandbox`/MCP-конфиг на `ephemeral=true` треде отклоняется fail-closed (`ephemeral_thread_config_immutable`).

---

## Транспорты и протокол MCP

Поддерживается согласование версий MCP: `2025-11-25`, `2025-06-18`, `2025-03-26`, `2024-11-05` (при неизвестной версии клиента выполняется фолбэк на `2025-03-26`). Поддерживаются уведомления `notifications/progress` (включая периодический heartbeat), `notifications/message` (с фильтрацией по `logging/setLevel`) и опциональное диагностическое логирование протокола в `stderr` через `ICODEX_MCP_DEBUG_PROTOCOL=1` (только метаданные вызовов, без промптов/секретов и без записи в `stdout`).

### 1. `stdio` (по умолчанию)
- Формат: newline-delimited JSON-RPC 2.0 (одна JSON-строка на сообщение).
- FD-3 изоляция в `icodex.sh` и `icodex-mcp/mcp.sh` гарантирует 0 байт постороннего вывода на `stdout`.
- **Защита от oversized-строк:** при получении строки больше буфера `StdioTransport` аккуратно дочитывает и отбрасывает остаток строки, возвращает JSON-RPC ошибку `-32600` и продолжает обслуживать последующие запросы без падения сервера.
- **Корректное завершение и `BrokenPipeError`:** `SIGTERM`/`SIGINT` и обрыв `stdout` (`BrokenPipeError` при закрытии канала клиентом) немедленно пробуждают цикл чтения и отменяют активные задачи `self._tasks` (отличая завершение транспорта от клиентского `notifications/cancelled`), останавливают пул `app-server`, очищают `ICODEX_MCP_RUNTIME_DIR` и не оставляют зомби-процессов; при штатном EOF на `stdin` с открытым `stdout` активные задачи дочитывают и отправляют ответы.
- **Ограниченная блокировка `CODEX_HOME`:** синхронизация изолированных домов использует неблокирующую `fcntl.flock(LOCK_EX | LOCK_NB)` с таймаутом (по умолчанию 15 с, `ICODEX_MCP_HOME_LOCK_TIMEOUT`), возвращая `home_lock_timeout` вместо вечного зависания.

### 2. Loopback-only Streamable HTTP (`--transport http`)
- **Только loopback:** привязка разрешена только к `127.0.0.1`, `::1` или `localhost`; любой другой `--host` (например `0.0.0.0`) отклоняется на старте с кодом возврата `2`.
- **Защита от DNS rebinding и CSRF:**
  - Проверка заголовка `Host` (только loopback-хосты).
  - Проверка заголовка `Origin` (если передан браузером/клиентом — разрешены только loopback-источники или явно перечисленные в `--allowed-origin`).
- **Аутентификация:** обязательный заголовок `Authorization: Bearer <token>` со сравнением через `hmac.compare_digest` (если токен не передан, генерируется криптостойкий одноразовый токен через `secrets.token_urlsafe(32)`).
- **HTTP-ограничения и возможности:**
  - Максимальный размер тела запроса — **4 MiB** (иначе `413 Payload Too Large`); отрицательные `Content-Length` и некорректные/отрицательные размеры chunk отклоняются с `400 Bad Request`.
  - Поддержка `Transfer-Encoding: chunked` (включая chunk trailers), `Mcp-Session-Id` (`POST /mcp`, `DELETE /mcp`), JSON-RPC batch-массивов и SSE-потока прогресса (`Accept: text/event-stream`).
  - При выключении сервера все активные клиентские задачи аккуратно отменяются.
