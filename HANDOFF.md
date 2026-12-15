# HANDOFF — «Редакция | 25 лет стройки» (`stroyka-25let-autopost`)

Последнее обновление: **2026-12-15** (ветка `feature/ai-editorial-v0.1`, Шаг 1 · повторная сдача после независимого ревью №1 `R01–R11`).

---

## 2026-12-15 · Ветка `feature/ai-editorial-v0.1` (Шаг 1 · после исправления `R01–R10`)

### Статус и границы
- **Согласованная архитектура:** Раунды №1–3 (ChatGPT — архитектор и независимый рецензент, Antigravity / Gemini — исполнитель, Дмитрий — владелец и единственный утверждающий).
- **Ревью №1 (`149c450`):** получено 11 замечаний (`R01–R11`) и 11 независимых регрессионных тестов (`test_editorial_review.py`). Все замечания `R01–R10` устранены, тесты добавлены без ослабления условий.
- **НЕ выполнялось (требует отдельного решения Дмитрия после повторной приёмки):** `merge` в `main`, создание платного приложения `stroyka-25let-editor` на Amvera `mia0`, передача секретов, реальные вызовы OpenAI API, публикации в Telegram.
- **Старый workflow `.github/workflows/publish.yml` не изменялся.**

### Что исправлено по итогам ревью №1 (`R01–R10`)
- **R01 (Изолированная тестовая отправка):** добавлен отдельный путь `ChannelPublisher.publish_to_test_channel()`, который не изменяет рабочее утверждение, расписание, статус и `published_archive`. В `EditorialConfig` добавлены проверка `TEST_CHANNEL_ID != CHANNEL_ID` и защитный флаг `ALLOW_MAIN_CHANNEL_PUBLISH=false` по умолчанию.
- **R02 (Централизованная FSM-валидация и ручная сверка `DELIVERY_UNKNOWN`):** введена матрица `ALLOWED_FSM_TRANSITIONS` (`models.py`), проверяемая внутри SQLite-транзакций (`db.py`). Статусы `PUBLISHED`, `PUBLISHING` и `DELIVERY_UNKNOWN` защищены от обычных правок, отклонения и повторного утверждения. Выход из `DELIVERY_UNKNOWN` возможен только через явную ручную сверку владельца (`resolve_delivery_unknown()` / кнопки `ed:reconcile:<id>:yes|no`).
- **R03 (Фиксация утверждённого канала и расписания):** в `publish_approved_post()` запрещено переопределение утверждённого адресата (`override_channel != approved_target_channel` → `PermissionError`), перед отправкой проверяются совпадение `approved_target_channel`, `active_version_id` и `approved_scheduled_at` в транзакции `try_claim_publishing()`.
- **R04 (Живая проверка байтов медиа перед отправкой):** `EditorialDB.verify_version_integrity()` перечитывает актуальные байты всех локальных файлов медиа с диска, сверяет их SHA-256 и пересчитывает `content_sha256` с учётом порядка вложений непосредственно перед отправкой; при расхождении публикация блокируется и пост возвращается в `AWAITING_APPROVAL`.
- **R05 (Блокировка публикации во время редактирования):** `start_operation(..., suspend_approval=True)` атомарно приостанавливает действующее утверждение и блокирует пост при старте правки/генерации фото; `try_claim_publishing()` проверяет `active_op_id IS NULL`; `create_version()` проверяет `expected_base_version_id`.
- **R06 (Только личный чат владельца):** в `editorial/bot.py` введена единая проверка `is_owner_private(user_id, chat)` (`chat.type == 'private'` и `chat.id == owner_tg_id`) на всех командах, callback, сообщениях, предпросмотрах и экспорте; экспорт всегда направляется строго на `OWNER_TG_ID`.
- **R07 (Идемпотентность расписания):** повторное утверждение уже запланированной версии сохраняет прежний `scheduled_at`; перенос времени вынесен в явное действие `ed:resched:<pid>:<vid>` (`allow_reschedule=True`).
- **R08 (Точный учёт реакций без `LIKE`):** в схеме БД v2 добавлена колонка `published_archive.channel_id`; `update_message_reactions()` проверяет точное совпадение `channel_message_id` (с разбором JSON-списка `published_media_ids_json`) и учитывает `channel_id`.
- **R09 (Корректный оценочный бюджет):** разделены подтверждённые неоплаченные ошибки (`ConfirmedNoChargeError` на HTTP `400/401/403/404/422` → освобождение резерва) и неопределённый результат (таймауты, сетевые сбои, HTTP `5xx` → статус `unknown_pending_reconcile` с **сохранением** консервативного резерва). Добавлены `max_output_tokens`, `max_prompt_chars` и явный флаг `is_estimated=1`. В UI и документации стоимость честно обозначена как оценочная; рекомендуется дополнительно выставить жёсткий лимит в OpenAI Dashboard.
- **R10 (Функциональные улучшения):**
  - повторное открытие карточки любого материала из очереди (`ed:open:<post_id>`) и ручное управление `DELIVERY_UNKNOWN` после перезапуска;
  - мультимодальный анализ фотографии без текстового комментария автора (`image_bytes_list` → `input_image` в `Responses API`);
  - гарантированное удаление временного голосового файла `voice_*.ogg` в `finally:` сразу после расшифровки;
  - извлечение URL-источников (`annotations` / `url_citation`) из `Responses API` и сохранение в `memory_items(category='source')`;
  - явное предупреждение в лог и владельцу при отсутствующем `editorial_profile.json`;
  - периодическое резервное копирование SQLite в `scheduler_loop` (`maybe_run_periodic_backup()` с интервалом `BACKUP_INTERVAL_HOURS=24` и ротацией `BACKUP_KEEP_COUNT=7`).

### Фактическое покрытие тестами и ограничения
- **Команда:** `python -m unittest discover -s tests -v` (Python 3.12.10, `aiogram 3.13.1`, `aiohttp 3.10.10`).
- **Результат:** **`27/27` тестов `OK`** (2.47s):
  - `tests/test_editorial_v01.py` — **16 тестов** (7 таблиц SQLite v2 `DELETE` mode, бэкап и ротация, импорт архива, 3 режима, vision-цикл до 2 попыток, Nano Banana/Flow промпты, длинные посты `>1024` и защита `>4096`, голосовые правки и `scope`, аннулирование утверждения, антидубли, права владельца, восстановление после рестарта и 15-мин политика, частичный сбой `MEDIA_SENT` и `DELIVERY_UNKNOWN`, лимит бюджета с сохранением публикации/своих медиа, `ALLOW_MAIN_CHANNEL_PUBLISH=false`, ручная резолюция `DELIVERY_UNKNOWN`, channel-scoped реакции, фото без текста, сохранение URL-источников, `ConfirmedNoChargeError`, `ed:open` и одновременная работа планировщика с фоновой правкой);
  - `tests/test_editorial_review.py` — **11 независимых регрессионных тестов** от ChatGPT (включены без изменений и ослаблений).
- **Не проверялось на Шаге 1 (намеренно, без расходов и секретов):** реальный транспорт Telegram Bot API, реальные вызовы OpenAI API (`GET /v1/models`, `Responses`, `Images`, `Transcribe`), сборка и запуск контейнера на Amvera `mia0`.

### Приватность публичного репозитория
В `.gitignore` исключены `data/`, `*.db`, `*.sqlite*`, `.env*` (кроме `.env.example`), `posts_snapshot.json`, `editorial_profile.json`, `backups/`, `drafts/`, `local_media/`. Локальный архив 15 постов и начальный профиль хранятся вне Git (`C:\AI\Работа\Боты\stroyka-25let-archive\`).

### Следующие шаги (после повторного ревью ChatGPT и разрешения Дмитрия)
1. Повторное ревью ветки `feature/ai-editorial-v0.1` и PR со стороны ChatGPT.
2. Шаг 2 (по отдельному решению Дмитрия): бесплатный `GET /v1/models`, создание отдельного приложения `stroyka-25let-editor` в Amvera `mia0` (тариф `ID=1`, `ALLOW_MAIN_CHANNEL_PUBLISH=false`), загрузка `/data/editorial_profile.json` и `/data/posts_snapshot.json`, контрольный прогон в закрытом тестовом канале.
3. Включение `ALLOW_MAIN_CHANNEL_PUBLISH=true` и первый реальный выпуск в `@stroyka_25let` (рекомендованная тема №1 — продолжение поста `#25` о связке опыта стройки, Revit и ИИ) строго после утверждения Дмитрия.

---

## Историческая справка · GitHub Actions автопостинг (состояние на 30.09.2026)

- Канал: https://t.me/stroyka_25let (публичный). Бот и канал задаются секретами репозитория `BOT_TOKEN`, `CHANNEL_ID`.
- Очередь: `queue/N.txt` — текст поста; `queue/media/N/*.jpg` — фото к нему (альбом, порядок по имени файла). Публикуется файл с наименьшим номером.
- Workflow `.github/workflows/publish.yml` (вт/пт 19:00 Екб + контрольные слоты, исправление `2b2f7f6` после инцидента 29.09.2026): на 15.12.2026 очередь `queue/` пуста, scheduled workflow автоматически отключён GitHub из-за 60 дней неактивности.
