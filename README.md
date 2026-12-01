# Smart Syllabus / Конспект-Трекер

Локальний односторінковий застосунок для розбору силабуса у дедлайни, теми та бали. За замовчуванням використовується детермінований `mock`; реальний провайдер — OpenAI-сумісний Gemini endpoint або сумісний локальний сервер.

## Запуск у Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
Copy-Item .env.example .env
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --reload
```

Відкрийте `http://127.0.0.1:8000/`. Перевірка стану доступна за `http://127.0.0.1:8000/api/health`.
Тестовий приклад для форми: `intro-course` або `project-course`.

Для mock ключ не потрібен. Щоб викликати Gemini API, задайте в локальному `.env` `LLM_PROVIDER=gemini_compat`, `LLM_MODEL` із доступною назвою моделі та `GEMINI_API_KEY` чи `LLM_API_KEY`. Для іншого OpenAI-сумісного провайдера налаштуйте `LLM_BASE_URL` і модель. Денний бюджет і кількість викликів обмежуються `BUDGET_DAILY_USD` та `LLM_DAILY_CALL_LIMIT`. Не додавайте `.env` чи секрети до репозиторію.

## Інтерфейс ПР17

Інтерфейс — статична односторінкова сторінка, яку віддає той самий FastAPI-сервер. Це не вимагає окремого сервера або CORS і не змінює API-контракт. Сторінка підтримує введення тексту силабуса, очікування і переривання розбору, перегляд структурованого результату, редагування з серверною перевіркою, підтвердження та історію ревізій.

PDF-завантаження не реалізовано: поточний API приймає тільки `source_text`, тому текст із PDF або документа копіюється вручну. Межа довжини завантажується через `GET /api/ui-config` із JSON-схеми моделі входу.

## Надійність ПР18

Gateway застосовує таймаути, обмежені retry, власну частотну межу, семафор, circuit breaker, денний бюджет і кешування детермінованих успішних відповідей. Повний каталог відмов і перевірочні сценарії описані в [docs/reliability.md](./docs/reliability.md).

Основні змінні: `AI_ENABLED`, `LLM_FALLBACK`, `LLM_TIMEOUT_S`, `LLM_IDLE_TIMEOUT_S`, `LLM_TOTAL_TIMEOUT_S`, `LLM_MAX_RETRIES`, `LLM_VALIDATION_RETRIES`, `LLM_MAX_CONCURRENT`, `RATE_LIMIT_REQUESTS`, `RATE_LIMIT_WINDOW_S`, `CIRCUIT_FAILURE_THRESHOLD`, `CIRCUIT_FAILURE_WINDOW_S`, `CIRCUIT_RECOVERY_S`, `CACHE_ENABLED`, `CACHE_TTL_S`.

## API та розробка

- `POST /api/v1/syllabi/parse` — синхронне вилучення за контрактом у [docs/api.md](./docs/api.md).
- `GET /api/v1/syllabi/{record_id}` — читання збереженого структурованого результату.
- `GET /api/health` — health без виклику моделі та без розкриття секретів.
- SQLite і журнал налаштовуються через `DB_PATH` та `LOG_FILE`.
- `python -m pytest` — офлайн-тести використовують mock і тимчасові SQLite-файли; реальний тест запускається лише через `LIVE_TESTS=1 python -m pytest -m live`.
- `python -m eval.run_eval` — три офлайн-прогони кожного прикладу записуються у `eval/runs/`.
- `RECORD_MODE=replay|record|passthrough` налаштовує провайдер `LLM_PROVIDER=recorded`; зберігаються лише записи публічних синтетичних eval-прикладів.

Архітектурні межі та етапи описано в [docs/architecture.md](./docs/architecture.md), ADR — у [docs/adr/](./docs/adr/), робочий backlog — у [docs/backlog.md](./docs/backlog.md).
Реальні вимірювання та поточні обмеження доступу до облікових даних описані в [docs/measurements.md](./docs/measurements.md).
