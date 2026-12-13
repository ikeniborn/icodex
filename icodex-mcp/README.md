# icodex-mcp — локальный MCP-сервер для доступа к `icodex` через CLI

`icodex-mcp` — встроенный локальный MCP-сервер проекта `icodex`, написанный на чистом **Python 3.10+ stdlib** (ноль сторонних зависимостей, без `tomllib`). Он подключается к любому MCP-совместимому харнесу (Antigravity, Claude Code, Codex, Cursor, Gemini CLI, Windsurf, VS Code, Cline и др.) и позволяет запускать задачи Codex CLI с явным выбором **модели**, **уровня размышления (`reasoning_effort`)**, **пресетов роутера**, **прямых sandbox-команд**, **код-ревью** и **оркестрации профилей** (`--run-task`, `--orchestrate`).

## Документация в `docs/`

- [docs/architecture.md](docs/architecture.md) — архитектура, пул `codex app-server`, изоляция FD 3 и `CODEX_HOME` (`minimal` / `project`), гибридная модель долгих задач.
- [docs/tools.md](docs/tools.md) — полный справочник всех 12 MCP-инструментов, параметров и примеров вызовов.
- [docs/security-and-transports.md](docs/security-and-transports.md) — модель безопасности, Linux `bwrap`-песочница, fail-closed отклонение `ServerRequest`, протоколы `stdio` и loopback Streamable HTTP.

---

## Требования

- Установленный `icodex` (рекомендуется симлинк `~/.local/bin/icodex -> <repo>/icodex.sh`, создаётся через `./icodex.sh --install`).
- Скачанный изолированный бинарь Codex в `.codex-isolated/bin/codex` (устанавливается автоматически через `./icodex.sh --install`) и пройденная авторизация (`icodex --login` или `OPENAI_API_KEY` / пресет в `.codex-isolated/router.toml`).
- Python **3.10+** (`/usr/bin/python3`, внешние пакеты не нужны).
- Для изоляции команд в песочнице на Linux — `bwrap` (используется внутри Codex автоматически; все MCP-дома создаются в `.codex-homes/_mcp/`, **не** в `/tmp`).

---

## Быстрый старт и проверка локально

Проверьте, что сервер доступен и отвечает без ошибок:

```bash
icodex --mcp-server --version
icodex --mcp-server --help
```

Быстрая детерминированная проверка запуска по `stdio` (`initialize` -> `tools/list` -> `icodex_status`):

```bash
python3 - <<'PY'
import json, subprocess

proc = subprocess.Popen(
    ["icodex", "--mcp-server", "--max-sandbox", "workspace-write"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
)
reqs = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1.0"}}},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "icodex_status", "arguments": {}}},
]
out, err = proc.communicate("\n".join(json.dumps(r) for r in reqs) + "\n", timeout=20)
print("EXIT:", proc.returncode)
if err.strip():
    print("STDERR:", err.strip())
for line in out.splitlines():
    print(line)
PY
```

Ожидаемый результат: `EXIT: 0`, 3 валидные JSON-строки на `stdout`, список из **12 инструментов** и диагностика `icodex_status` (`codex_bin_executable: true`, `auth_json_present: true`, сводки `iwiki` и `search`).

---

## Варианты запуска

### 1. Режим `stdio` (по умолчанию — рекомендуется для локальных харнесов)

```bash
icodex --mcp-server \
  --max-sandbox workspace-write \
  --allowed-root "$HOME/Documents"
```

Особенности:
- Все логи Bash-инициализации (прокси, CA trust, проверки бинаря) автоматически перенаправляются в `stderr`, а чистый JSON-RPC идёт через выделенный дескриптор FD 3 — `stdout` никогда не засоряется.
- Поддерживаются общие флаги обёртки перед `--mcp-server`, например:
  - `icodex --no-proxy --mcp-server ...` — запуск без прокси/stunnel;
  - `icodex --pii-proxy --mcp-server ...` — запуск с изолированным per-instance PII-прокси (PID/логи в отдельной временной папке, без конфликта с другими харнесами).

### 2. Режим локального Streamable HTTP (loopback-only)

Подходит для харнесов, которым нужен HTTP-endpoint, или для шаринга одного пула воркеров и очереди джобов между несколькими клиентами:

```bash
ICODEX_MCP_AUTH_TOKEN="$(openssl rand -hex 24)" \
  icodex --mcp-server \
  --transport http \
  --host 127.0.0.1 \
  --port 8765 \
  --max-sandbox workspace-write \
  --allowed-root "$HOME/Documents"
```

- Endpoint: `http://127.0.0.1:8765/mcp`
- Авторизация: заголовок `Authorization: Bearer <токен>` (если `--auth-token` и `ICODEX_MCP_AUTH_TOKEN` не заданы, сервер сгенерирует одноразовый токен и выведет его в `stderr`).
- Сервер **принципиально отказывается** биндиться на не-loopback адреса (`0.0.0.0` и т.п.) и проверяет заголовки `Host` и `Origin`.

---

## Подключение к харнесам

### Antigravity

Глобальный плагин `~/.gemini/config/plugins/icodex/mcp_config.json` (или запись в `~/.gemini/config/mcp_config.json`):

```json
{
  "mcpServers": {
    "mcp": {
      "command": "/home/<user>/.local/bin/icodex",
      "args": [
        "--mcp-server",
        "--max-sandbox", "workspace-write",
        "--default-timeout", "60",
        "--max-wait-timeout", "150",
        "--allowed-root", "/home/<user>/Documents"
      ],
      "timeoutSeconds": 180
    }
  }
}
```

> Значение `timeoutSeconds: 180` намеренно больше серверного потолка `--max-wait-timeout 150` (и `--default-timeout 60`): даже если клиент передаст завышенный `timeout_seconds`, сервер мягко ограничит ожидание (`timeout_clamped: true`, `effective_timeout_seconds: 150`) и штатно переведёт задачу в `status: "running"` с `job_id` до срабатывания RPC-таймаута харнеса. Во время ожидания сервер отправляет периодические heartbeat `notifications/progress` (раз в `--heartbeat-interval`, по умолчанию 10 с).

### Claude Code

Через CLI:

```bash
claude mcp add --transport stdio icodex -- \
  /home/<user>/.local/bin/icodex --mcp-server \
  --max-sandbox workspace-write \
  --allowed-root "/home/<user>/Documents"
```

Или в `.mcp.json` / `~/.claude.json`:

```json
{
  "mcpServers": {
    "icodex": {
      "command": "/home/<user>/.local/bin/icodex",
      "args": [
        "--mcp-server",
        "--max-sandbox", "workspace-write",
        "--allowed-root", "/home/<user>/Documents"
      ]
    }
  }
}
```

Все 12 инструментов используют плоские корневые JSON-схемы (без корневых `anyOf`/`oneOf`/`allOf`), поэтому Claude Code принимает их без отбрасывания.

### Cursor / Windsurf / VS Code / Cline / Gemini CLI

Добавьте в соответствующий `mcp.json` / `mcp_config.json`:

```json
{
  "mcpServers": {
    "icodex": {
      "command": "/home/<user>/.local/bin/icodex",
      "args": [
        "--mcp-server",
        "--max-sandbox", "workspace-write",
        "--allowed-root", "/home/<user>/Documents"
      ]
    }
  }
}
```

### Codex CLI

В `config.toml`:

```toml
[mcp_servers.icodex]
command = "/home/<user>/.local/bin/icodex"
args = ["--mcp-server", "--max-sandbox", "workspace-write", "--allowed-root", "/home/<user>/Documents"]
```

---

## Параметры CLI и переменные окружения

Приоритет: встроенные дефолты < `.codex_config` (`ICODEX_*`) < переменные окружения < CLI-флаги после `--mcp-server`.

| Флаг CLI | Переменная окружения | По умолчанию | Назначение |
| --- | --- | --- | --- |
| `--transport` | `ICODEX_MCP_TRANSPORT` | `stdio` | Транспорт: `stdio` или `http` |
| `--host` | `ICODEX_MCP_HOST` | `127.0.0.1` | Адрес для HTTP (только loopback: `127.0.0.1`, `::1`, `localhost`) |
| `--port` | `ICODEX_MCP_PORT` | `8765` | Порт для HTTP (`0` — случайный свободный порт) |
| `--auth-token` | `ICODEX_MCP_AUTH_TOKEN` | автогенерация | Bearer-токен для HTTP |
| `--allowed-origin` | `ICODEX_MCP_ALLOWED_ORIGINS` | `""` | Дополнительные разрешённые `Origin` (флаг повторяемый; в env через запятую) |
| `--max-sandbox` | `ICODEX_MCP_MAX_SANDBOX` | `workspace-write` | Верхний потолок `sandbox` (`read-only`, `workspace-write`, `danger-full-access`) |
| `--default-sandbox` | `ICODEX_MCP_DEFAULT_SANDBOX` | `read-only` | `sandbox`, если клиент его не передал |
| `--default-context` | `ICODEX_MCP_DEFAULT_CONTEXT` | `minimal` | Профиль контекста по умолчанию (`minimal` или `project`) |
| `--allowed-root` | `ICODEX_MCP_ALLOWED_ROOTS` | без ограничений | Разрешённые корневые каталоги для `cwd` и `writable_roots` (флаг повторяемый; в env через `:`) |
| `--max-depth` | `ICODEX_MCP_MAX_DEPTH` | `2` | Макс. глубина вложенного вызова MCP (`ICODEX_MCP_DEPTH`) |
| `--default-timeout` | `ICODEX_MCP_DEFAULT_TIMEOUT` | `120` | Таймаут синхронного ожидания в секундах до авто-перевода в `job_id` |
| `--max-wait-timeout` | `ICODEX_MCP_MAX_WAIT_TIMEOUT` | `150` | Верхний потолок `timeout_seconds` / `timeout_ms` на вызов (мягкое ограничение с `timeout_clamped: true`) |
| `--heartbeat-interval` | `ICODEX_MCP_HEARTBEAT_INTERVAL` | `10` | Интервал периодических heartbeat `notifications/progress` во время ожидания (`0` отключает) |
| `--max-jobs` | `ICODEX_MCP_MAX_JOBS` | `32` | Максимум хранимых джобов в памяти |
| `--max-concurrent-runs` | `ICODEX_MCP_MAX_CONCURRENT_RUNS` | `4` | Максимум одновременных активных выполнений |
| `--idle-ttl` | `ICODEX_MCP_IDLE_TTL` | `600` | Время простоя в секундах до выгрузки неиспользуемого `codex app-server` |
| `--codex-bin` | `ICODEX_BIN` | `.codex-isolated/bin/codex` | Явный путь к бинарю Codex |
| — | `ICODEX_MCP_HOME_LOCK_TIMEOUT` | `15` | Лимит ожидания файловой блокировки `CODEX_HOME` в секундах (`home_lock_timeout`) |
| — | `ICODEX_MCP_DEBUG_PROTOCOL` | `0` | При `1` пишет диагностические метаданные протокола в `stderr` (без секретов и без вывода в `stdout`) |
| — | `ICODEX_PROFILE_PROGRESS` | `0` | При `1` включает однострочный прогресс в `stderr` у `lib/profile/runner.py` и `app_server.py` (автоматически задаётся MCP-сервером) |

---

## Роутер моделей, политика веб-поиска и `iwiki`

- **Роутер моделей (`.codex-isolated/router.toml`):** `icodex_list_models` возвращает список пресетов с полями `model`, `model_provider`, `search_mode`, `env_keys`, `ready` и `missing_env_keys` (секреты **никогда не возвращаются**). Передайте `router_preset: "<имя>"` в `icodex_run`, `icodex_review`, `icodex_run_task` или `icodex_orchestrate`.
- **Политика веб-поиска:** поддерживаются `ICODEX_SEARCH_MODE`, `ICODEX_ROUTER_SEARCH_MODE`, поле `search_mode` в пресете `router.toml` и параметры `search_mode` (`inherit` | `native` | `framework` | `disabled`) / `web_search` (`live` | `cached` | `disabled`) в `icodex_run` и `icodex_review`. При `framework` сервер подключает inline `[mcp_servers.framework-search]` (с `FRAMEWORK_WEBSEARCH_URL`/`FRAMEWORK_WEBSEARCH_TOKEN` только через env и `default_tools_approval_mode="approve"` для headless-выполнения) и отключает нативный `web_search`.
- **`iwiki` в профиле `project`:** при заданных `ICODEX_IWIKI_*` в `.codex_config` или окружении `prepare_project_home` подключает `[mcp_servers.iwiki-remote]` и (при наличии локальных настроек) `[mcp_servers.iwiki-local]` / `[mcp_servers.iwiki]` с `IWIKI_PROJECT_DIR=<project_root>`, **никогда не создавая `.iwiki.toml`** в целевом `cwd`. Профиль `minimal` всегда свободен от `iwiki`; в профиле `project` используйте `enable_iwiki: true` (или `disable_nested_mcp: false`). Для `codex-cli 0.176+` под `approvalPolicy="never"` права MCP-инструментов `iwiki` привязаны к `sandbox`: в `read-only` автоодобряются только read-only инструменты + `wiki_bind` (мутации и неизвестные инструменты отклоняются fail-closed), в `workspace-write`/`danger-full-access` разрешаются чтения и записи, а админ-мутации грантов (`wiki_set_domain_grant`, `wiki_revoke_domain_grant`) всегда остаются в `"prompt"` (fail-closed).

---

## Запуск тестов

Из корня репозитория `icodex`:

```bash
bash tests/test_args.sh
bash tests/test_mcp_protocol.sh
bash tests/test_mcp_app_server.sh
bash tests/test_mcp_live_smoke.sh
```

---

## Частые проблемы и диагностика

- **`sandbox_ceiling_exceeded`:** клиент запросил `sandbox` выше серверного `--max-sandbox` (например, `danger-full-access` при дефолтном потолке `workspace-write`). Понизьте `sandbox` в вызове или явно поднимите `--max-sandbox` при запуске сервера.
- **`allowed_root_violation`:** переданный `cwd` или `writable_roots` (после разрешения симлинков) выходит за пределы `--allowed-root`. Добавьте нужный каталог дополнительным `--allowed-root`.
- **`thread_busy`:** на указанный `thread_id` уже выполняется активный turn. Дождитесь его через `icodex_job_wait`, отмените через `icodex_job_cancel` или ответвите параллельную ветку через `fork_from_thread_id`.
- **`home_lock_timeout`:** не удалось захватить файловую блокировку `CODEX_HOME` за 15 с (`ICODEX_MCP_HOME_LOCK_TIMEOUT`). Проверьте, не завис ли другой процесс, удерживающий `.codex-homes/_mcp/.../.lock`.
- **`ready: false` у `router_preset`:** не задан ключ из `missing_env_keys` в `.codex_config` или окружении.
- **Ошибки `bwrap` при переопределении `ICODEX_HOMES_DIR`:** не указывайте каталог внутри `/tmp` — Linux `bwrap` не может запускать `codex-linux-sandbox` из `/tmp`, и сервер принудительно отклоняет `CODEX_HOME` под `/tmp`.
