# Техническое руководство Project Files MCP

[Главная страница проекта](../README.md) · [Установка Windows-пакета](../packaging/windows/README.md)

MCP-сервер на Python для поиска, чтения и правки файлов в папках, указанных через `--root`. Gemini Developer Mode подключается по HTTPS через Streamable HTTP с OAuth. Также доступен локальный транспорт `stdio`.

## Операции

- `workspace_info` показывает доступные папки и режим доступа.
- `list_files` показывает дерево до 12 уровней, до 250 записей за запрос через `page_size`.
- `search_text` ищет текст по папке или конкретному файлу (до 100 совпадений через `max_matches`) с потоковым поиском по крупным файлам/сценам (свыше 32 МиБ, до 512 МиБ). Отдельный MCP-инструмент принимает строковые `query` и `glob`, а внутри Code Mode (`run_code` / `query_project`) дополнительно доступны мультизапрос (`query: list[str]`), список шаблонов (`glob: list[str]`), `regex=True` и `exclude` (шаблоны с хвостовыми `/*` и `/**` вроде `Assets/YandexGame/*` или `*/Editor/*` отсекают директории до входа в `os.scandir`, как и в `walk_files`, без повторного `lstat()` подпапок). При `glob="*"` использует **код-первый трёхуровневый обход** без слепых зон (Tier 1: код → прочий текст/данные → Tier 2: `.prefab`/`.unity`/`.asset` → Tier 3: `.meta`/`.mat` → тяжёлые `.anim`/`.gltf`/`.obj`), с адаптивным лимитом добора нижних тиров, когда код уже дал совпадения (Tier 2 до 24 МиБ, Tier 3 до 4 МиБ, `truncated_reason="tier_budget"`), пропускает бинарники (включая `.npz`/`.npy`/веса моделей) и кэш-папки Unity (`Library`, `Temp`, `obj`, `Logs`, `UserSettings`, `Builds`). Ускоряется через zero-copy bytes-префильтр, одночтение известных текстовых файлов до 128 КиБ, переиспользуемый пул потоков и встроенный LRU-кэш на `Workspace` по `(st_mtime_ns, st_size)` (файлы до 256 КиБ, лимит 32 МиБ, автоматический сброс при `apply`/`create_file`/`move_file`), работая с отдельным потоковым бюджетом **256 МиБ** (`MAX_SEARCH_BYTES`) с мягкой остановкой и полем `truncated_reason` (`max_matches`, `tier_budget`, `byte_limit`, `deadline`, `scan_limit`, `file_limit`).
- `read_file` читает файлы в UTF-8 и UTF-16 с BOM (до 600 строк и 64 000 символов за запрос). Для файлов до 8 МиБ возвращает SHA-256 версии файла; для крупных файлов и сцен Unity от **8 до 512 МиБ** автоматически использует потоковое чтение окна строк (`read_only_large: true`) без загрузки файла в память. Поддерживает **отрицательный `start_line`** для чтения с конца файла (например, `start_line=-80`) и позицию для продолжения чтения.
- `query_project` выполняет read-only Python-скрипт в изолированной AST-песочнице (гибридный Code Mode) для обхода нескольких файлов и проектов, поиска и агрегации данных за один вызов. Доступны:
  - навигация и поиск: `list_projects`, `get_project`, `exists(path, kind='', project='')` (`kind`: `''`/`'file'`/`'dir'`), быстрый `walk_files` (поддерживает `glob: str | list[str]` и `exclude`, лимит обхода 200 000 записей), `list_files`, `search_text`;
  - чтение и проверка: `read_file` (включая отрицательный `start_line`), `read_text`, `read_version` (полный текст, `sha256` и число строк), `file_info(path)` (размер, язык и `sha256`), `file_outline(path)` (список объявлений), `read_symbol(path, name)` (текст выбранного объявления) и `check_syntax(path)`. Навигация и проверки поддерживают Python, C#, Lua, JavaScript, TypeScript и JSON. Для Python используется AST, для C#, Lua и JS/TS выполняются быстрые проверки структуры;
  - интроспекция, телеметрия и уведомления: `available_apis()` (активные возможности и лимиты: код до 48 000, вывод до 64 000, чтение до 64 МиБ, поиск до 256 МиБ), `activity_logs(...)`, `activity_stats(...)` и `notify_done(kind='ok', message='')` (мгновенный звуковой сигнал завершения задачи при включённой опции);
  - безопасные модули `re`, `json`, `math`, `fnmatch`, `dict.fromkeys(...)`, `assert` и перехват `AssertionError`/`FileNotFoundError`/`OSError`/`WorkspaceError` внутри `try/except`. Если подключено несколько папок, параметр `project` у самого инструмента можно опустить для кросс-проектного запроса.
- `run_code` — единый Python Code Mode в той же AST-песочнице: объединяет всё read-API `query_project`, пакетные правки файлов (`replace_text`, `batch_replace`, `replace_lines`, `create_file`, `create_directory`, `move_file` под общим `writes`-локом, до 50 операций записи и с глобальным предпросмотром `dry_run=True`), вызовы Unity MCP и диагностики ПК в одном скрипте.
- Внутри `run_code` используйте `include_diff=True` в `replace_text`, `batch_replace` или `replace_lines`, чтобы получить diff вместе с результатом записи. Предпросмотр через `dry_run=True` возвращает diff без записи.
- `replace_text` заменяет точное уникальное совпадение, `batch_replace` применяет до 50 непересекающихся замен атомарно, а `replace_lines` меняет диапазон по номерам строк (лимит правки — до **2 000 строк**). Инструменты проверяют SHA-256 и поддерживают предпросмотр через `dry_run`.
- `create_file` создаёт файл в UTF-8, `create_directory` создаёт папку, а `move_file` переносит или переименовывает файл внутри проекта. Путь назначения должен быть свободен, а родительская папка уже существовать.
- При передаче `--unity-mcp-url` (или включении моста в панели `ProjectFiles.pyw`) дополнительно открываются инструменты для `CoplayDev/unity-mcp`: `unity_list_tools`, `unity_list_resources`, `unity_read_resource`, `unity_run_code` (Code Mode с API `unity.*` и read-only доступом к файлам проекта; до 250 Unity-вызовов за скрипт) и (если не включён `--read-only`) `unity_call_tool`. Внутри `run_code` и `unity_run_code` доступны хелперы:
  - `unity.call_json`, `unity.read_json(..., refresh=False)` и кэши `unity.list_tools(..., refresh=False)` / `unity.read_resource(..., refresh=False)` на время запуска скрипта (read-only вызовы Unity MCP v3.4.13, включая `manage_scene:get_loaded_scenes`, `manage_prefabs:get_hierarchy`, `manage_material:get_material_info`, `manage_packages`, `unity_reflect`/`unity_docs` и полностью read-only батчи, сохраняют `resource_cache`, а мутирующие вызовы и `read_console(action="clear")` сбрасывают его);
  - `unity.batch(calls, stop_on_error=True, parallel=None)` — при наличии на сервере `batch_execute` автоматически пробрасывает батчи чанками по 25 команд за 1 RPC (с `parallel=True` по умолчанию для read-only чанков и откатом на последовательный цикл, если сервер его не поддерживает);
  - `unity.inspect_scene` собирает сведения об объектах и компонентах сцены за один вызов. `unity.read_console_unique` убирает повторы в логах Unity. `unity.ensure_edit_mode` выводит редактор из Play Mode перед правками.
  - `unity.read_resources(uris, as_json=False, include_binary=False, refresh=False, stop_on_error=True, max_concurrency=8)` — конкурентное чтение набора URI с кэшированием и дедупликацией (в `UnityBridge` чтения ресурсов не удерживают общий `asyncio.Lock` на время сетевого I/O). Для массовой инспекции сцены (> 8–10 объектов вместе с компонентами вне `--read-only`/`dry_run`) быстрее один вызов `execute_code`, чтобы не упираться в пошаговую очередь главного потока Unity Editor. В режиме `--read-only` или `dry_run=True` мутирующие вызовы Unity заблокированы.
- Флаг `--code-mode` в `server.py` (переключатель **Только Code Mode** в панели `ProjectFiles.pyw` или `-CodeMode` в `Start-Gemini-MCP.ps1`) оставляет `workspace_info` и `run_code`. При включённых опциях добавляются `unity_list_tools` и `notify_done`. После смены режима нажмите **Sync schema** в Gemini Developer Mode.
- Флаг `--diagnostic-mode` (переключатель **Диагностика ПК** в панели `ProjectFiles.pyw` или `-DiagnosticMode` в `Start-Gemini-MCP.ps1`) включает гибридный режим диагностики ПК без перезапуска сервера:
  - `find_folders` безопасно ищет пути папок на диске (без чтения файлов), пропуская ОС, профили браузеров и директории секретов.
  - `request_folder_access` / `revoke_folder_access` запрашивают через нативное окно подтверждения Windows временный **read-only** доступ к конкретной папке на текущую сессию (по умолчанию 60 мин, с фильтрацией `.env`, `.key`, `.dpapi`, куки и баз паролей) и сразу добавляют её в динамический `ProjectRegistry` без `Sync schema`.
  - `pc_diagnostics` выполняет read-only системные пробы без произвольного shell (`sys_info`, `disks`, `processes`, `ports`, `event_logs`).
  - Внутри `run_code` весь API диагностики доступен через модуль `diag` (`diag.find_folders`, `diag.request_folder_access`, `diag.revoke_folder_access`, `diag.sys_info`, `diag.disks`, `diag.processes`, `diag.ports`, `diag.event_logs`).

Сервер принимает относительные пути и ограничивает файловые операции выбранной папкой. Флаг `--read-only` оставляет просмотр, поиск, чтение файлов и только read-only операции Unity MCP.

## Приложение для Windows

Откройте **Start Project Files MCP.cmd** из Windows-пакета. Добавь одну или несколько рабочих папок, сохраняй связки проектов в **Пресеты** или выбирай ранее использованные пути через поиск в **Истории**, затем нажми **Запустить**. Пока сервер работает, панель показывает плашку несохранённых изменений со счётчиком правок — смена папок, режима доступа и Unity MCP вступает в силу по кнопке **Применить** (`Ctrl+Enter`). Панель поддерживает светлую и тёмную тему, показывает статус сервера, Tailscale Funnel и OAuth-привязки, а историю (до 30 путей), пресеты и выбранную тему хранит в `%LOCALAPPDATA%\GeminiProjectMCP\`.

### Логи ИИ и панель телеметрии

При запуске с флагом `--activity-log` (включён автоматически в `ProjectFiles.pyw`) сервер ведёт двухслойное логирование в `%LOCALAPPDATA%\GeminiProjectMCP\`:

- **Оперативная лента** (`activity-<port>.jsonl`, до 400 записей) — полные детали вызовов для вкладки **Логи ИИ** в панели и `activity_logs()`.
- **Компактный архив телеметрии** (`telemetry-<port>.jsonl`, до 5 000 записей без исходного кода и превью) — сохраняется даже после очистки ленты в UI и питает `activity_stats()` и эндпоинт `/api/telemetry-stats`.

Для каждого вызова фиксируются разбивка времени `timings_ms` (`fs`/`unity`/`diag`/`sandbox`), поэлементный профиль `ops`, затронутые проекты (`projects`), потоковый объём поиска (`search_bytes`), коды ошибок (`error_code`/`error_detail`), связка повторов `retry_of` (окно 90 с для учёта *wasted turns*), раздельные усечения поиска (`search_truncations`: `max_matches`, `tier_budget` и обрывы `limit_cutoffs`) и логические ошибки Unity (`unity_errors`: `isError`, префикс `ERR:`, `success=False`).

Во вкладке **Логи ИИ** сверху отображается сводная панель телеметрии с переключением периода (`Все` / `24ч` / `1ч`), KPI-карточками (**Error rate** с учётом логических ошибок Unity, **p50 / p90**, **Повторы**, **Подсистемы**), кликабельными топами операций и кодов ошибок для фильтрации ленты, а в каждой записи — бейджи проектов, ошибок, повторов и раскрываемая карточка таймингов и операций.

### Звуковое уведомление о завершении работы ИИ

В блоке **Доступ и мосты** включите **Звук завершения ИИ**. Сервер добавит MCP-инструмент `notify_done` и попросит ИИ вызвать его один раз после выполнения задачи и проверок, перед итоговым ответом. Вызов передаёт короткое сообщение и результат `ok`, `warn` или `error`. Сообщение видно в **Логах ИИ**. Встроенный `notify_done()` в `run_code` также доступен.

Из командной строки используйте `--notify-sound` или `-NotifySound`. Можно выбрать **Перезвон**, **Колокольчик** или **Системный** звук. Сигнал по `notify_done` работает и при закрытой панели.

Сервер продолжает работать после закрытия панели. Чтобы выключить доступ, нажми **Остановить**. Если ярлыка нет, запусти `ProjectFiles.pyw` с помощью `.venv\Scripts\pythonw.exe`.

## Gemini Desktop

Подготовьте зависимости через Windows-пакет или установите их в `.venv`. Для постоянной работы используйте один и тот же публичный HTTPS-адрес. Один из способов получить его без собственного домена — Tailscale Funnel. Установите Tailscale для Windows и войдите в свой аккаунт. [Установка Tailscale](https://tailscale.com/docs/install/windows) · [Tailscale Funnel](https://tailscale.com/docs/use-cases/application-testing/share-local-dev-server-with-internet)

В PowerShell из папки сервера запустите MCP со своими папками. Скрипт возьмёт адрес компьютера из Tailscale и выберет файл для сохранения привязки. При наличии другого стабильного адреса укажите его через `-PublicUrl`.

```powershell
.\Start-Gemini-MCP.ps1 -Root "D:\Projects\Site","D:\Projects\Bot"
```

Чтобы дополнительно пробросить локальный `CoplayDev/unity-mcp` (Streamable HTTP, по умолчанию порт `8080`, путь `/mcp`), укажите `-UnityMcpUrl` или включите галочку **Unity MCP (мост)** в окне `ProjectFiles.pyw`. После включения нажмите **Sync schema** в настройках приложения Gemini Developer Mode.

Оставьте эту консоль открытой. В другой консоли один раз включите Funnel:

```powershell
tailscale funnel --bg 8765
```

Если Tailscale установлен вне `PATH`, вызовите `tailscale.exe` по полному пути.

Передавайте в `-Root` одну или несколько папок. В Gemini Desktop откройте **Developer Mode → Choose an app → Create new**, вставьте показанный сервером URL со слэшем `/mcp`, подтвердите подключение и введите одноразовый код из консоли. После привязки выбирайте **Project Files** и указывайте в задаче название разрешённой папки, например «В проекте Bot проверь обработку ошибок». При совпадении имён двух папок укажите полный путь. Новую папку добавляйте локально через `-Root` и перезапускайте сервер. [Developer Mode](https://developers.google.com/connected-apps/mcp/dev-mode/usage)

Несколько аккаунтов Gemini можно подключить к одному HTTPS-адресу. Для каждого аккаунта добавьте приложение, введите текущий **Код привязки** из панели Windows или консоли и нажмите **Продолжить в Gemini**. После подтверждения сервер выдаёт следующий одноразовый код. Отключение приложения в одном аккаунте отзывает его привязку.

Флаг `--auth-state` сохраняет привязки в файле, зашифрованном для текущего пользователя Windows. При перезапуске используйте тот же HTTPS-адрес и файл. Каждая привязка действует 30 дней без обновления токена. Без этого флага привязки хранятся в памяти процесса до восьми часов. Доступ к файлам требует OAuth и работает, пока запущены ПК, туннель и MCP-сервер.

Если стабильный HTTPS-прокси уже настроен, направьте его на `http://127.0.0.1:8765` и передайте его полный адрес с `/mcp` в качестве `--public-url`.

Если Gemini Desktop показывает `Account linking is required`, завершите OAuth в браузере под тем же аккаунтом Google. Когда вкладка **Authentication** покажет **Connected**, вернитесь в Gemini Desktop и выберите сохранённый **Project Files** в **Choose an app**. При первом вызове записи Gemini может запросить отдельное подтверждение.

После обновления сервера выберите сохранённое приложение в **Developer Mode → Tool schemas** и нажмите **Sync schema**, чтобы Gemini увидел новые инструменты. [Обновление схемы](https://developers.google.com/connected-apps/mcp/dev-mode/usage#debug_tool_calls)

## Подключение через stdio

Установите Python 3.12 и зависимости командой `python -m pip install -r requirements.txt`.

Сгенерируйте конфигурацию Antigravity из PowerShell:

```powershell
python -B "C:\Tools\GeminiProjectMCP\server.py" --root "C:\Projects\MyProject" --print-config antigravity
```

Откройте настройки MCP в Antigravity и добавьте запись `project-files` в `mcpServers`. Для Antigravity CLI можно поместить конфигурацию в `.agents/mcp_config.json` рабочего проекта. Клиент сам запустит сервер. [Google Antigravity](https://antigravity.google/docs/mcp/)

Для Claude Code используйте `--print-config claude-code` и добавьте запись в проектный `.mcp.json`, либо зарегистрируйте сервер командой:

```powershell
claude mcp add --transport stdio project-files -- python -B "C:\Tools\GeminiProjectMCP\server.py" --root "C:\Projects\MyProject"
```

Claude Code поддерживает локальный транспорт `stdio`. [Claude Code](https://code.claude.com/docs/en/mcp)

## Проверка

Юнит-тесты можно запустить прямо из лаунчера `ProjectFiles.pyw` кнопкой **Тесты** в верхней панели (или на вкладке **Тесты** с разбивкой по модулям и перезапуском упавших), либо в консоли с цветным итогом **ОК / СБОЙ**:

```powershell
.\Run-Tests.ps1
```

Полезные опции: `.\Run-Tests.ps1 -v` (каждый тест со временем), `.\Run-Tests.ps1 sound unity` (только выбранные модули), `.\Run-Tests.ps1 --slow` (топ-5 самых долгих тестов), `.\Run-Tests.ps1 --sound` (звуковой сигнал по окончании). Классический запуск `python -B -m unittest discover -s tests -v` тоже полностью поддерживается.

Проверки вызывают инструменты через оба MCP-транспорта. Покрыты 3-уровневый `search_text` (списки `glob`, отсечение папок по `exclude` с `/*` и `/**`, bytes-префильтр, одночтение текстовых файлов, переиспользуемый пул потоков, `(mtime, size)` LRU-кэш с инвалидацией, мягкая отсечка по `MAX_SEARCH_BYTES` и крупные сцены), быстрый `walk_files`, `exists`, отрицательный `start_line`, `read_version`, `check_syntax`, `dict.fromkeys`, песочница `query_project`, единый Code Mode (`run_code` с правкой файлов до 2 000 строк, `dry_run`, Unity-хелперами `call_json`/`read_json`/`read_resources`/`batch` с пробросом в `batch_execute`, read-only инвалидацией `resource_cache` и кэшем `list_tools`), флаг `--code-mode`, двухслойная телеметрия (`activity_logs`, `activity_stats`, `/api/telemetry-stats`, `retry_of`, логические ошибки Unity), режим диагностики ПК (`--diagnostic-mode`, `ProjectRegistry` с TTL, `find_folders`, `request_folder_access`, фильтрация секретов и системные пробы), Unity Code Mode (`unity_run_code`) с ограничениями безопасности, лаунчер (`ProjectFiles.pyw` / `launcher_server.py`), предпросмотр, запись, устаревшая версия файла, выбор разрешённой папки, режим только чтения и сохранение OAuth-привязки после перезапуска.

Форма работы с файлами опирается на просмотр инструментов Desktop Commander, а запуск через `stdio` — на схемы Serena и Claude Terminal. [Desktop Commander](https://github.com/wonderwhy-er/DesktopCommanderMCP) · [Serena](https://github.com/oraios/serena/blob/main/docs/02-usage/020_running.md) · [Claude Terminal](https://github.com/LukeLamb/claude-terminal-mcp)
