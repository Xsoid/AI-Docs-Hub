# Codebase Memory

Codebase Memory подключается к AI Docs Hub как optional sidecar для структурного анализа исходного кода. Он не заменяет Lite RAG, docs-as-code, project configs, `llms*.txt` или Hub MCP.

## Граница Ответственности

- AI Docs Hub ищет документацию, ADR, runbooks и project policies.
- Codebase Memory ищет symbols, calls, imports, routes, dependencies и blast radius.
- Markdown ADR внутри проекта остается source of truth. `manage_adr` Codebase Memory не используется.
- Hub wrapper разрешает только read-oriented query tools и блокирует `manage_adr`, `delete_project`, `ingest_traces` и прямой `index_repository`.
- Cross-project wildcard не используется без прямого запроса пользователя.

## Локальное Хранение

Hub-managed binary и SQLite cache хранятся только в ignored runtime paths:

```text
storage/runtime/bin/codebase-memory-mcp
storage/codebase-memory/
```

Эти файлы являются derived local artifacts и не коммитятся. Connected project не получает `.codebase-memory/graph.db.zst` или изменения `.gitattributes`: wrapper всегда передает `persistence=false`.

## Установка И Индексирование

```sh
make codebase-memory-install
make codebase-memory-index PROJECT=project-name
make codebase-memory-status PROJECT=project-name
```

Установка скачивает фиксированный архив релиза, проверяет SHA-256 и атомарно заменяет только бинарник. Удалённый installer не запускается. Agent instructions, hooks и конфигурации клиентов не меняются. При сбое рабочий бинарник остаётся на месте.

Чтобы обновить версию, замените номер и контрольные суммы официальных архивов в `scripts/codebase-memory-install`. Поддерживаются macOS и Linux на x86-64 и ARM64.

MCP entry добавляется отдельно через `mcp/codebase_memory_proxy.py --project project-name`. Контур использует `CBM_CACHE_DIR` внутри ignored `storage/`, фиксирует project scope и не публикует mutating tools агенту.

Индексирование explicit-only: `auto_index=false`, `auto_watch=false`. Wrapper разрешает режимы `fast`, `moderate` и `full`, но штатная Make-команда использует `moderate`.

## Использование Из Codex

После полного подключения и перезапуска Codex проект получает отдельный MCP server `codebase_<project>`. Это второй MCP-контур рядом с Hub Docs MCP, а не новый tool внутри `mcp/server.py`.

Используйте:

| Задача | Первый источник |
| --- | --- |
| Документация, ADR, runbooks, policies | AI Docs Hub MCP |
| Symbols, definitions и code snippets | Codebase Memory MCP |
| Calls, imports, dependencies и routes | Codebase Memory MCP |
| Call path и blast radius изменения | Codebase Memory MCP |
| Проверка точного исходного текста или неполного graph coverage | `rg` и чтение source files |

Proxy публикует только read-oriented tools:

- `search_code`, `get_code_snippet`;
- `search_graph`, `query_graph`, `get_graph_schema`;
- `get_architecture`, `detect_changes`, `index_status`;
- `trace_call_path`, `trace_path`.

Если tool call не передает project, proxy добавляет закрепленный project сам. Если передан другой project, proxy отклоняет call. Mutating tools и repository persistence агенту не публикуются.

## Полное Подключение Проекта

Наличие SQLite graph само по себе является только частичным подключением. Состояние `connected` требует трех признаков:

1. graph index существует и отвечает;
2. в `~/.codex/config.toml` есть managed project-scoped MCP server `codebase_<project>`;
3. в project-owned `AGENTS.md` есть managed routing rules.

Allowlisted action `codebase-memory.index` выполняет весь onboarding идемпотентно: создает `.cbmignore`, если его нет, индексирует graph с `persistence=false`, upsert-ит отдельную MCP-запись и managed-блок правил агента, затем обновляет status snapshot. Старую общую запись `codebase_memory` workflow удаляет при миграции.

Routing rules направляют docs/ADR/runbooks в AI Docs Hub, а symbols/calls/dependencies/routes/blast radius — в Codebase Memory. `rg` и source reads остаются fallback при неполном graph coverage. После первого подключения или изменения MCP config необходимо перезапустить Codex: уже открытая сессия не загружает новый MCP server динамически.

Action `codebase-memory.index` настраивает только Codex. Для Claude Code выполните `make claude-mcp-install PROJECT=name`, для Kimi Code — `make kimi-mcp-install PROJECT=name`: команда добавит `codebase_<project>`, если binary установлен и graph построен. Признак `fully_connected` отражает только Codex registration.

## Security Gate

Перед индексированием в root подключенного проекта должен существовать `.cbmignore`. Wrapper проверяет обязательные exclusions для `.env`, secret/token/password/credential paths, cookies, sessions, dumps и private keys.

`.cbmignore` является project-owned source-файлом и должен храниться в самом подключенном проекте. Project config остается локальным binding и не коммитится в Hub. Индекс и binary остаются только в ignored `storage/` Hub.

## Status

`scripts/hub-status` публикует optional component `codebase-memory` с version, cache path, project graphs, `mcp_configured`, `agent_rules_installed` и `fully_connected`. `make codebase-memory-status` сохраняет ignored snapshot в `storage/runtime/codebase-memory`; dashboard читает snapshot и не конкурирует с MCP за SQLite. Indexed graph без MCP/rules отображается как partial/attention и предлагает `Завершить подключение`.

Dashboard показывает этот компонент на `http://localhost:4321/status/` как «Граф исходного кода».

Для диагностики используйте:

```sh
make codebase-memory-status PROJECT=project-name
make hub-status
```

Состояние `indexed`, но `fully_connected=false`, означает, что graph существует, однако MCP config или managed agent rules еще не установлены. Запустите allowlisted onboarding через dashboard или `python3.11 scripts/apply-fix --action codebase-memory.index --project project-name`, затем перезапустите Codex.
