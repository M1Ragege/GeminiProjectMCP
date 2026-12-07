<h1 align="center">Project Files MCP</h1>

<p align="center">Локальные проекты Windows в Gemini через собственный Tailscale Funnel.</p>

<p align="center">
  <a href="https://github.com/M1Ragege/GeminiProjectMCP/releases/latest/download/Project-Files-MCP-Windows.zip"><strong>Скачать для Windows</strong></a>
  · <a href="packaging/windows/README.md">Установка и подключение</a>
  · <a href="docs/reference.md">Справочник</a>
</p>

![Лаунчер Project Files MCP. Слева видны рабочие папки, справа адрес сервера и статус Tailscale Funnel.](docs/launcher-preview.png)

## Возможности

- **Файлы проекта.** Просмотр структуры, поиск по содержимому, чтение и правка. Можно включить режим **Только чтение**.
- **Лаунчер Windows.** Выбор папок, пресеты, адрес MCP, одноразовые коды привязки и журнал вызовов.
- **Привязки и обновления.** Лаунчер показывает число действующих OAuth-привязок Gemini и проверяет последний релиз GitHub при каждом запуске. Если доступна новая версия, вверху окна появляется плашка с номером версии, списком изменений и ссылкой на релиз.
- **Звук завершения.** ИИ сообщает о результате через `notify_done` после работы и проверок.
- **Gemini через HTTPS.** Tailscale Funnel публикует сервер с OAuth и отдельной привязкой для каждого аккаунта.
- **Локальные инструменты.** Транспорт `stdio` для совместимых клиентов, Code Mode для пакетных операций и опциональный мост к Unity MCP.

## Быстрый запуск на Windows

1. Установите [Python 3.12](https://www.python.org/downloads/windows/) и [Tailscale для Windows](https://tailscale.com/docs/install/windows). Войдите в свой аккаунт Tailscale и включите **MagicDNS** в настройках сети.
2. Распакуйте Windows-архив и запустите **Start Project Files MCP.cmd**. Добавьте рабочие папки в лаунчере и нажмите **Запустить**.
3. Запустите **Enable Tailscale Funnel.cmd** от имени администратора. Если Tailscale запросит подтверждение, завершите его в браузере. После появления статуса **Tailscale Funnel активен** скопируйте свой адрес с `/mcp`. [Настройка Tailscale Funnel](https://tailscale.com/docs/features/tailscale-funnel)
4. Откройте [Gemini → Connectors](https://gemini.google.com/customize/connectors) и нажмите **+ Custom**. Вставьте адрес и нажмите **Next**.
5. Скопируйте **Код привязки** из лаунчера, вставьте его в форму и нажмите **Подключить → Продолжить в Gemini**. Используйте тот же аккаунт Google и нажмите **Connect**, если Gemini покажет эту кнопку.

Если привязка истекла, начните её заново через **+ Custom** и возьмите свежий код. После перезагрузки Windows откройте лаунчер и снова нажмите **Запустить**. [Подробная инструкция и решения частых ошибок](packaging/windows/README.md)

## Запуск из исходников

```powershell
git clone https://github.com/M1Ragege/GeminiProjectMCP.git
cd GeminiProjectMCP
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\pythonw.exe ProjectFiles.pyw
```

Тесты запускаются кнопкой **Тесты** в лаунчере или командой `./Run-Tests.ps1` в PowerShell. Параметры `stdio`, Code Mode, Unity и режим диагностики описаны в [техническом руководстве](docs/reference.md).

## Автор и лицензия

Автор проекта — [M1Ragege](https://github.com/M1Ragege). Исходный код распространяется по [лицензии MIT](LICENSE).
