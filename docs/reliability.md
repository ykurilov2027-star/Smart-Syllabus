# Надійність і спостережуваність ПР18

## Архітектурний вибір

Провайдер моделі викликається синхронно через OpenAI-сумісний Gemini-клієнт із `max_retries=0`. Повтори реалізує лише власний gateway. Потоковий режим не використовується, тому окремий idle-таймаут потоку не застосовується; мережевий idle timeout документується як резервний параметр конфігурації HTTP-клієнта.

## Карта залежностей і відмов

| Залежність | Відмова | Виявлення | Поведінка системи | Користувач бачить | Контрольована помилка | Відтворення |
|---|---|---|---|---|---|---|
| Gemini-compatible provider | Timeout/розрив з'єднання | `APITimeoutError`, `APIConnectionError`, HTTP 408/5xx | Обмежені gateway-повтори, jitter, дедлайн, circuit breaker | Повідомлення «тайм-аут/тимчасово недоступно», request_id, дозволений повтор | `timeout`/`unavailable`, retryable | `MOCK_FAILURE_KIND=timeout|unavailable`, `MOCK_FAILURE_RATE=1` |
| Gemini-compatible provider | 429 або перевищення квоти | `RateLimitError`, Retry-After | Повтори з паузою й Respect Retry-After, потім fallback або відмова | Зачекати перед повтором | `rate_limit`, retryable=true | `MOCK_FAILURE_KIND=rate_limit` |
| Gemini-compatible provider | Невірні credentials | `AuthenticationError`, HTTP 401 | Без повторів і budget reserve settlement | Налаштувати провайдера | `auth`, retryable=false | Налаштувати навмисно невірний локальний/remote ключ |
| Gemini-compatible provider | Bad request/provider reject | `BadRequestError`, HTTP 400 | Без повторів і без заміни даними кешу | Виправити текст або конфігурацію | `bad_request`, retryable=false | Mock `MOCK_FAILURE_KIND=...` не дає цього виду; передати відсутній `case_id` для mock |
| Валідація виходу Pydantic | Невалідний JSON/структура | Pydantic або предметна перевірка | Рівно один коригувальний повтор у межах ПР15 | Людська помилка і request_id | `invalid_output`, retryable=false | `MOCK_FAILURE_KIND=invalid_json|mid_stream` |
| Денний бюджет | Виклики/витрати вичерпано | SQLite `llm_daily_usage` | Новий виклик не резервується | Спроба наступного дня | `budget`, retryable=false | Зменшити `BUDGET_DAILY_USD`/`LLM_DAILY_CALL_LIMIT` до нуля |
| SQLite storage | Недоступний файл/lock | `storage.check` або sqlite exception | Без надсилання сирого винятку | Спроба пізніше або перевірка сховища | `unavailable`, retryable=true | Тимчасово заблокувати/змінити `DB_PATH` |
| Сховище результату | Storage conflict/concurrency | `IntegrityError`, revision mismatch | Без іншої ревізії й дубля | Оновити останню версію | `conflict`, retryable=false | Паралельні PUT з однаковим `expected_revision` |
| Файлова система логів | Permission/disk issue | Handler exception при запису | API не показує шлях чи виняток | Загальна помилка сервера | `internal`, retryable=false | Задати недоступний `LOG_FILE` у тестовому середовищі |

## Закритий каталог помилок

| Вид | HTTP | retryable | Retry-After | Людське повідомлення |
|---|---:|---|---|---|
| `validation_error` | 400 | false | Немає | Перевірте позначені поля. |
| `bad_request` | 400 | false | Немає | Сервер відхилив запит. |
| `auth` | 401 | false | Немає | Провайдер не прийняв облікові дані. |
| `not_found` | 404 | false | Немає | Запис не знайдено. |
| `conflict` | 409 | false | Немає | Запис змінено в іншій версії. |
| `invalid_output` | 422 | false | Немає | Не вдалося отримати перевірений результат. |
| `rate_limit` | 429 | true | Так, провайдер або власний ліміт | Тимчасове обмеження частоти. |
| `budget` | 429 | false | Немає | Досягнуто денного ліміту. |
| `internal` | 500 | false | Немає | Запит не вдалося завершити. |
| `timeout` | 504 | true | За наявності | Час очікування моделі вичерпано. |
| `unavailable` | 503 | true | За наявності | Сервіс тимчасово недоступний. |

## Таймаути й повтори

- Спроба: `LLM_TIMEOUT_S`, за замовчуванням 30 с. Реального p95 немає в `docs/measurements.md`, тому значення зберігається конфігураційним; перед production треба замінити 30 с виміряним p95 зі запасом 20–30%.
- Idle: `LLM_IDLE_TIMEOUT_S=10 с`; застосовується для майбутнього потокового режиму/додаткового HTTP-клієнта. Поточний OpenAI chat completion не потоковий.
- Загальний дедлайн: `LLM_TOTAL_TIMEOUT_S=60 с`, обчислюється як `time.monotonic()` і передається усім крокам.
- Повтори шлюзу: `LLM_MAX_RETRIES=2`, тобто максимум 3 звернення до вибраного провайдера. Повтор відбувається лише для `timeout`, `unavailable`, `rate_limit`.
- Пауза: exponential backoff + jitter, після чого повага до `Retry-After`. Повтор не починається, якщо пауза перевищує залишок дедлайну.
- Валідація ПР15: `LLM_VALIDATION_RETRIES=1`, максимум один коригувальний виклик.
- Абсолютна верхня межа для окремого користувацького запиту: `(1 + LLM_MAX_RETRIES) × (1 + LLM_VALIDATION_RETRIES) × fallback_coefficient`, тобто без fallback — 6 викликів із defaults; fallback multiplicator не додає до однієї моделі необмежених викликів.

## Ліміти безкоштовного рівня Gemini

Конкретні RPM/TPM/RPD залежать від моделі, регіону й поточного тарифу облікового запису. Застосунок не маскує їх вигаданими цифрами: виконання контролює власними обмеженнями `LLM_DAILY_CALL_LIMIT`, денним бюджетом і 429 провайдера. До production власник має зафіксувати актуальні RPM/TPM/RPD з Gemini/Google AI Studio quota dashboard у локальній конфігурації й налаштувати власний `RATE_LIMIT_REQUESTS` нижче RPM провайдера.

## Ліміти частоти й concurrency

- Власний ліміт: `RATE_LIMIT_REQUESTS` за `RATE_LIMIT_WINDOW_S` на `X-Owner-ID` або IP. Відповідь `429 rate_limit` з `Retry-After`.
- Семафор провайдера: `LLM_MAX_CONCURRENT`, очікування `LLM_SEMAPHORE_TIMEOUT_S`. Перевищення очікування дає `503 unavailable`, `retryable=true`.
- Денний бюджет: `BUDGET_DAILY_USD` і `LLM_DAILY_CALL_LIMIT` з ПР15 повертають `429 budget`, `retryable=false`.
- Провайдерський 429 відрізняється від власного ліміту; власний ліміт не читає реальну квоту провайдера.

## Circuit breaker

Станове машинне правило: `closed → open → half_open → closed`.

- Вважаються лише `timeout`, `unavailable`, `rate_limit`.
- `auth`, `bad_request`, `invalid_output` не змінюють лічильник.
- Параметри: `CIRCUIT_FAILURE_THRESHOLD`, `CIRCUIT_FAILURE_WINDOW_S`, `CIRCUIT_RECOVERY_S`.
- Стан доступний у `/api/health` без виклику моделі.
- Перехід журналується рівнем WARNING у JSON Lines.

## Сходинки погіршення

1. Основна модель для Gemini-compatible провайдера позначається `main`.
2. Якщо налаштовано `LLM_FALLBACK`, після тимчасової відмови gateway пробує названу запасну модель і позначає `fallback`.
3. Якщо запасної моделі немає або вона відмовила, викликається чесна деградація: порожні списки, `completeness=incomplete`, пояснення та наступний крок, але це не прийнято як успішне вилучення.
4. Детермінований mock залишений для офлайн-тестів і позначений `mock`; він не має видаватися як реальна модель у production.
5. Записаний провайдер позначається `recorded`; кеш — `cache`.

Неприйнятні сходинки: не приховувати помилку як повний результат, не підставляти не перевірені дедлайни/бали, не кешувати помилки й не продовжувати виклики після вичерпання дедлайну або лімітів.

## Кешування

Кешуються лише успішні валідовані відповіді за низької температури (`llm_temperature <= 0`) і налаштованим TTL `CACHE_TTL_S`. Ключ SHA-256 містить модель, версію prompt/schema, temperature/max_tokens, нормалізований текст і `owner_id`.

Не кешуються помилки, невалідні відповіді, зміни з source_text і межі користувача. Влучання позначається `provider_kind=cache`, `cached=true`, не резервує й не списує бюджет моделі. Користувацький повтор у UI надсилає `X-Cache-Bypass=true`. Оновлення/зміна ревізії очищає кеши запису.

## Результат локальної перевірки

Повний офлайн-набір pytest перевіряє власний 429 ліміту, circuit breaker, семафор, кешовий hit/bypass, idempotency, контрольовані provider-помилки й відсутність секретів/user text у JSONL-логах. Реальний Gemini provider не запускалися через відсутність ключа й не видавалися за виміряний p95. Детальний аналіз журналу запускається `python eval/analyze.py`.
