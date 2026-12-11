# Справочник MCP-инструментов `icodex-mcp`

Сервер публикует **11 инструментов**. Все входные схемы (`inputSchema`) имеют плоский корневой объект `{"type": "object", "properties": ...}` без корневых `anyOf`, `oneOf` и `allOf` (инвариант проверяется тестом `test_all_tool_schemas_have_flat_root_object` для полной совместимости с Claude Code и другими строгими харнесами).

В протоколе `2025-06-18+` каждый инструмент возвращает и читаемый JSON в `content[0].text`, и структурированный объект в `structuredContent`.

## Сводная таблица

| Инструмент | Назначение | Поддержка async / `job_id` |
| --- | --- | --- |
| `icodex_run` | Запуск или продолжение LLM-задачи Codex (модель, `reasoning_effort`, роутер, `worktree`) | Да (гибрид) |
| `icodex_exec_command` | Прямой запуск команды в Linux `bwrap`-песочнице без LLM-токенов | Нет (прямой `timeout_ms`) |
| `icodex_review` | Код-ревью (`uncommittedChanges`, `baseBranch`, `commit`, `custom`) | Да (гибрид) |
| `icodex_run_task` | Запуск одной профильной задачи (`icodex --run-task <topic> <task-id>`) | Да (гибрид) |
| `icodex_orchestrate` | Оркестрация топика (`icodex --orchestrate <topic>`) | Да (гибрид) |
| `icodex_list_models` | Список живых моделей Codex (`supportedReasoningEfforts`) и пресетов `router.toml` | Нет |
| `icodex_threads` | Список, чтение и архивация тредов Codex (`list`, `read`, `archive`) | Нет |
| `icodex_job_status` | Состояние и частичный вывод одного `job_id` или список всех джобов | — |
| `icodex_job_wait` | Ожидание завершения `job_id` до `timeout_seconds` со стримингом прогресса | — |
| `icodex_job_cancel` | Прерывание джоба (`turn/interrupt` или завершение группы процессов) | — |
| `icodex_status` | Диагностика сервера: версии, лимиты, пул воркеров, джобы, auth, роутер | Нет |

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
- `developer_instructions` (`string`) — дополнительные системные/разработческие инструкции для turn.
- `output_schema` (`object`) — JSON Schema для структурированного финального ответа.
- `backend` (`"app-server" | "exec"`) — движок запуска (по умолчанию `app-server`).
- `timeout_seconds` (`number`) — лимит синхронного ожидания до авто-промоушена в `job_id` (по умолчанию `120`).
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
- `timeout_ms` (`integer`) — таймаут в миллисекундах (булевые и отрицательные значения отклоняются).
- `output_bytes_cap` (`integer`) — лимит размера вывода в байтах.

---

## 3. `icodex_review`

Код-ревью через App Server `review/start`.

**Параметры:**
- `target_type` (`"uncommittedChanges" | "baseBranch" | "commit" | "custom"`, по умолчанию `uncommittedChanges`).
- `branch` (`string`) — базовая ветка (для `baseBranch`).
- `sha` (`string`), `title` (`string`) — коммит и заголовок (для `commit`).
- `instructions` (`string`) — произвольная инструкция ревью (для `custom`).
- `cwd`, `model`, `reasoning_effort`, `router_preset`, `sandbox`, `context_profile`, `thread_id`, `timeout_seconds`, `async_mode`.

---

## 4. `icodex_run_task` и `icodex_orchestrate`

Запуск профильной оркестрации `icodex` (`docs/profiles/<topic>.yaml`) в изолированном проектном MCP-доме без создания `.iwiki.toml` в `cwd`.

- **`icodex_run_task`:** `topic` (обяз.), `task_id` (обяз.), `cwd`, `timeout_seconds`, `async_mode`.
- **`icodex_orchestrate`:** `topic` (обяз.), `cwd`, `timeout_seconds`, `async_mode`.

---

## 5. `icodex_list_models`

Возвращает актуальный список моделей из `codex app-server` (`model/list`, включая `supportedReasoningEfforts` и дефолты) + метаданные пресетов из `.codex-isolated/router.toml` (`ready`, `missing_env_keys`, без секретов).

**Параметры:** `include_hidden`, `model_provider`, `limit`, `cursor`, `context_profile`, `cwd`.

---

## 6. `icodex_threads`

Управление тредами Codex в выбранном профиле контекста:
- `action`: `"list"` (по умолчанию), `"read"`, `"archive"`.
- `thread_id` (обяз. для `read` и `archive`), `include_turns`, `limit`, `cursor`, `search_term`, `archived`, `context_profile`, `cwd`.

---

## 7. Управление джобами: `icodex_job_status`, `icodex_job_wait`, `icodex_job_cancel`

- **`icodex_job_status`:** параметр `job_id` (если не передан — возвращает сводку по всем отслеживаемым джобам).
- **`icodex_job_wait`:** `job_id` (обяз.), `timeout_seconds` — ждёт завершения, стримя `notifications/progress`; если таймаут снова истёк, возвращает актуальный `running` snapshot с обновлённым `partial_text`.
- **`icodex_job_cancel`:** `job_id` (обяз.) — отправляет `turn/interrupt` в `app-server` или завершает группу процессов (`SIGTERM` -> `SIGKILL`) для CLI-джобов.

---

## 8. `icodex_status`

Без параметров. Возвращает:
- версии `icodex-mcp`, `icodex` и бинаря `codex`;
- активный транспорт (`stdio` / `http`);
- действующую политику безопасности (`default_sandbox`, `max_sandbox`, `default_context`, `allowed_roots`, `current_depth`, `max_depth`, `default_timeout_seconds`);
- готовность авторизации (`auth_json_present`, `openai_api_key_set`, `pii_proxy_active`);
- статус пресетов роутера (`ready`, `missing_env_keys`);
- список активных процессов `app-server` в пуле и счётчики `jobs`.
