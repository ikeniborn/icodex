# icodex

> Русский перевод [`README.md`](../README.md). При расхождениях источником истины
> считается английский README.

Изолированная bash-обёртка над [OpenAI Codex CLI](https://developers.openai.com/codex/cli),
сделанная по образцу `iclaude`. Она полностью замыкает Codex внутри проекта:
закреплённый статический бинарь `codex`, **состояние на каждый проект**, **безопасная по
умолчанию** файловая песочница и опциональная маршрутизация через прокси — поэтому Codex не
трогает ваш домашний каталог или другие проекты, пока вы сами этого не разрешите.

## Review flow для IDD -> SDD

Причины отказов хуков, поддерживаемые heredoc и восстановление после блокировки описаны в [Hook Refusals and Recovery](hook-refusals.md).

В workflow `chain` английские markdown-артефакты остаются source of truth. Ветка `execute` использует `intent -> result`, а ветка `full` — `intent -> spec -> plan -> result`.

Перед выполнением работ пользователь принимает смысл на русском: `check-chain intent`, `check-chain spec` и `check-chain plan` после проверки печатают русское резюме в терминале. Если нужны правки, они вносятся в английский artifact, затем соответствующий `check-chain <stage>` запускается снова и печатает новое резюме.

В ветке `full` `check-chain spec` отдельно проверяет дизайн на ошибки и полноту: что найдено, что исправлено или ещё требует доработки, что будет спроектировано, какие требования будут закрыты, и какие критерии приёмки подтверждают дизайн до перехода к плану.

В ветке `full` `check-chain plan` отдельно проверяет план на ошибки и полноту: что найдено, что исправлено или ещё требует доработки, что будет реализовано, какие проблемы или требования план закрывает, и какими командами/свидетельствами это нужно будет подтвердить после исполнения. Пользователя подключают только на настоящих развилках: спорный scope, противоречивые артефакты или решение, которое нельзя безопасно принять из текущих источников.

Промежуточный HTML для `intent`, `spec` и `plan` не создаётся. Только на `check-chain result` агент спрашивает, нужен ли HTML-отчёт, когда уже есть implementation evidence, diff reconciliation, verification evidence и documentation evidence; если пользователь отказывается, HTML не создаётся и не обновляется.

## Границы workflow

IDD -> SDD/Superpowers и LoEn — отдельные workflow. Нетри­виальная работа через
Superpowers сама по себе не выбирает полную цепочку.

Новые задачи разработки по умолчанию запускают Flow. Для новой задачи можно явно выбрать `direct`, `chain` или LoEn.
При возобновлении сохраняются режим и этап из iWiki. Следующий этап запускается только по явной команде.

| Команда | Назначение |
|---|---|
| `$flow-01-task` | Проработка (`Lite`/`Full`), preflight `dev↔master`, реализация и PR/MR. |
| `$flow-02-review` | Итерационное ревью изменений и устранение блокирующих замечаний. |
| `$flow-03-dev` | Выкат и живая приёмка на DEV, Runbook (или автозакрытие для `DEV-only`). |
| `$flow-04-prod` | Выкат на PROD (`direct`/`backport`), безопасная приёмка и автозакрытие (или `Audit Pending`). |
| `$flow-05-audit` | *(Опционально)* Пострелизный аудит эффекта после окна наблюдения и закрытие. |

Для задач `DEV-only` закрытие (`Closed`) выполняется автоматически на `$flow-03-dev` после приёмки на DEV.
Для PROD-задач без отложенного окна наблюдения закрытие выполняется на `$flow-04-prod`.
Публикация, слияние, развёртывание, откат и необратимые операции требуют отдельного согласования.

- Перед выбором маршрута выполняется ограниченный анализ запроса, docs, затронутого кода и тестов; нехватка данных сама по себе не выбирает `chain`.
- `direct` выполняет ограниченную задачу или диагностику без формальных intent/spec/plan.
- `chain` начинается с `fix-intent -> check-chain intent`. После intent-scoped анализа `execute` выбирается по умолчанию; для `full` одновременно нужны категория design-risk и явно названное нерешённое design decision. Обе ветки завершаются через `check-chain result` с intent или plan как source.
- По явному запросу `loop-start` открывает нужную процедуру LoEn и артефакты в `docs/loen/<topic>/`; активный LoEn loop сам по себе не требует `fix-intent`, `superpowers:*` или `$check-chain`, если пользователь явно не выбирает chain для отдельного не-LoEn изменения.

Глобальная загрузка Superpowers и LoEn отключена. Десять навыков Superpowers
доступны по отдельности. Планирование доступно в `chain/full`. При завершении
цепочки `git-workflow` сверяет результат с актуальным intent или планом.
При повторном запуске активный цикл возобновляет проверки без выполнения этапа.

### Экономная верификация

Verification evidence привязывается к релевантным входам и точному fingerprint состояния
кода, а не к сообщению в диалоге. Read-only и documentation-only задачи не запускают
кодовые тесты. Локальные изменения используют focused checks; изменения общего runtime
или контракта добавляют related regressions и запускают full suite один раз на финальном
стабильном состоянии. Result review, branch finishing и completion повторно используют
подходящее evidence, пока релевантные входы не изменились. Усиленные проверки security,
migration, concurrency и data integrity не сокращаются.

## Учёт задач

Один canonical topic соответствует `reference/tasks/<topic>`. Каждая задача Flow, direct,
chain или LoEn, включая read-only analysis, требует эту страницу. Исключение: объяснение предоставленного текста без исследования проекта, изменений, отчёта о состоянии или новых выводов о проекте. Только parent agent
пишет состояние; subagent возвращает лишь structured evidence. При outage MCP выполнение
может продолжаться: outage MCP записывает redacted evidence в локальный delivery spool и
сохраняет lifecycle `completion-pending`. Task-tagged wiki pages — единственный текущий
индекс статуса задач. Исторический repository index архивирован в
`reference/tasks-legacy-archive`.

Используйте canonical kebab-case `<topic>` для task page, topic цепочки Superpowers или
директории LoEn topic и suffix ветки `dev-<topic>`.

## Как работает изоляция

icodex хранит состояние Codex в двух слоях:

- **Общий склад** — `.codex-isolated/` держит дорогие, стабильные ассеты, общие для всех
  проектов: закреплённый бинарь `codex`, `uv`, вендоренный кеш плагина Superpowers, общий
  `auth.json` и отслеживаемый шаблон `config.toml`.
- **Home проекта** — каждый проект, из которого вы запускаетесь, получает собственный
  `CODEX_HOME` в `.codex-homes/<проект>-<хеш>/`. Он симлинкует общие ассеты (`plugins`,
  `skills`, `rules`, скрипты-хуки и `auth.json`), копирует шаблон `config.toml`, держит
  глобальные указания `AGENTS.md` в синхроне и хранит сессии, логи и sqlite этого проекта
  отдельно — см. [Что лежит в home проекта](#что-лежит-в-home-проекта). Home ключуется по
  git-корню проекта (или рабочему каталогу), поэтому два репозитория никогда не делят
  состояние сессий, но делят один логин и один бинарь.

`.codex-homes/` — это рантайм-состояние, оно в git-ignore.

## Установка

1. **Установить бинарь** (один раз на клон):

       ./icodex.sh --install

   Скачивает закреплённый бинарь `codex` (версия + sha256 из `.codex-lockfile.json`) в
   `.codex-isolated/bin/` и создаёт симлинк `icodex` в `~/.local/bin` (переопределяется
   `ICODEX_LINK_DIR`). Добавьте этот каталог в `PATH`, чтобы запускать `icodex` откуда
   угодно. Существующий не-симлинк по пути ссылки никогда не перезаписывается.

2. **Аутентификация** (выберите одно):

   - Запустите `codex login` — пишет `.codex-isolated/auth.json` (в git-ignore, общий для
     всех проектов), или
   - Задайте `ICODEX_API_KEY=sk-...` в `.codex_config` (см. [Переменные конфигурации](#переменные-конфигурации)), или
   - Экспортируйте `OPENAI_API_KEY` в шелле — внешний ключ всегда побеждает.

3. **Запуск** из любого каталога проекта:

       icodex                      # запустить Codex, изолированно для текущего проекта
       icodex -- exec "..."        # всё после -- передаётся в codex дословно

## Команды

    ./icodex.sh                 # запустить codex в изолированном окружении (по умолчанию)
    icodex                      # то же, когда ~/.local/bin в PATH
    ./icodex.sh --full-access   # запуск с полностью открытой файловой песочницей (предупреждает)
    ./icodex.sh --proxy http://p:8080 -- exec "..."   # через прокси, аргументы — в codex
    ./icodex.sh --router framework-glm            # модель + провайдер из пресета на один запуск (см. ниже)
    ./icodex.sh --no-proxy      # пропустить прокси для этого запуска
    ./icodex.sh --install       # скачать закреплённый бинарь + создать симлинк icodex
    ./icodex.sh --update        # обновить и пере-закрепить только бинарь codex
    ./icodex.sh --clear         # удалить сохранённый файл конфига (.codex_config)
    ./icodex.sh --version       # версии icodex + codex
    ./icodex.sh --help          # полный список флагов
    ./icodex.sh --run-task <topic> <task-id>  # один проверенный task через App Server
    ./icodex.sh --orchestrate <topic>         # первый и следующие task локального маршрута

Всё после первого не-флагового аргумента (или после `--`) передаётся прямо в `codex`.
На `--install`/`--update` симлинк `icodex` создаётся в `ICODEX_LINK_DIR`. `--install` и
`--update` качают только бинарь Codex. `--update` сначала определяет latest release; если
эта версия уже совпадает с установленным stamp и lockfile pin, архив не скачивается,
извлечение не запускается, lockfile не перезаписывается. Когда есть новая версия,
`--update` печатает каждую стадию сети/установки с прогресс-баром скачивания curl. Плагин
Superpowers и скиллы едут через git и обновляются только мейнтейнерскими скриптами.

### Маршрутизация модели (`--router`)

`--router <preset>` запускает codex с другой моделью и/или провайдером на один запуск,
не редактируя ни один конфиг. Пресеты живут в `.codex-isolated/router.toml`
(git-ignored; начните с tracked `router.toml.example`):

```toml
[presets.framework-glm]
model = "ollama-glm-5-3-cloud"
model_provider = "framework_gpu"

[presets.framework-glm.providers.framework_gpu]
base_url = "https://homelab.ikeniborn.ru/v1"
env_key = "ICODEX_FRAMEWORK_EDGE_TOKEN"
wire_api = "responses"
```

Выбранный пресет применяется как одноразовые `-c` override в командной строке codex, поэтому
маршрутизированный запуск не меняет ни `config.toml` проекта, ни общий шаблон. Пресет может
ссылаться на провайдера, уже описанного в `config.toml` (только `model` + `model_provider`),
или определять/переопределять параметры провайдера инлайном через вложенную таблицу
`providers.<id>`. Секреты остаются в переменных окружения: `env_key` имя переменной
(задайте её в `.codex_config`), и icodex громко падает при запуске, когда переменная
`env_key` провайдера не установлена. Без `--router` используется модель по умолчанию из
`config.toml` без изменений.

> **Провайдер Framework GPU — ограничение многоходового чата (проверено 2026-10-22,
> codex 0.163).** `/v1/responses` Framework отвечает на первый ход, а затем отвергает
> реплей истории, который codex шлёт на каждом следующем ходу:
> `"input contains an unsupported field"` (`param: input`) — Framework отказывается
> принимать поля `status`, `annotations` и `logprobs` внутри реплеенных assistant-итемов,
> хотя сам возвращает ровно эти поля в собственных ответах. Одноходовая работа
> (`codex exec` без истории) проходит; интерактивный TUI-чат через `framework_gpu` падает
> со второго сообщения. У codex нет клиентского переключателя, чтобы вырезать эти поля
> (`wire_api = "chat"` удалён), поэтому чинить нужно адаптер Responses на стороне
> Framework. До исправления используйте для многоходового чата провайдер OpenAI или
> другой совместимый эндпоинт.

## Маршрутизируемые профили задач

Маршрутизируемая работа отделяет общую policy от решения для конкретного репозитория.
Единственный общий registry находится в `.codex-isolated/profiles/registry.yaml`; home
подключает каталог `.codex-homes/<проект>-<хеш>/profiles` симлинком на
`.codex-isolated/profiles`, где находится registry. Для topic
в целевом репозитории единственным manifest остаётся
`<target-repository>/docs/profiles/<topic>.yaml`; home не хранит policy manifest.

Manifest утверждает профиль и фиксирует hash registry отдельным коммитом в целевом
репозитории. Когда общий registry меняется, manifest репинится вторым, независимым
коммитом. Это делает review каждого изменения policy явным и не смешивает утверждение
локальной задачи с обновлением общего набора профилей.

При старте chain скилл `fix-intent` создаёт draft manifest для того же topic до
`check-chain intent`. Bootstrap намеренно содержит одну task:
`intent-profile-selection` покрывает review intent и выбор маршрутизируемого profile.
Manifest становится `approved` только при явном одобрении пользователя вместе с
проверенным intent; до этого runner его не запускает.

После выбора continuation manifest расширяется только по выбранному маршруту. Если
direct-topic hook должен bootstrap отсутствующий manifest, он создаёт утверждённый
direct-work-only manifest, который не входит в full-chain App Server orchestration.
Обычный `expand --route direct` вместо этого добавляет `direct-work` к существующему
valid manifest. Для `full` lifecycle `fix-intent` сначала записывает
`workflow.continuation: full`, затем расширяет утверждённый chain manifest. Helper не
читает intent frontmatter: он проверяет явную full authorization и approved
chain-manifest shape. Фиксированный порядок full task: `intent-profile-selection`,
`spec-design`, `plan-writing`, `implementation`, `result-reconciliation`. Требования к
profile — проверенная policy manifest, а не runtime inference. Будущие context artifact
для spec или plan не добавляются, пока соответствующий artifact не существует и не
отслеживается.

`./icodex.sh --run-task <topic> <task-id>` запускает один task с проверенной split policy:
runner валидирует общий registry и прямой project manifest, а hook принимает только
коррелированное локальное handoff/session evidence. `./icodex.sh --orchestrate <topic>`
можно запускать и на первом task: оркестратор строит локальный handoff для каждого
следующего task. Обычная интерактивная работа продолжает выполняться на активной parent
model без обязательных `/model` или `/status`. Для подходящих самостоятельных subtasks
parent явно передаёт child agent выбранные `model` и `reasoning_effort`. Hook только
валидирует orchestrated evidence, никогда не выбирает и не меняет model.

Если локального состояния нет, это новый cold run, а не продолжение с другой машины.
Удаление локального состояния безопасно как recovery: снова запустите
`./icodex.sh --run-task <topic> <task-id>` для одного task или
`./icodex.sh --orchestrate <topic>` с первого task. Переносимой истории сессий, export/import
и cross-machine continuation нет.

Ошибки намеренно останавливают запуск с actionable причиной: `dirty` означает, что bytes
registry, manifest или context отличаются от committed HEAD; несвязанные правки worktree
этому не мешают. `hash` требует новый одобренный manifest/repin, `path` — manifest ровно в
`docs/profiles/<topic>.yaml`, `model` — profile из проверенного registry. Не переносите
в home manifest, историю, raw session, cache или временные файлы: `.codex-homes/` полностью
игнорируется git.

## Переменные конфигурации

Настройки, которые нужны на каждом запуске, лежат в файле `.codex_config` в корне проекта
(в git-ignore, `chmod 600`). Начните с шаблона:

    cp .codex_config.example .codex_config
    chmod 600 .codex_config

Файл содержит простые строки `KEY=value`. **Учитываются только ключи с префиксом `ICODEX_`**,
и файл парсится — никогда не `source`-ится — поэтому значения не могут выполнить код.
Приоритет: **встроенные дефолты < `.codex_config` < флаги командной строки**. Любую
переменную ниже можно задать и как обычную переменную окружения.

| Переменная | Эффект | По умолчанию |
|------------|--------|--------------|
| `ICODEX_API_KEY` | Ключ OpenAI API → экспортируется как `OPENAI_API_KEY` (секрет; внешний `OPENAI_API_KEY` побеждает) | — |
| `ICODEX_MODE` | Пресет профиля запуска — задаёт песочницу, одобрение и управляемые права вместе (см. [Режим запуска](#режим-запуска-icodex_mode)) | `full-ask` |
| `ICODEX_SANDBOX` | Точечное переопределение: только файловая песочница — `read-only`, `workspace-write` или `danger-full-access`; приоритетнее `ICODEX_MODE` для поля sandbox | — |
| `ICODEX_APPROVAL` | Точечное переопределение: только политика одобрения — `untrusted`, `on-failure`, `on-request` или `never`; приоритетнее `ICODEX_MODE` для поля approval | — |
| `ICODEX_PERMISSIONS` | Точечное переопределение: только профиль управляемых прав — `dev-safe`, `ssh-on-request` или `none`; приоритетнее `ICODEX_MODE` для поля permissions | — |
| `ICODEX_PROXY` | Ordered comma-separated proxy URLs; selected route exported for Codex | — |
| `ICODEX_NO_PROXY` | Список хостов-исключений через запятую, экспортируется как `NO_PROXY` (например `localhost,127.0.0.1,github.com`) | — |
| `ICODEX_TELEMETRY` | Opt-in telemetry mode: `off`, `otel`, `langfuse` или `both` | `off` |
| `ICODEX_OTEL_ENDPOINT` | Локальный OTel collector endpoint для metadata-only ops metrics/Grafana | `http://127.0.0.1:4318` |
| `ICODEX_OTEL_CREDENTIALS` | Опциональные `user:password` для OTel Basic Auth header (секрет) | — |
| `ICODEX_LANGFUSE_BASE_URL` | Local trusted Langfuse URL для full-fidelity capture в режимах `langfuse`/`both` | — |
| `ICODEX_LANGFUSE_PUBLIC_KEY` | Langfuse public key для local capture layer | — |
| `ICODEX_LANGFUSE_SECRET_KEY` | Langfuse secret key для local capture layer (секрет) | — |
| `ICODEX_CA_FIX` | Обход поломки TLS-доверия curl: `auto` — определяет CA-бандл, который OpenSSL не может декодировать, и направляет curl через отфильтрованную копию; `off` — выключает | `auto` |
| `ICODEX_CA_BUNDLE` | Явный CA-бандл для curl/OpenSSL — экспортируется как `CURL_CA_BUNDLE` / `SSL_CERT_FILE`; пропускает детект | — |
| `ICODEX_REPO` | GitHub-репозиторий, откуда качается бинарь codex | `openai/codex` |
| `ICODEX_LINK_DIR` | Каталог для симлинка `icodex` (ведущий `~/` раскрывается) | `~/.local/bin` |
| `ICODEX_UNAME_S` / `ICODEX_UNAME_M` | Принудительно задать платформу релиз-ассета вместо авто-определения через `uname` | авто |

`ICODEX_NO_PROXY` — это список исключений (стандартная семантика `NO_PROXY`), **не**
выключатель — чтобы пропустить прокси на один запуск, используйте флаг `--no-proxy`.
`./icodex.sh --proxy <urls>` пишет `ICODEX_PROXY` в `.codex_config` (сохраняя другие ключи);
`./icodex.sh --clear` удаляет файл.

Proxy settings accept one URL or a comma-separated list in priority order.
Save two HTTPS candidates; icodex tries the second only if the first fails:

```bash
./icodex.sh --proxy 'https://proxy-one.example:443,https://proxy-two.example:443'
```

Alternatively, set the same value in the ignored `.codex_config`:

```ini
ICODEX_PROXY=https://proxy-one.example:443,https://proxy-two.example:443
```

Use a single HTTPS endpoint with authentication:

```bash
./icodex.sh --proxy 'https://username:password@proxy-one.example:443'
```

Use HTTPS first with an explicit HTTP fallback, or HTTP alone:

```bash
./icodex.sh --proxy 'https://proxy-one.example:443,http://proxy-two.example:8080'
./icodex.sh --proxy 'http://proxy-one.example:8080'
```

These are alternative configurations; each `--proxy` command replaces the saved list.
Use the proxy's actual TLS listener port for `https://`. Changing the scheme of a
plain HTTP listener does not enable TLS. HTTP adds no TLS protection between the
client and proxy; choose two HTTPS endpoints when both routes must protect that link.
Percent-encode reserved characters in credentials, including `@` as `%40` and commas
as `%2C`. For real credentials, edit `.codex_config` with mode 600 to avoid shell history.

Launch with the saved configuration, or bypass proxies for one invocation:

```bash
./icodex.sh
./icodex.sh --no-proxy
```

The list is saved unchanged. Spaces around entries are allowed; empty entries and
invalid URLs are rejected before saving. Encode commas inside credentials as `%2C`.
Supported schemes remain `http`, `https`, `socks4`, `socks4a`, `socks5`, and `socks5h`;
a schemeless URL uses HTTP. SOCKS support still depends on the installed Codex client.

Before network downloads or launch, icodex checks candidates sequentially. Each probe
uses an authenticated tunnel to `https://chatgpt.com/backend-api/wham/accounts/check`
without an account token. It ignores curlrc and bypass rules, verifies TLS, and has
an 8-second deadline (3 seconds to connect). HTTP 401 is expected. The first passing
candidate is selected for this invocation; later candidates are not probed.

HTTP connects directly to the proxy. HTTPS starts a dedicated foreground stunnel child
and gives Codex a local HTTP CONNECT endpoint on `127.0.0.1`. stunnel verifies the
remote certificate chain and DNS name or IP identity. This avoids exposing the HTTPS
proxy scheme to Codex WebSocket clients. Trust selection is `ICODEX_CA_BUNDLE`, then
`SSL_CERT_FILE`, then `CURL_CA_BUNDLE`, then system CA discovery. Invalid explicit
trust settings fail that HTTPS candidate; verification is never disabled.

If stunnel is missing, an interactive Linux invocation offers installation once.
Debian/Ubuntu use `apt-get` with `stunnel4`; ALT uses `apt-get` with `stunnel`;
Fedora/RHEL derivatives use `dnf`; Arch uses `pacman`; openSUSE uses `zypper`;
Alpine uses `apk`. Availability depends on enabled distribution repositories.
Installation requires explicit consent and may request sudo. Native package scripts
can run; icodex does not enable a system stunnel service or add repositories.
APT installation connects directly, ignoring proxy settings for this transaction only.
APT ignores generic, per-host, and automatic HTTP/HTTPS proxy settings through a
temporary configuration. System APT configuration remains unchanged. Other package
managers use host repository settings.
An HTTPS-only network can therefore require manual installation beforehand.
Refusal, installation failure, unsupported installation, or absent TTY skips candidates
requiring the missing executable. HTTP candidates remain available.

If every candidate fails, icodex asks whether to continue directly, with default **No**.
Only an explicit `y` or `yes` allows direct access. Empty input, EOF, refusal, or no TTY
stops the invocation. Consenting to package installation does not authorize direct launch.
Direct fallback and `--no-proxy` clear inherited HTTP/HTTPS/ALL_PROXY variables and their
lowercase variants. Saved settings and the `NO_PROXY` host bypass list remain unchanged.

Each selected stunnel belongs to one invocation. Concurrent launches have separate
stunnel processes, loopback ports, and private configuration directories. Closing one
invocation cleans up its own tunnel without stopping the others. Codex receives an
HTTP loopback proxy URL even when the remote connection uses TLS; this is expected.
Rejected tunnels are stopped before
trying the next candidate. Normal exits and handled INT/TERM clean up the owned child
and private runtime files. PII, telemetry, and profile launches retain their existing
behavior while sharing tunnel cleanup. SIGKILL and host failure cannot guarantee cleanup.
There is no live session migration or automatic direct fallback after launch.
Diagnostics identify candidate number and failure stage without printing credentials.
A passing probe does not guarantee account access or every later model connection.

### Телеметрия

`icodex` поддерживает opt-in hybrid telemetry через `.codex_config`.

- `ICODEX_TELEMETRY=otel` включает metadata-only OpenTelemetry для local collector/Grafana.
- `ICODEX_TELEMETRY=langfuse` включает full prompt/response capture в local trusted Langfuse.
- `ICODEX_TELEMETRY=both` включает оба канала.
- По умолчанию telemetry выключена: `ICODEX_TELEMETRY=off`.

Grafana/OTel не получает prompt/response bodies. Full capture разрешён только для local
trusted Langfuse URL. При `langfuse`/`both` icodex запускает local capture layer, ждёт
локальный provider URL от него и на время telemetry mode пишет managed Codex provider
route в `CODEX_HOME/config.toml`; при `off` managed telemetry regions удаляются. Секреты
OTel/Langfuse храните только в `.codex_config` или окружении, не в tracked files.

> Ключи `ICODEX_IWIKI_*` настраивают MCP-сервер iwiki. Для Git binding нужен
> `ICODEX_IWIKI_BASE_DIR`; PostgreSQL binding задаётся как `[storage] type = "postgres"`
> в проектном `.iwiki.toml` и требует секрет `ICODEX_IWIKI_DB_PASSWORD`. Обёртка
> Для опциональной shadow-классификации System One в local/dual mode используются
> `ICODEX_IWIKI_SYSTEM1_SHADOW`, `ICODEX_IWIKI_SYSTEM1_BASE_URL` (корень API,
> оканчивающийся на `/v1`), необязательный `ICODEX_IWIKI_SYSTEM1_MODEL`
> (алиас, например `laya-iwiki`), необязательный `ICODEX_IWIKI_SYSTEM1_GUIDANCE`
> (рекомендательное предупреждение при расхождении с явным типом страницы),
> `ICODEX_IWIKI_SYSTEM1_ASSIGN_TYPE` (тип для страниц без `type`),
> `ICODEX_IWIKI_SYSTEM1_DECISION_LOG` (абсолютный путь приватного журнала решений) и секрет
> `ICODEX_IWIKI_SYSTEM1_KEY`. Обёртка передаёт секреты через Codex `env_vars`,
> не записывает их в `config.toml` и не изменяет существующий project binding.
> Hosted streamable HTTP использует
> `ICODEX_IWIKI_REMOTE_URL` и `ICODEX_IWIKI_REMOTE_TOKEN`; binding scope,
> PostgreSQL CAS, storage-specific tools, ограничения lint и code graph описаны
> в `docs/iwiki-mcp-modes.md`.

> При `ICODEX_IWIKI_REMOTE_URL` это отличается от local stdio: icodex добавляет в
> активные agent instructions remote preflight. До первого `wiki_status`, поиска,
> task-ledger или другого wiki-вызова агент читает из project-root `.iwiki.toml`
> только `read`, `write`, `primary`, нормализует имена доменов и вызывает
> `wiki_bind` с полным scope. TOML, пути, `iwiki_id` и секреты не передаются. Нет
> TOML, он невалиден или сервер вернул 403 — scope не угадывается, записи в wiki
> не выполняются, lifecycle остаётся `completion-pending`. Grants bearer token —
> абсолютный максимум прав; `.iwiki.toml` не может их расширить.

На хостах, где curl слинкован со сборкой OpenSSL, не умеющей декодировать все CA в системном
бандле доверия (например ALT Linux, чей бандл содержит GOST-корни, отвергаемые OpenSSL 1.1.1),
curl обрывает весь handshake с `x509_pubkey_decode: unsupported algorithm`, и любой HTTPS-вызов
падает. Сам codex не затронут (он использует rustls со встроенными корнями), но curl-подпроцессы
— да. На каждом запуске icodex определяет это локально (без сети), пишет отфильтрованную копию
бандла без GOST в `.codex-isolated/ca-trust/` и экспортирует `CURL_CA_BUNDLE` / `SSL_CERT_FILE`,
чтобы curl снова работал. Это идемпотентно (кеш по mtime исходного бандла), не трогает системный
trust и ничего не делает на здоровых хостах. Задайте `ICODEX_CA_BUNDLE`, чтобы форсировать
конкретный бандл, или `ICODEX_CA_FIX=off`, чтобы выключить.

### Режим запуска (`ICODEX_MODE`)

Один пресет задаёт песочницу, политику одобрения и профиль управляемых прав вместе:

| `ICODEX_MODE` | Песочница | Одобрение | Управляемые права | `.git` на запись |
|---------------|-----------|-----------|-------------------|------------------|
| `ro` | read-only | on-request | dev-safe | нет |
| `safe` | workspace-write | on-request | dev-safe | да |
| `full-ask` (по умолчанию) | danger-full-access | on-request | ssh-on-request | да |
| `full-auto` | danger-full-access | never (без запросов) | off | да |

`full-auto` — режим «полный, без остановок», эквивалент
`--dangerously-bypass-approvals-and-sandbox`. Точечные ключи `ICODEX_SANDBOX`,
`ICODEX_APPROVAL` и `ICODEX_PERMISSIONS` переопределяют отдельные поля пресета.

### Проверка доступа на запись в `.git`

В каждом **записываемом** режиме icodex выдаёт `".git/" = "write"` в таблице
`:workspace_roots` активного профиля управляемых прав. Это перекрывает read-only
ре-монт, который Codex применяет к `.git/` под `workspace-write`, поэтому `git commit`
работает изнутри песочницы. Именно этот грант создаёт разницу под `workspace-write`
(`safe`); под `danger-full-access` (`full-ask` / `full-auto`) `.git` записываем самой
песочницей, а под `read-only` (`ro`) ничего не записываемо независимо от гранта.

Чтобы проверить грант напрямую — без модели и без сети — выполните запись под той же
песочницей, что применяет Codex, против одноразового репозитория:

```bash
repo="$(mktemp -d)"; git -C "$repo" init -q
home="$(mktemp -d -p "$HOME")"
cp .codex-isolated/config.toml "$home/config.toml"
CODEX_HOME="$home" .codex-isolated/bin/codex sandbox -C "$repo" -P dev-safe --include-managed-config -- sh -c 'echo x > .git/probe && echo WROTE || echo DENIED'
rm -rf "$repo" "$home"
```

С штатным грантом `.git/` это печатает `WROTE`; удалите строку `".git/" = "write"` из
таблицы `:workspace_roots` профиля `dev-safe` — и та же команда напечатает `DENIED`.

> **Приоритет режима с `.codex_config`:** обёртка экспортирует каждый ключ `ICODEX_*`,
> распарсенный из `.codex_config`, поэтому ключ, закреплённый в файле, перекрывает
> одноимённую переменную окружения. Чтобы выбрать режим через окружение (например
> `ICODEX_MODE=safe ./icodex.sh`), убедитесь, что этот ключ не задан в `.codex_config`.

## Песочница и доверие

icodex **безопасен по умолчанию**: каждый запуск пишет эффективную песочницу в конфиг
`CODEX_HOME` проекта. Эффективная песочница разрешается от низшего к высшему приоритету:

1. **Пресет `ICODEX_MODE`** — режим по умолчанию `full-ask` задаёт `danger-full-access`;
   `safe` и `ro` задают `workspace-write` и `read-only` соответственно. См.
   [Режим запуска](#режим-запуска-icodex_mode).
2. **`ICODEX_SANDBOX`** — точечное переопределение только поля sandbox: `read-only`,
   `workspace-write` или `danger-full-access`. Некорректное значение отклоняется с ошибкой.
3. **Флаг `--full-access`** — форсирует `danger-full-access` на один запуск.

`danger-full-access` даёт полный доступ к файловой системе; icodex всегда печатает
предупреждение в stderr, когда он активен. icodex также **авто-доверяет** запущенному
проекту в его конфиге, поэтому Codex не перезапрашивает доверие на каждом запуске.

## Что хранится в git

Только **бинарь codex** скачивается по требованию (закреплён версией + sha256 в
коммиченном `.codex-lockfile.json`); всё остальное едет с репозиторием, поэтому клон готов
к работе офлайн, как только бинарь на месте:

- **Закоммичено** — курируемый шаблон конфига Codex под `.codex-isolated/`: `AGENTS.md`,
  `AGENTS.override.md`, **`config.toml`**, `rules/default.rules` и отдельные
  навыки Superpowers (`.codex-isolated/skills/`, кроме управляемых codex
  `.system/`) и кеш плагина (`.codex-isolated/plugins/cache/*/superpowers/…`). У клона есть
  полный фреймворк скиллов **без установки плагина** — на `--install` качается только бинарь.
- **В git-ignore** — скачанный бинарь (`.codex-isolated/bin/`), секреты
  (`.codex-isolated/auth.json`, `.codex_config`) и всё рантайм-состояние по проектам под
  `.codex-homes/` (сессии, логи, `*.sqlite`).

Правило игнора `.codex-isolated/` — это белый список: игнорируется всё, кроме перечисленных
выше коммиченных файлов, поэтому секреты и рантайм-шум никогда не закоммитятся случайно.

> **Существующим пользователям со своим `config.toml`:** базовый `config.toml`
> отслеживается и работает как **шаблон** — он копируется в каждый `CODEX_HOME` проекта на
> первом запуске. Держите секреты в `.codex_config` или `auth.json`, никогда в `config.toml`.
> Когда вендоренный релиз Superpowers переименовывает свой marketplace, wiring при запуске
> автоматически мигрирует старую identity в каждом существующем per-project `config.toml`
> (переименовывается только единственная однозначная пара таблиц marketplace/plugin
> superpowers; любая неоднозначность падает fail-closed с `marketplace mismatch`).

## Что лежит в home проекта

Когда вы запускаете `icodex`, он собирает home проекта в `.codex-homes/<проект>-<хеш>/`.
Ничего тяжёлого не дублируется: home **ссылается** на общий склад `.codex-isolated/` для
всего, что одинаково во всех проектах, и держит **реальные приватные копии** только того,
что обязано отличаться от проекта к проекту.

| В home | Как подключено | Зачем |
|--------|----------------|-------|
| Скиллы (`skills/`) | симлинк на общий склад | встроенные скиллы (`context-awareness`, `git-workflow`, `html-report`, `intent`, `mermaid-obsidian`) одинаковы везде, поэтому их видит каждый проект; рядом Codex сам управляет своими системными скиллами `.system` |
| Правила команд (`rules/`) | симлинк | политика `rules/default.rules`, которая авто-одобряет безопасные команды (например `git`) и блокирует опасные (например `shutdown`), действует в каждом проекте |
| Плагины, логин, скрипты-хуки (`plugins/`, `auth.json`, `hooks/`) | симлинк | один общий кеш плагинов, один логин и один набор скриптов-хуков на все проекты |
| Глобальные указания (`AGENTS.md`) | копия, ресинк на каждом запуске | несёт инструкции из общего `AGENTS.md`; обновляется при каждом запуске, чтобы правки `.codex-isolated/AGENTS.md` доезжали до уже созданных home, не затирая опциональный блок caveman |
| Рантайм-конфиг (`config.toml`) | копируется один раз, затем синк managed-региона | каждый проект может расходиться; блок между маркерами `# icodex:template-managed` (модель, провайдер, reasoning effort, web search, `[model_providers.*]`) пересинхронизируется из общего шаблона на каждом запуске, поэтому правки шаблона доезжают до существующих home — всё вне маркеров остаётся приватным для проекта и никогда не затирается |
| Сессии, логи, sqlite | создаёт сам Codex, для каждого проекта | история изолирована — два репозитория никогда не делят состояние сессий |

Поскольку общие части — симлинки, правка скилла, правила или глобального `AGENTS.md` в
`.codex-isolated/` вступает в силу при **следующем запуске** каждого проекта — никаких копий
по проектам обновлять руками не нужно. Home, собранный до этой схемы, конвертируется
автоматически при следующем запуске (старая реальная папка `skills/` заменяется симлинком).

Две вещи намеренно остаются вне home: **бинарь** `codex` (запускается напрямую из общего
`bin/`) и **шаблон caveman** (рендерится в `AGENTS.md` на запуске только когда задан
`ICODEX_CAVEMAN_MODE` — см. [`docs/wiki/caveman.md`](wiki/caveman.md)).

## Краткий гид по конфигу Codex

icodex использует два файла конфига:

- `.codex_config` — локальные настройки обёртки: API-ключ, песочница, прокси, репозиторий
  установки, путь симлинка. Этот файл в git-ignore и это правильное место для секретов.
- `.codex-isolated/config.toml` — **шаблон** рантайм-настроек Codex: модель, песочница,
  одобрения, права, плагины, проекты и UI. Он копируется в `CODEX_HOME` каждого проекта
  (`.codex-homes/<id>/config.toml`) на первом запуске; последующие запуски лишь
  переуправляют `sandbox_mode` и доверие к проекту и никогда не затирают ваши правки копии
  проекта — плюс блок между маркерами `# icodex:template-managed`, который пересинхронизируется
  из шаблона на каждом запуске, чтобы настройки модели/провайдера доезжали до существующих home.
  Правьте шаблон, чтобы менять дефолты для *всех* home проектов (ключи модели внутри
  managed-региона) или только для *новых* (всё остальное).

Частые ключи `.codex-isolated/config.toml`:

| Ключ | Простое значение |
|------|------------------|
| `model` | Имя модели по умолчанию, используемой Codex |
| `model_reasoning_effort` | Уровень рассуждений, например `low`, `medium`, `high` |
| `model_provider` | Именованный провайдер из `[model_providers.<name>]` |
| `sandbox_mode` | Файловая песочница: `read-only`, `workspace-write` или `danger-full-access` |
| `approval_policy` | Когда Codex спрашивает перед командами: `untrusted`, `on-request`, `never`; `on-failure` устарел |
| `default_permissions` | Именованный профиль управляемых прав из `[permissions.<name>]` |
| `web_search` | Режим веб-поиска, используемый Codex |
| `[marketplaces.*]` / `[plugins.*]` | Пути marketplace плагинов и включённые плагины |
| `[features]` | Флаги фич, например `multi_agent = true` |
| `[projects."<path>"]` | Настройки доверия к проекту (icodex авто-добавляет запущенный проект) |
| `[tui]` | Настройки терминального UI, например строка статуса |

icodex передаёт `--dangerously-bypass-hook-trust` при запуске, чтобы проверенные встроенные
хуки работали без интерактивного запроса. В текущих версиях Codex постоянного TOML-аналога нет.

Полезные пресеты безопасности запуска:

```toml
# Безопаснее на каждый день: пишем внутри workspace, спрашиваем при риске.
sandbox_mode = "workspace-write"
approval_policy = "on-request"
default_permissions = "dev-safe"

# Полный доступ к ФС, но всё ещё спрашиваем при рискованных действиях.
sandbox_mode = "danger-full-access"
approval_policy = "on-request"
default_permissions = "ssh-on-request"

# Без песочницы и без запросов на одобрение.
# Эквивалент: codex --dangerously-bypass-approvals-and-sandbox
sandbox_mode = "danger-full-access"
approval_policy = "never"
default_permissions = "ssh-on-request"
```

`default_permissions` — это не то же самое, что `sandbox_mode`. Он выбирает один из
именованных управляемых профилей ниже в том же TOML-файле, например `dev-safe` или
`ssh-on-request`. Эти профили описывают разрешённые файлы, запрещённые секреты, доступ к
сети и доступ по SSH. Они важнее всего, когда Codex работает с управляемыми правами или
`workspace-write`.

> `sandbox_mode` в шаблоне — это **стартовое** значение для нового home проекта; на каждом
> запуске icodex переприменяет эффективную песочницу (см. [Песочница и доверие](#песочница-и-доверие))
> в `config.toml` этого home.
