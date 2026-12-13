# Справочник MCP-инструментов `icodex-mcp`

Сервер публикует **12 инструментов**. Все входные схемы (`inputSchema`) имеют плоский корневой объект `{"type": "object", "properties": ...}` без корневых `anyOf`, `oneOf` и `allOf` (инвариант проверяется тестом `test_all_tool_schemas_have_flat_root_object` для полной совместимости с Claude Code и другими строгими харнесами).

В протоколе `2025-06-18+` каждый инструмент возвращает и читаемый JSON в `content[0].text`, и структурированный объект в `structuredContent`.

## Сводная таблица

| Инструмент | Назначение | Поддержка async / `job_id` |
| --- | --- | --- |
| `icodex_run` | Запуск или продолжение LLM-задачи Codex (модель, `reasoning_effort`, роутер, `worktree`, `images`, `search_mode`, `enable_iwiki`, `output_schema`) | Да (гибрид) |
| `icodex_exec_command` | Прямой запуск команды в Linux `bwrap`-песочнице без LLM-токенов | Нет (прямой `timeout_ms`) |
| `icodex_review` | Код-ревью (`uncommittedChanges`, `baseBranch`, `commit`, `custom`) | Да (гибрид) |
| `icodex_run_task` | Запуск одной профильной задачи (`icodex --run-task <topic> <task-id>`) с опциональными переопределениями `model` / `reasoning_effort` / `router_preset` | Да (гибрид) |
| `icodex_orchestrate` | Оркестрация топика (`icodex --orchestrate <topic>`) с опциональными переопределениями `model` / `reasoning_effort` / `router_preset` | Да (гибрид) |
| `icodex_list_models` | Список живых моделей Codex (`supportedReasoningEfforts`) и пресетов `router.toml` (включая `search_mode`) | Нет |
| `icodex_threads` | Список, чтение, архивация и удаление тредов Codex (`list`, `read`, `archive`, `delete`) | Нет |
| `icodex_job_status` | Состояние и частичный вывод одного `job_id` или список всех джобов | — |
| `icodex_job_wait` | Ожидание завершения `job_id` до `timeout_seconds` со стримингом прогресса | — |
| `icodex_job_steer` | Корректировка активного App Server джоба через `turn/steer` без отмены turn | — |
| `icodex_job_cancel` | Прерывание джоба (`turn/interrupt` или завершение группы процессов) | — |
| `icodex_status` | Диагностика сервера: версии, лимиты, пул воркеров, джобы, auth, `iwiki`, `search`, роутер | Нет |

---

## 1. `icodex_run`

Основной инструмент запуска LLM-задач через `codex app-server` (или `codex exec`).

**Параметры:**
- `prompt` (`string`, обязательный) — текст задания.
- `cwd` (`string`) — рабочая директория проекта (проверяется по `--allowed-root`).
- `model` (`string`) — точный ID модели (рекомендуется предварительно брать из `icodex_list_models`).
- `reasoning_effort` (`string`) — уровень размышления, поддерживаемый моделью (`low`, `medium`, `high`, `xhigh`, `max`).
- `router_preset` (`string`) — имя пресета из `.codex-isolated/router.toml` (проваливается fail-closed, если отсутствуют нужные env-ключи).
- `sandbox` (`"read-only" | "workspace-write" | "danger-full-access"`) — режим песочницы (по умолчанию `read-only`, ограничен `--max-sandbox`).
- `network_access` (`boolean`) — разрешение сети внутри `workspace-write`.
- `writable_roots` (`string[]`) — дополнительные каталоги для записи (проверяются с разрешением симлинков по `--allowed-root`).
- `context_profile` (`"minimal" | "project"`) — профиль `CODEX_HOME` (по умолчанию `minimal`).
- `thread_id` (`string`) — продолжить существующий тред (при активном turn возвращает `thread_busy`).
- `fork_from_thread_id` (`string`) — ответвить новый тред от существующего (для параллельного исследования).
- `ephemeral` (`boolean`) — не сохранять историю треда.
- `worktree` (`boolean`) — создать изолированный git worktree для безопасного внесения правок.
- `worktree_branch` (`string`) — имя ветки для создаваемого worktree.
- `keep_worktree` (`boolean`) — оставить worktree на диске после завершения для последующей проверки/мерджа.
- `disable_nested_mcp` (`boolean`) — отключить вложенные MCP-серверы в профиле `project` (по умолчанию `true`).
- `enable_iwiki` (`boolean`) — явно включить или отключить `iwiki` MCP-серверы (`iwiki-remote`, `iwiki-local`, `iwiki`) в профиле `project` (в профиле `minimal` передача `enable_iwiki: true` отклоняется). При `sandbox="read-only"` под `approvalPolicy="never"` разрешаются только read-only инструменты `iwiki` и `wiki_bind` (мутации страниц остаются заблокированы); при `sandbox="workspace-write"`/`"danger-full-access"` разрешаются также операции записи/индексации, при этом `wiki_set_domain_grant` и `wiki_revoke_domain_grant` всегда остаются заблокированы (`"prompt"`).
- `search_mode` (`"inherit" | "native" | "framework" | "disabled"`) — переопределение политики веб-поиска (имеет приоритет над пресетом `router.toml` и `ICODEX_*_SEARCH_MODE`).
- `web_search` (`"live" | "cached" | "disabled"`) — прямое переопределение нативного Codex `web_search`.
- `images` (`string[]`) — локальные пути к изображениям (проверяются с разрешением симлинков по `--allowed-root`, передаются как `localImage` в `app-server` или `--image` в `exec`) либо `http(s)://` / `data:image/...` URL (только в `app-server`).
- `developer_instructions` (`string`) — дополнительные системные/разработческие инструкции для turn.
- `output_schema` (`object`) — JSON Schema для структурированного финального ответа; при валидном JSON результат дополнительно возвращается в поле `structured_output`, а промежуточные комментарии модели отделяются в `commentary` от чистого `final_text` (совместимое поле `text` также содержит чистый финальный ответ).
- `backend` (`"app-server" | "exec"`) — движок запуска (по умолчанию `app-server`).
- `timeout_seconds` (`number`) — лимит синхронного ожидания до авто-промоушена в `job_id` (по умолчанию `--default-timeout`, мягко ограничивается потолком `--max-wait-timeout`, в ответе возвращаются `effective_timeout_seconds` и `timeout_clamped`).
- `async_mode` (`boolean`) — сразу вернуть `job_id` без синхронного ожидания.

**Пример вызова (изолированная реализация в worktree с `high` reasoning):**

```json
{
  "prompt": "Add unit tests for parser edge cases and run them",
  "cwd": "/home/user/Documents/my-repo",
  "model": "gpt-5.4",
  "reasoning_effort": "high",
  "sandbox": "workspace-write",
  "worktree": true,
  "worktree_branch": "codex-parser-tests",
  "keep_worktree": true,
  "timeout_seconds": 120
}
```

---

## 2. `icodex_exec_command`

Выполнение прямой команды через App Server `command/exec` внутри Linux `bwrap`-песочницы (0 LLM-токенов, задержка ~40–60 мс).

**Параметры:**
- `command` (`string[]`, обязательный) — массив `argv`, например `["git", "status", "-sb"]`.
- `cwd` (`string`), `sandbox`, `network_access`, `writable_roots`, `context_profile`.
- `env` (`object`) — дополнительные переменные окружения (переопределение зарезервированных ключей `ICODEX_MCP_DEPTH`, `ICODEX_MCP_MAX_DEPTH`, `CODEX_HOME` запрещено и отклоняется).
- `timeout_ms` (`integer`) — таймаут в миллисекундах (булевые и отрицательные значения отклоняются; мягко ограничивается серверным потолком `--max-wait-timeout`, в ответе возвращаются `effective_timeout_seconds` и `timeout_clamped`; при клиентской отмене `notifications/cancelled` выполняется `command/exec/terminate` по `processId`).
- `output_bytes_cap` (`integer`) — лимит размера вывода в байтах.

---

## 3. `icodex_review`

Код-ревью через App Server `review/start`.

**Параметры:**
- `target_type` (`"uncommittedChanges" | "baseBranch" | "commit" | "custom"`, по умолчанию `uncommittedChanges`).
- `branch` (`string`) — базовая ветка (для `baseBranch`).
- `sha` (`string`), `title` (`string`) — коммит и заголовок (для `commit`).
- `instructions` (`string`) — произвольная инструкция ревью (для `custom`).
- `cwd`, `model`, `reasoning_effort`, `router_preset`, `sandbox`, `context_profile`, `disable_nested_mcp`, `enable_iwiki`, `search_mode`, `web_search`, `thread_id`, `timeout_seconds`, `async_mode`.
- Поддерживает двойной `turn.id` (`review/start` -> `turn/started` с `rootTurnId`), фолбэк текста из `exitedReviewMode.review`, проброс `token_usage` и `error`, а также прерывание по актуальному `active_turn_id`. `icodex_job_steer` для ревью детерминированно возвращает `job_not_steerable`.

---

## 4. `icodex_run_task` и `icodex_orchestrate`

Запуск профильной оркестрации `icodex` (`docs/profiles/<topic>.yaml`) в изолированном проектном MCP-доме (с поддержкой `iwiki` при наличии `ICODEX_IWIKI_*`, без создания `.iwiki.toml` в `cwd`).

- **`icodex_run_task`:** `topic` (обяз.), `task_id` (обяз.), `cwd`, `model`, `reasoning_effort`, `router_preset`, `timeout_seconds`, `async_mode`.
- **`icodex_orchestrate`:** `topic` (обяз.), `cwd`, `model`, `reasoning_effort`, `router_preset`, `timeout_seconds`, `async_mode`.
- При отсутствии `model` / `reasoning_effort` / `router_preset` сохраняются дефолты манифеста и реестра профилей.

---

## 5. `icodex_list_models`

Возвращает актуальный список моделей из `codex app-server` (`model/list`, включая `supportedReasoningEfforts` и дефолты) + метаданные пресетов из `.codex-isolated/router.toml` (`search_mode`, `ready`, `missing_env_keys`, без секретов).

**Параметры:** `include_hidden`, `model_provider`, `limit`, `cursor`, `context_profile`, `cwd`.

---

## 6. `icodex_threads`

Управление тредами Codex в выбранном профиле контекста:
- `action`: `"list"` (по умолчанию), `"read"`, `"archive"`, `"delete"`.
- `thread_id` (обяз. для `read`, `archive` и `delete`; `delete` вызывает `thread/delete` и отклоняется с `thread_busy`, если на треде есть активный turn), `include_turns` (для `action="read"` по умолчанию `true`, но для ephemeral-тредов при `-32600` автоматически откатывается к `includeTurns=false` и возвращает `turns_omitted_ephemeral: true`; явное `include_turns: true` пробрасывает ошибку), `limit`, `cursor`, `search_term`, `archived`, `context_profile`, `cwd`.

---

## 7. Управление джобами: `icodex_job_status`, `icodex_job_wait`, `icodex_job_steer`, `icodex_job_cancel`

- **`icodex_job_status`:** параметр `job_id` (если не передан — возвращает сводку по всем отслеживаемым джобам). В снимок включены аддитивные поля активности: `phase` (включая `queued`), `thread_status`, `progress_count`, `last_activity_at`, `seconds_since_last_activity`, `last_progress_message`, `active_item`, `activity_summary`, `recent_activity` (<= 10), `worker_alive`, `effective_timeout_seconds`, `timeout_clamped`.
- **`icodex_job_wait`:** `job_id` (обяз.), `timeout_seconds` (мягко ограничивается `--max-wait-timeout`) — ждёт завершения, стримя `notifications/progress` (включая периодический heartbeat) и `notifications/message` на смене фаз; если таймаут снова истёк, возвращает актуальный `running` snapshot с обновлённым `partial_text` и телеметрией активности.
- **`icodex_job_steer`:** `job_id` (обяз.), `prompt` (обяз.), `images` (опц.) — отправляет `turn/steer` (`threadId`, `expectedTurnId`, `input`) в активный App Server джоб `icodex_run` без отмены turn. Для завершённых, ревью (`icodex_review`) и CLI-джобов (`exec`, `run-task`, `orchestrate`) отклоняется fail-closed (`job_not_running` / `job_not_steerable`).
- **`icodex_job_cancel`:** `job_id` (обяз.) — отправляет `turn/interrupt` в `app-server` (по актуальному `active_turn_id`) или завершает группу процессов (`SIGTERM` -> `SIGKILL`) для CLI-джобов.

---

## 8. `icodex_status`

Без параметров. Возвращает:
- версии `icodex-mcp`, `icodex` и бинаря `codex`;
- активный транспорт (`stdio` / `http`);
- действующую политику безопасности (`default_sandbox`, `max_sandbox`, `default_context`, `allowed_roots`, `current_depth`, `max_depth`, `default_timeout_seconds`, `max_wait_timeout_seconds`, `heartbeat_interval_seconds`);
- готовность авторизации (`auth_json_present`, `openai_api_key_set`, `pii_proxy_active`);
- статус конфигурации `iwiki` (`remote_configured`, `local_configured`) и `search` (`search_mode`, `router_search_mode`, `framework_search_ready`) без секретов;
- статус пресетов роутера (`ready`, `missing_env_keys`, `search_mode`);
- список активных процессов `app-server` в пуле и счётчики `jobs`.
