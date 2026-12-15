# HANDOFF — «Редакция | 25 лет стройки» (`stroyka-25let-autopost`)

Последнее обновление: **2026-12-15** (ветка `feature/ai-editorial-v0.1`, Шаг 1 принят для закрытых испытаний · закрыты `R19–R21`, `38/38 OK`).

---

## 2026-12-15 · Ветка `feature/ai-editorial-v0.1` (Шаг 1 · после исправления `R01–R21`)

### Статус и границы
- **Согласованная архитектура:** принята ChatGPT (архитектор и независимый рецензент), реализация — Antigravity / Gemini, владелец и единственный утверждающий — Дмитрий.
- **Ревью №1 (`149c450`):** устранены `R01–R11`, добавлены `tests/test_editorial_review.py` (`11/11 OK`, побайтово).
- **Ревью №2 (`8c06f83`):** устранены `R12–R18` и доп. рекомендации, добавлены `tests/test_editorial_review2.py` (`7/7 OK`, побайтово).
- **Ревью №3 (`610f21c`):** Шаг 1 принят для закрытых испытаний; устранены дополнительные замечания `R19–R21`, добавлены `tests/test_editorial_review3.py` (`3/3 OK`, побайтово).
- **НЕ выполнялось (требует отдельного решения Дмитрия на Шаг 2):** `merge` в `main`, создание платного приложения `stroyka-25let-editor` на Amvera `mia0`, передача секретов, реальные вызовы OpenAI API, публикации в Telegram.
- **Старый workflow `.github/workflows/publish.yml` не изменялся.**

### Что исправлено по итогам ревью №3 (`R19–R21`)
- **R19 (Строгое разделение каналов):** `publish_approved_post()` разрешает исключительно текущий `config.channel_id` (несовпадение утверждённого канала с `CHANNEL_ID`, даже если он совпал с `TEST_CHANNEL_ID`, переводит пост в `AWAITING_APPROVAL` и блокирует отправку). Все тестовые отправки идут исключительно через `publish_to_test_channel()`.
- **R20 (Освобождение блокировки при ошибке подтверждения):** `await message.answer(...)` + `spawn(...)` обёрнуты в `try/except`, гарантированно вызывающий `db.finish_operation()` при таймауте/ошибке, сохраняя приостановку прежнего утверждения.
- **R21 (Отклонение устаревших кнопок ручной сверки):** в `bot.py` (`ed:reconcile`) и `db.py` (`resolve_delivery_unknown(require_attempt_match=True)`) удалена поддержка старого формата `ed:reconcile:<pid>:yes|no` без `delivery_attempt_id`; при наличии `delivery_attempt_id` требуется строгое совпадение.

### Что исправлено по итогам ревью №2 (`R12–R18` + доп. рекомендации)
- **R12 (Безусловная блокировка боевой отправки и `getChat`):** `publish_approved_post()` и `process_due_schedules()` безусловно заблокированы при `ALLOW_MAIN_CHANNEL_PUBLISH=false`; при несовпадении утверждённого канала с текущим `CHANNEL_ID` публикация блокируется с возвратом в `AWAITING_APPROVAL` и требованием нового утверждения; тестовая отправка идёт исключительно через `publish_to_test_channel()`; добавлена функция `verify_distinct_channels_via_telegram()` (сверяет числовые `chat.id` через Telegram `getChat` при старте).
- **R13 (Запрет формирования боевой очереди в тестовом режиме):** при `ALLOW_MAIN_CHANNEL_PUBLISH=false` `approve_post()` отклоняет утверждение (`PermissionDeniedError`), а в `bot.py` скрыты и заблокированы кнопки `approve`, `resched`, `pubnow`.
- **R14 (Блокировка публикации до скачивания и распознавания голоса):** в `pending_input` хранится тройка `(action, post_id, base_version_id)`; в `on_owner_input()` синхронно до первого `await` (до `bot.download()` и `transcribe_voice()`) проверяется актуальность версии и вызывается `db.start_operation(..., suspend_approval=True)`; лок гарантированно освобождается в `finally:`.
- **R15 (Версионность частичной доставки медиа):** схема БД v3 хранит `published_media_version_id` и `published_media_sha256` на посте; `publish_approved_post()` блокирует отправку (`PARTIAL_DELIVERY_MEDIA_MISMATCH`), если у поста есть след частичной отправки медиа от другой версии или другого набора медиафайлов (сброс следа возможен только через явный флаг `clear_partial_media=True` после ручной проверки канала).
- **R16 (Синхронизация архива при ручной сверке):** `resolve_delivery_unknown(delivered=True)` в одной SQLite-транзакции переводит пост в `PUBLISHED` и добавляет запись в `published_archive` (`ON CONFLICT(channel_post_id) DO NOTHING` — без дублей при повторной сверке).
- **R17 (Последовательный перенос слота строго вперёд):** в `ed:resched` вычисляется `anchor = max(now, current_scheduled_at)` и вызывается `service.next_publish_slot(after=anchor)` — перенос никогда не откатывается назад.
- **R18 (Корректная миграция SQLite v1 → v3):** при обновлении старой БД (включая v1 из `149c450`) таблица `api_usage` пересоздаётся с новым ограничением `CHECK` (`unknown_pending_reconcile`) и колонкой `is_estimated`, сохранением всех существующих записей, проверками `PRAGMA integrity_check` и `PRAGMA foreign_key_check`, и установкой `PRAGMA user_version = 3` только после успешной проверки.
- **Доп. рекомендации:**
  1. Каждый пост в `process_due_schedules()` изолирован в `try/except`, чтобы сбой одного материала не блокировал остальные и периодические бэкапы.
  2. Кнопки ручной сверки `DELIVERY_UNKNOWN` привязаны к уникальному `delivery_attempt_id` (`ed:reconcile:<pid>:<attempt_id>:yes|no`).

### Исправления ревью №1 (`R01–R10`, сохранены)
- `R01` изолированный `publish_to_test_channel()`; `R02` централизованная матрица `ALLOWED_FSM_TRANSITIONS` в транзакциях; `R03` запрет `override_channel`; `R04` повторная проверка живых байтов локальных медиа перед отправкой; `R05` `active_op_id IS NULL` + `expected_base_version_id`; `R06` строгий личный чат владельца `is_owner_private()`; `R07` идемпотентность повторного `approve`; `R08` точное сопоставление реакций без `LIKE` с учётом `channel_id`; `R09` сохранение резерва в `unknown_pending_reconcile` при таймаутах/5xx и освобождение только при `ConfirmedNoChargeError`; `R10` открытие карточки из очереди (`ed:open`), мультимодальный анализ фото без подписи, удаление временных голосовых в `finally:`, сохранение URL-источников, предупреждение об отсутствующем `editorial_profile.json`, автобэкап SQLite с ротацией.

### Фактическое покрытие тестами и ограничения
- **Команда:** `python -m unittest discover -s tests -v` (Python 3.12.10, `aiogram 3.13.1`, `aiohttp 3.10.10`).
- **Результат:** **`38/38` тестов `OK`** (2.42s):
  - `tests/test_editorial_v01.py` — **17 тестов**;
  - `tests/test_editorial_review.py` — **11 независимых тестов** ревью №1 (побайтово без изменений);
  - `tests/test_editorial_review2.py` — **7 независимых тестов** ревью №2 (побайтово без изменений);
  - `tests/test_editorial_review3.py` — **3 независимых теста** ревью №3 (побайтово без изменений).
- **Не проверялось на Шаге 1 (намеренно, без расходов и секретов):** реальный транспорт Telegram Bot API (`getChat`, отправка сообщений, `message_reaction_count`), реальные вызовы OpenAI API и сверка актуального прайса в биллинге (стоимость в коде остаётся оценочной), сборка и запуск контейнера на Amvera `mia0`.

### Приватность публичного репозитория
В `.gitignore` исключены `data/`, `*.db`, `*.sqlite*`, `.env*` (кроме `.env.example`), `posts_snapshot.json`, `editorial_profile.json`, `backups/`, `drafts/`, `local_media/`. Локальный архив 15 постов и начальный профиль хранятся вне Git (`C:\AI\Работа\Боты\stroyka-25let-archive\`).

### Следующие шаги (после финальной приёмки ChatGPT и разрешения Дмитрия)
1. Повторная проверка ChatGPT по новому SHA ветки `feature/ai-editorial-v0.1`.
2. Шаг 2 (по отдельному решению Дмитрия): бесплатный `GET /v1/models`, сверка тарифов API, создание отдельного приложения `stroyka-25let-editor` в Amvera `mia0` (тариф `ID=1`, `ALLOW_MAIN_CHANNEL_PUBLISH=false`), загрузка `/data/editorial_profile.json` и `/data/posts_snapshot.json`, контрольный прогон в закрытом тестовом канале.
3. Включение `ALLOW_MAIN_CHANNEL_PUBLISH=true` и первый реальный выпуск в `@stroyka_25let` (рекомендованная тема №1 — продолжение поста `#25` о связке опыта стройки, Revit и ИИ) строго после утверждения Дмитрия.

---

## Историческая справка · GitHub Actions автопостинг (состояние на 30.09.2026)

- Канал: https://t.me/stroyka_25let (публичный). Workflow `.github/workflows/publish.yml` (вт/пт 19:00 Екб + контрольные слоты, исправление `2b2f7f6`): на 15.12.2026 очередь `queue/` пуста, scheduled workflow автоматически отключён GitHub из-за 60 дней неактивности.
