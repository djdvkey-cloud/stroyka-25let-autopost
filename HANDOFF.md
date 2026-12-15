# HANDOFF — «Редакция | 25 лет стройки» (`stroyka-25let-autopost`)

Последнее обновление: **2026-12-15** (ветка `feature/ai-editorial-v0.1`, Шаг 1 — локальная реализация v0.1).

---

## 2026-12-15 · Ветка `feature/ai-editorial-v0.1` (Шаг 1 · локальная разработка, $0 расходов)

### Статус и границы
- **Согласованная архитектура:** Раунды №1–3 (ChatGPT — архитектор и независимый рецензент, Antigravity / Gemini — исполнитель, Дмитрий — владелец и единственный утверждающий).
- **Выполнено в Шаге 1:** локальная разработка v0.1, автотесты с моками внешних API, подготовка `amvera.yaml`, локальный анализ 15 архивных постов и формирование начального профиля вне Git.
- **НЕ выполнялось (требует отдельного решения Дмитрия на Шаге 2):** `merge` в `main`, создание платного приложения `stroyka-25let-editor` на Amvera `mia0`, передача секретов, реальные вызовы OpenAI API, публикации в Telegram.
- **Старый workflow `.github/workflows/publish.yml` не изменялся** (оставлен нетронутым; GitHub уже автоматически отключил его schedule по неактивности, окончательное отключение в коде — после проверки новой системы).

### Приватность публичного репозитория
Репозиторий `djdvkey-cloud/stroyka-25let-autopost` **публичный**. В `.gitignore` жёстко исключены:
- `data/`, `*.db`, `*.sqlite*`, `.env*` (кроме `.env.example`),
- `posts_snapshot.json`, `editorial_profile.json`, `backups/`, `drafts/`, `local_media/`.
Локальный архив 15 постов и начальный редакционный профиль хранятся только локально вне Git (`C:\AI\Работа\Боты\stroyka-25let-archive\`) и на Шаге 2 переносятся в закрытый том `/data/` Amvera.

### Состав реализации v0.1
- `main.py` — точка входа: инициализация каталогов и SQLite, безопасное восстановление после рестарта (`recover_interrupted_state`), опциональный сид архива из `/data/posts_snapshot.json`, запуск polling (`allowed_updates=["message", "callback_query", "message_reaction_count"]`) и планировщика.
- `editorial/config.py` — типизированная конфигурация из переменных окружения (модели OpenAI `gpt-6.1-terra`, `gpt-image-2.6-flare`, `gpt-image-2.6-sunburst`, `gpt-transcribe`; часовой пояс `Asia/Yekaterinburg`; лимиты `$15/$12/$1.50`; окно опоздания `15` мин).
- `editorial/models.py` — статусы FSM (`IDEA..PUBLISHED/DELIVERY_UNKNOWN`), 3 режима (`autonomous`, `verdict`, `initiative`), категории и scope памяти, детерминированный `content_sha256` (текст + упорядоченные медиа), классификация формата доставки Telegram (`≤1024`, `1025–4096`, `>4096`).
- `editorial/db.py` — 7 таблиц SQLite (`posts`, `post_versions`, `media`, `memory_items`, `published_archive`, `api_usage`, `settings`), `PRAGMA journal_mode=DELETE` (под Amvera NFS), `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=5000`, `schema_version`, уникальность `(post_id, version_no)`, раздельные ID отправленных медиа и текста, `backup_to()` (SQLite Backup API), `export_memory_and_archive()`, гарантированное закрытие соединений.
- `editorial/budget.py` — `BudgetGuard` с `asyncio.Lock`: предварительное резервирование стоимости до вызова API, уточнение факта (`settle`), освобождение при явной ошибке, предупреждение на `$12`, жёсткий стоп-кран на `$15` (при исчерпании платные генерации остановлены, но утверждённые публикации, экспорт и загрузка своих медиа работают).
- `editorial/memory.py` — 4 категории памяти + разделение «правь только этот пост» (`post_only`) и «запомни на будущее / всегда / больше так не делай» (`global`), загрузка базового `editorial_profile.json` отдельно от накопленных предпочтений, идемпотентный импортер `posts_snapshot.json`.
- `editorial/providers.py` — 5 протоколов (`TextProvider`, `SearchProvider`, `ImageProvider`, `VisionProvider`, `SpeechProvider`) и адаптер `OpenAIProviders` поверх `aiohttp` (`Responses API` + `web_search_preview`, `Images API`, `Audio Transcriptions API`, бесплатный preflight `GET /v1/models`).
- `editorial/workflow.py` — `EditorialService` (архитектурно не имеет ссылки на публикатор): 3 режима подготовки, цикл генерации изображения (макс. 2 автопопытки с `VisionProvider`, `flare` по умолчанию, `sunburst` по запросу), подготовка промптов для `Nano Banana` и `Google Flow`, загрузка пользовательских медиа, аннулирование утверждения при любой правке, строгий контроль `owner_tg_id` и персистентные блокировки операций.
- `editorial/publisher.py` — `ChannelPublisher`: атомарный claim `try_claim_publishing`, поддержка длинных постов `1025–4096` (отправка медиа → немедленная запись `published_media_ids` в SQLite → отправка текста), блокировка `>4096`, переход в `DELIVERY_UNKNOWN` при сбое/таймауте без автоповтора, политика опоздания `≤15 мин` (более 15 мин → `AWAITING_APPROVAL` без ночного выпуска), фиксация `message_reaction_count`.
- `editorial/bot.py` — `aiogram 3` интерфейс владельца: мгновенный `callback.answer()` + фоновые `asyncio.create_task`, предпросмотр 1-в-1, кнопки с привязкой к `post_id:version_id`, голосовые и текстовые правки, экспорт памяти и архива.
- `amvera.yaml`, `requirements.txt`, `.env.example` — готовая конфигурация для развёртывания на Amvera `mia0` (`singleton: true`, `persistenceMount: /data`, Python 3.12).

### Выполненные автотесты
Команда: `python -m unittest discover -s tests -v` (`tests/test_editorial_v01.py`) — **12/12 тестов `OK`** (все 12 контрольных сценариев из Раунда №3 + проверка схемы БД/бэкапа/импорта и разделения профиля/клавиатур).

### Следующие шаги (после ревью ChatGPT и разрешения Дмитрия)
1. Независимое ревью PR ветки `feature/ai-editorial-v0.1` со стороны ChatGPT.
2. Отработка замечаний ревью (при наличии).
3. Шаг 2 (по отдельному решению Дмитрия): бесплатный `GET /v1/models` по ключу OpenAI, создание отдельного приложения `stroyka-25let-editor` в Amvera `mia0` (тариф `ID=1`, 512 МБ RAM), загрузка `/data/editorial_profile.json` и `/data/posts_snapshot.json`, контрольный прогон в закрытом тестовом канале.
4. Первый реальный выпуск в `@stroyka_25let` (рекомендованная тема №1 — продолжение поста `#25` о связке опыта стройки, Revit и ИИ) строго после утверждения Дмитрия.

---

## Историческая справка · GitHub Actions автопостинг (состояние на 30.09.2026)

- Канал: https://t.me/stroyka_25let (публичный). Бот и канал задаются секретами репозитория `BOT_TOKEN`, `CHANNEL_ID`.
- Очередь: `queue/N.txt` — текст поста; `queue/media/N/*.jpg` — фото к нему (альбом, порядок по имени файла). Публикуется файл с наименьшим номером.
- Workflow: `.github/workflows/publish.yml`.
  - График: `0 14 * * 2,5` — вторник и пятница, 19:00 Екатеринбурга. Плюс контрольные запуски в тот же вечер `0 16` и `0 18` UTC (21:00 и 23:00 Екб).
  - **Защита от дублей:** публикация только если с начала текущего слота (последние вт/пт 14:00 UTC) в `main` нет коммита «Опубликовано: …».
  - `concurrency: publish-queue` — запуски не идут параллельно; checkout берёт актуальный `main`.
  - Пост с фото: альбом `sendMediaGroup`. Если текст ≤ 1024 символов, он идёт подписью к первому фото; иначе после альбома отдельным `sendMessage`. После успешного альбома сразу коммит «Альбом отправлен: N.txt» (медиа удалены из очереди).
  - После успеха: коммит «Опубликовано: N.txt», файл удалён из очереди.
- Инцидент 29.09.2026 («Палладиум. Обрушение») исправлен в коммите `2b2f7f6` (`--form-string`, защита от дублей, фиксация альбома отдельным коммитом).
- По состоянию на 15.12.2026 очередь `queue/` пуста, а GitHub автоматически отключил scheduled workflow после 60 дней без активности.
