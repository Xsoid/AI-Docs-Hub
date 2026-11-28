# Atomic RAG Index Publication с Гарантией Доступности

## Что Изменилось

- `rag/lite.py build_index` теперь публикует индекс через `tempfile.mkstemp` → `os.fdopen` → `os.fsync` → `os.replace`.
- Предыдущий индекс **не удаляется** до успешной атомарной замены. `os.replace` на POSIX атомарна: читатели всегда видят либо старый, либо новый полный индекс.
- Удалена небезопасная `config.index_path.write_text()` и бэкап-восстановление через неатомарный `write_bytes()`.
- Файловый дескриптор от `mkstemp` гарантированно закрывается при любой ошибке.
- Удалена `config.index_path.unlink()` в начале `build_index` — это критично для `watch-project` который использует `reindex=True`.

## Почему

Предыдущая реализация писала индекс напрямую через `write_text`. При параллельном чтении (`load_index` → `json.loads`) во время записи читатель мог получить `JSONDecodeError` из-за частично записанного файла.

При `reindex=True` индекс удалялся ДО начала индексации. На время переиндексации поиск был недоступен, а при ошибке — предыдущий рабочий индекс терялся.

Бэкап-восстановление через `write_bytes()` было неатомарным и могло повредить индекс при сбое.

## Эксплуатация

- `make index PROJECT=<project>` — индекс публикуется атомарно.
- `make watch` — watcher использует `reindex=True`; индекс не удаляется до публикации.
- `make watch-all` — то же для всех проектов.
- MCP tool `index_project` — атомарная публикация.

## Проверка

```sh
make test
```

13 новых тестов в `tests/test_index_atomic_write.py`:

- `test_atomic_write_publishes_complete_index` — успешная публикация.
- `test_atomic_write_uses_temp_file` — не использует `write_text`.
- `test_fsync_is_called` — fsync на темповом файле.
- `test_no_index_deletion_on_reindex` — индекс не удаляется до публикации.
- `test_fd_leak_on_fdopen_failure` — fd закрывается при ошибке.
- `test_concurrent_read_during_publish` — 3 потока (writer + 2 readers), 0 ошибок JSON.
- `test_security_invalidated_index_not_republished` — секретные файлы исключаются.
- `test_no_backup_file_created` — нет `.bak` файлов.
- `test_load_index_raises_on_corrupted_file` — повреждённый индекс → `JSONDecodeError`.
- `test_load_index_handles_empty_file` — пустой файл → `JSONDecodeError`.
- `test_load_index_handles_non_json` — бинарные данные → `UnicodeDecodeError`/`JSONDecodeError`.

## Follow-Up

Issue #19 (межпроцессная сериализация индексации) — блокировка от конкурентных процессов, не от атомарности записи.
