# Подключение Ya-Ma к агентам через MCP

1. [Установите ya-mail и подключите ящик](../README.md#1-установите-команду-ya-mail-и-подключите-ящик) под тем же пользователем, от которого работает агент. Проверьте список ящиков командой `ya-mail status`.
2. Выберите код клиента из таблицы и выполните, например, `ya-mail client-config gemini`. Команда только печатает настройки. В них есть абсолютный путь к Python из установки Ya-Ma. Пароли и коды подключения туда не входят.
3. Скопируйте результат в пустой файл настроек. Если файл уже есть, добавьте только запись `yandex-mail` в нужный раздел, сохранив остальные настройки и отступы. Не дублируйте ключи. В AstrBot используйте импорт JSON.
4. Перезагрузите конфигурацию клиента, откройте новый личный чат и попросите «Покажи мои подключённые почтовые ящики». Убедитесь, что агент вызвал `list_accounts`.

По умолчанию агент получает **только чтение** через `serve-read`. Для работы с метками, черновиками или отправкой повторите команду с флагом `--full`, например `ya-mail client-config gemini --full`. Замените прежнюю запись. Полный сервер `serve` учитывает права каждого ящика. Для [подтверждения отправки](send-approval.md) можно привязать телефон. Для других операций с подтверждением нужен клиент с поддержкой форм MCP.

## Куда добавить настройки

`~` обозначает домашний каталог пользователя. Предпочитайте личные настройки. Не публикуйте путь к своему окружению в общем репозитории.

| Код | Клиент | Файл или действие |
|---|---|---|
| `hermes` | [Hermes Agent](https://hermesagent.com/docs/user-guide/features/mcp) | `~/.hermes/config.yaml`, раздел `mcp_servers`. Проверка — `hermes mcp test yandex-mail`. |
| `pi` | [Pi](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/mcp.md) | `~/.pi/agent/mcp.json`, раздел `mcpServers`. Проверка — `pi mcp list`. Встроенная поддержка с [0.99.0](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/CHANGELOG.md#0990---2026-09-29). Для более ранней версии обновите Pi или установите [адаптер](https://github.com/nicobailon/pi-mcp-adapter) по его инструкции. |
| `gemini` | [Gemini CLI](https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md) | `~/.gemini/settings.json`, раздел `mcpServers`. Проверка — `gemini mcp list`. |
| `copilot` | [GitHub Copilot CLI](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers) и [Copilot в VS Code](https://code.visualstudio.com/docs/agents/reference/mcp-configuration) | `~/.copilot/mcp-config.json` или `$COPILOT_HOME/mcp-config.json`, раздел `mcpServers`. Проверка — `copilot mcp list`. |
| `cursor` | [Cursor](https://cursor.com/docs/context/mcp) | `~/.cursor/mcp.json`, раздел `mcpServers`. |
| `goose` | [Goose](https://github.com/aaif-goose/goose/blob/main/documentation/docs/guides/config-files.md) | `~/.config/goose/config.yaml`, на Windows — `%APPDATA%\Block\goose\config\config.yaml`. Раздел `extensions`. |
| `openhands` | [OpenHands CLI](https://github.com/OpenHands/OpenHands-CLI/blob/main/openhands_cli/mcp/mcp_utils.py) | `~/.openhands/mcp.json` или `$OPENHANDS_PERSISTENCE_DIR/mcp.json`, раздел `mcpServers`. |
| `kiro` | [Kiro](https://kiro.dev/docs/mcp/configuration/) | `~/.kiro/settings/mcp.json`, раздел `mcpServers`. |
| `droid` | [Factory Droid](https://docs.factory.com/harness/mcp) | `~/.factory/mcp.json`, раздел `mcpServers`. |
| `roo` | [Roo Code, архив](https://roocodeinc.github.io/Roo-Code/features/mcp/using-mcp-in-roo/) | В установленном расширении откройте **Edit Global MCP** или файл проекта `.roo/mcp.json`, раздел `mcpServers`. |
| `junie` | [Junie CLI](https://junie.jetbrains.com/docs/junie-cli-mcp-configuration.html) | `~/.junie/mcp/mcp.json`, раздел `mcpServers`. |
| `astrbot` | [AstrBot](https://docs.astrbot.app/en/use/mcp.html) | **Extensions → MCP Servers → + → Advanced Settings → Import JSON**, затем **Test Connection** и **Save**. [Список разрешённых команд](https://github.com/AstrBotDevs/AstrBot/blob/master/astrbot/core/agent/mcp_client.py) по умолчанию допускает `python` и `python3`. |
| `amp` | [Amp CLI](https://ampcode.com/docs/customize/mcp) | `~/.config/amp/settings.json`, единый ключ `amp.mcpServers` с точкой в имени. |
| `nanobot` | [HKUDS nanobot](https://github.com/HKUDS/nanobot/blob/main/docs/configuration.md#mcp-model-context-protocol) | `~/.nanobot/config.json`, раздел `mcpServers` внутри `tools`. |

**Старый режим Local в VS Code.** В файле проекта `.vscode/mcp.json` используйте верхний ключ `servers`, перенесите из результата `copilot` поля `type`, `command` и `args` записи `yandex-mail`. Copilot CLI этот файл не читает.

**[OpenHands Agent Canvas](https://docs.openhands.dev/openhands/usage/settings/mcp-settings).** Откройте **Customize → MCP Servers → Add custom server → STDIO**. Укажите имя `yandex-mail`, перенесите `command` и каждый элемент `args` отдельной строкой. Нажмите **Test connection**, затем сохраните настройки.

**Контейнер или удалённый агент.** Клиент запускает Python локально через stdio. Установите Ya-Ma и создайте настройки в среде, где выполняется агент. После переноса окружения создайте запись заново. Если доступен только сетевой MCP, используйте [личный HTTPS-сервер с авторизацией](../README.md#подключение-с-телефона-openclaw-и-n8n). У него свои правила доступа, флаг `--full` генератора на него не влияет.

## Готовые интеграции

Для [OpenClaw](../README.md#установка-из-clawhub-для-openclaw) доступен полный плагин из ClawHub. Для [n8n](../README.md#подключение-с-телефона-openclaw-и-n8n) используйте [узлы Ya-Ma и пример расписания](../n8n/README.md). Команда `client-config` им не требуется.
