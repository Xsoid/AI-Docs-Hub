# Atomic RAG Index Publication с Гарантией Доступности

## Что Изменилось

- `rag/lite.py build_index` публикует индекс через `tempfile.mkstemp` → `os.fdopen` → `os.fsync` → `os.replace`.
- Предыдущий индекс **не удаляется** до успешной атомарной замены. `os.replace` на POSIX атомарен: читатели всегда видят либо старый, либо новый полный индекс.
- Удалена небезопасная `config.index_path.write_text()` и бэкап-восстановление через неатомарный `write_bytes()`.
- Удалена `config.index_path.unlink()` в начале `build_index` — критично для `watch-project` который использует `reindex=True`.
- Файловый дескриптор от `mkstemp` гарантированно закрывается при любой ошибке (включая fdopen failure).
- Временные файлы удаляются в `except` обработчике.

- **Security invalidation** (new): `search_index` фильтрует chunks из blocked source paths. `read_project_doc` отказывается читать заблокированные источники (PermissionError).

## Почему

Предыдущая реализация писала индекс напрямую через `write_text`. При параллельном чтении (`load_index` → `json.loads`) во время записи читатель мог получить `JSONDecodeError` из-за частично записанного файла.

При `reindex=True` индекс удалялся ДО начала индексации. На время переиндексации поиск был недоступен, а при ошибке — предыдущий рабочий индекс терялся.

Бэкап-восстановление через `write_bytes()` было неатомарным и могло повредить индекс при сбое.

## Эксплуатация

- `make index PROJECT=<project>` — индекс публикуется атомарно.
- `make watch` — watcher использует `reindex=True`; индекс не удаляется до публикации.
- `make watch-all` — то же для всех проектов.
- MCP tool `index_project` — атомарная публикация.
- `search_index` автоматически фильтрует заблокированные источники.
- `read_project_doc` отказывается читать заблокированные источники.

## Проверка

```sh
make test
```

22 теста в `tests/test_index_atomic_write.py`:

- `test_atomic_write_publishes_complete_index` — успешная публикация.
- `test_atomic_write_uses_temp_file` — не использует `write_text`.
- `test_fsync_is_called` — fsync на темповом файле.
- `test_no_index_deletion_on_reindex` — индекс не удаляется до публикации.
- `test_fd_leak_on_fdopen_failure` — fd закрывается при ошибке fdopen.
- `test_concurrent_read_with_atomic_write` — 3 потока (writer + 2 readers), 0 ошибок JSON.
- `test_concurrent_read_detects_non_atomic_write` — negative check: неатомарная запись детектируется.
- `test_previous_index_preserved_on_mkstemp_failure` — бэкап при ошибке mkstemp.
- `test_previous_index_preserved_on_write_failure` — бэкап при ошибке write.
- `test_previous_index_preserved_on_fsync_failure` — бэкап при ошибке fsync.
- `test_previous_index_preserved_on_replace_failure` — бэкап при ошибке replace.
- `test_previous_index_preserved_on_io_error` — общий бэкап при I/O.
- `test_security_invalidated_index_filters_search` — blocked sources фильтруются.
- `test_read_project_doc_rejects_blocked_source` — blocked sources запрещены в read.
- `test_no_backup_file_created` — нет .bak файлов.
- `test_temp_file_cleanup_on_failure` — темп файлы чистятся.
- `test_load_index_raises_on_corrupted_file` — partial JSON → JSONDecodeError.
- `test_load_index_handles_empty_file` — empty file → JSONDecodeError.
- `test_load_index_handles_non_json` — binary → UnicodeDecodeError.
- `test_corrupted_index_recovery_via_reindex` — reindex восстанавливает.
- `test_index_then_search` — index → search интеграция.
- `test_reindex_after_update` — reindex обновляет индекс.

## Документация

- `docs/standards/rag-policy.md` — обновлены разделы Atomic Publication, Security Invalidation, Corrupted Index Recovery.

## Follow-Up

Issue #19 (межпроцессная сериализация индексации) — блокировка от конкурентных процессов, не от атомарности записи.
