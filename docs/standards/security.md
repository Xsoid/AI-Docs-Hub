# Security Standard

AI Docs Hub читает локальные проектные файлы, поэтому security policy сфокусирована на secret hygiene и namespace isolation.

## Secret-Looking Paths

Не индексировать и не включать в generated context:

- `.env`, `.env.*`;
- private keys: `*.key`, `*.pem`, `*.p12`, `*.pfx`;
- paths с `secret`, `token`, `password`, `credential`, `cookie`, `session`, `dump`;
- `node_modules`, `.git`, cache, tmp и logs.

## Content Scan

Перед indexing и generated context выполняется scan на:

- private key blocks;
- AWS-like keys;
- GitHub tokens;
- OpenAI-like keys, GitLab tokens и Slack tokens;
- значения в заголовке Authorization Bearer, JWT и строки подключения к БД с паролем;
- JSON и YAML scalar assignments с секретоподобными ключами, включая ключи в кавычках;
- generic `secret`, `token`, `password`, `api_key` assignments. Unquoted call expression, например `password: z.string().min(8)`, и identifier без цифр, закрывающий вызов (`api_key=api_key)`, `session: URLSession)`), считаются кодом, а не значением.

Если scan находит suspicious content, indexing/generated read для этого project должен быть blocked или skipped с warning.

Это эвристика, а не гарантия обнаружения любых секретов. Имена исключённых файлов не ослабляются.

Lite RAG indexing использует режим skip: suspicious source files не читаются в chunks, а список пропусков сохраняется в index security metadata и показывается в status diagnostics.

## Path Safety

Read operations должны использовать safe path resolution относительно project root. Запросы на path traversal или excluded path должны отклоняться.

Skill Intelligence применяет те же exclude, safe path и secret scanning правила. Secret-looking skill content блокирует validation/apply. Запись proposal по умолчанию является dry-run; при `confirm=true` разрешены только exact proposal targets внутри external project root: `.agents/skills/**`, `docs/**` и root `AGENTS.md`. Сам checkout AI Docs Hub запрещен как write target. Перед каждой записью проверяются containment, exclude rules, secret patterns и ожидаемый hash существующего target.

Внешние docs, skills, proposals и audit reports подключенных проектов нельзя сохранять в tracked AI Docs Hub files. Их project-derived copies допустимы только в ignored local storage.

## Namespace Isolation

- Не смешивать project namespaces без прямого запроса пользователя.
- MCP `--project` scope должен запрещать calls в другой project.
- Search output должен показывать project and namespace metadata.

## External Services

Default stack не отправляет project contents во внешние APIs и не использует cloud vector DB.

## Lifecycle Reports

Project Lifecycle stores only local ignored metadata and digests. Review records must not contain external project source snippets, full diff, generated AGENTS content, real absolute project paths or secrets. Secret scan and path safety remain hard invariants; missing optional security tooling is not passed silently.

## Local Decision Engine

The Local Decision Engine accepts only registry-defined bounded metadata. It does not accept prompts, source text, diffs, paths, credentials or arbitrary feature objects. Results distinguish `false` from unavailable, invalid, stale and uncertain outcomes. An abstention never permits an action.

Default rules run locally in shadow mode. A decision cannot make a patch publishable, bypass secret/path scanning, reduce required review, expand a project scope, write a file, execute a command or approve a confirmation. The optional local HTTP adapter accepts only loopback endpoints, ignores proxies, blocks redirects and fails closed on timeout, invalid output or an unavailable backend. Decision cache, metrics and observations stay project-scoped in ignored storage and contain hashes and safe metadata only.

MCP audit соблюдает тот же принцип: в `storage/mcp-audit/` попадают только sanitized allowlisted metadata и bounded агрегаты. Query, source/document content, source paths, snippets, diff, findings evidence, credentials, headers, environment variables и полные exception messages запрещены. Ошибка записи audit не должна менять ответ MCP; retention ограничивает daily JSONL files.
