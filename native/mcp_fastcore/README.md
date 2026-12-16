# mcp_fastcore (Rust / PyO3)

Нативный ускоритель для `GeminiProjectMCP` объединяет несколько функций в `_mcp_fastcore.pyd`.

- **In-process поиск (`search.rs`)**: `grep-searcher` + `grep-regex` + `rayon` без спавна `rg.exe` (BOM-сниффинг UTF-8/UTF-16, пропуск бинарников, параллельные чанки).
- **Индекс Unity GUID и ссылок (`unity_index.rs`)**: параллельный байтовый сканер `.meta` и Unity YAML-ассетов с инкрементальным кэшем `(mtime_ns, size)` и обратным индексом `reverse_refs`.
- **Опциональный C# CST/AST-парсер (`csharp_ast.rs`, Cargo-фича `csharp-ast`)**: встроенный `tree-sitter` + `tree-sitter-c-sharp` с ветвевым разбором `#if`/`#elif`/`#else` и пересчётом UTF-8 колонок. По умолчанию отключён, чтобы чистый Rust собирался на Windows (`x86_64-pc-windows-gnu` + `pyo3/generate-import-lib`) **без** MSVC Build Tools и `gcc.exe`.

## Требования для сборки (только на машине разработчика)

- Rust toolchain (`rustup` + `cargo`):
  - для сборки по умолчанию (чистый Rust: `search` + `unity_index`): достаточно `stable-x86_64-pc-windows-gnu`, компилятор C (`cl.exe`/`gcc.exe`) **не нужен**;
  - для включения фичи `-WithCSharpAst`: нужен MSVC Build Tools или MinGW `gcc.exe`.
- Python 3.11+ в `.venv` проекта
- `maturin` (скрипт `Build-FastCore.ps1` установит автоматически)

## Сборка в `.venv` (Windows)

Запускайте [Build-FastCore.ps1](../../Build-FastCore.ps1) из корня репозитория. Перед ручной заменой загруженного модуля остановите использующие его процессы. Кнопка **Собрать Rust (-Test)** в лаунчере управляет перезапуском сервера.

Чистый Rust (`search` + `unity_index`) + установка готовых Python-колёс `tree-sitter` для C#:

```powershell
.\Build-FastCore.ps1 -Test -InstallTreeSitter
```

Дополнительные опции:
- `.\Build-FastCore.ps1 -Test` — прогоняет Rust-тесты (`cargo test`) и собирает `.pyd` в `.venv`.
- `.\Build-FastCore.ps1 -WithCSharpAst` — включает встроенный C# `tree-sitter` прямо внутрь `_mcp_fastcore.pyd` (требует MSVC/GCC).
- `.\Build-FastCore.ps1 -Toolchain gnu` — явный выбор GNU. Также допустимы `msvc` и `auto`. В автоматическом режиме без `-WithCSharpAst` и без MSVC скрипт выбирает установленный `stable-x86_64-pc-windows-gnu`, если его находит `rustup`.
- `.\Build-FastCore.ps1 -DebugBuild` — сборка без `--release`.
- `.\Build-FastCore.ps1 -Wheel` — дополнительно собирает `.whl` (abi3 для Python 3.11+) в `dist\wheels\` для включения в Windows-релиз (конечному пользователю Rust не требуется).

## Проверка активности

После сборки перезапустите сервер и `ProjectFiles.pyw`. Вызовите `workspace_info`. При автоматическом выборе ожидаются следующие значения.

- `search_backend.backend` → `"rust"` (`MCP_SEARCH_BACKEND=auto|rust|ripgrep|python`)
- `csharp_parser.backend` → `"rust-tree-sitter"` с функцией `csharp-ast`, `"tree-sitter"` при установке Python-пакетов или `"heuristic"` без обоих парсеров (`MCP_CSHARP_PARSER=auto|rust|tree-sitter|heuristic`)
- `unity_index.backend` → `"rust"` (`MCP_UNITY_INDEX_BACKEND=auto|rust|python`)

Поля `search_backend.rust_files_only` и `unity_index.native_batch_resolve` показывают поддержку поиска по файлам без текста совпадений и пакетного разрешения GUID. Список возможностей конкретной сборки можно получить через `_mcp_fastcore.backend_info()` в Python из `.venv`.
