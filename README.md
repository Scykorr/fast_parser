# fast_parser

Локальный сборщик новостей российских государственных СМИ. Это отдельный сервис на ноутбуке: он не обязан работать круглосуточно. При каждом запуске читает то, что сейчас отдают RSS-ленты, сверяет с уже сохранённым и дописывает только новое. Лента хранит последние N записей и историю не отдаёт, поэтому «догнать пропущенное» здесь значит забрать всё доступное окно и отбросить дубли.

Сейчас это версия 0.15.3: сбор RSS, сайтов без RSS (HTML), Telegram и VK, добавление источников по ссылке, управление каталогом, догрузка полного текста, региональный охват, веб с экраном загрузки при старте (одна вкладка, на Windows — только после `/api/health`), рубрики, тональность, риск, события (`event_id`), `/trends`, `digest`, Excel/RAG, checkpoint и расписание. ML — `setup-ml` / `doctor`.

## Что умеет сейчас

- Два каталога. `config/sources.yaml` — 32 федеральных источника: агентства, телеканалы, газеты и органы власти. `config/sources_regional.yaml` — источники по всем 89 субъектам, и в каждом есть хотя бы одно СМИ. У федеральных записей регион пустой. У каждого источника сохранён статус проверки и, где есть, официальный Telegram.
- В сбор попадают только живые ленты: проверка `ok` или `blocked_from_box_verified`. Из них одна выключена настройкой — курсы валют ЦБ. Поэтому рабочих лент меньше, чем источников: у большинства регионов канал только в Telegram, без RSS. Пустые, закрытые антиботом и неподтверждённые остаются в каталоге, но не запрашиваются. С этой машины не открылись RSS МИД, Минобороны, РИА Крым и ЛИЦ: в каталоге у них пометка «нужен российский IP», а новости берутся из публичного превью Telegram.
- Асинхронная загрузка с повторами, паузой между попытками, таймаутом на ленту и условными запросами (`ETag` / `Last-Modified`). Ошибка одной ленты пишется в журнал, остальные продолжают работу.
- Если в ленте только короткий анонс, страница новости догружается, а текст забирается через [trafilatura](https://github.com/adbar/trafilatura).
- Даты приводятся к UTC. Если часового пояса в ленте нет, время считается московским.
- Дедупликация по каноническому URL (без `utm_*`, якоря и лишнего слэша) и по хешу длинного текста внутри одного источника. Одинаковый текст у разных источников сохраняется отдельно: это нужно будущему сравнению публикаций.
- PostgreSQL 16 — основная база: разделы по месяцу публикации, сжатие текста lz4, русский полнотекст и поиск с опечатками. SQLite остаётся для тестов и локальной разработки, если PostgreSQL не поднят. Сырой HTML не хранится.
- Команды: прогон (`run` / `collect`), расписание (`schedule`), кластеризация событий (`cluster`), ежедневная сводка (`digest`), выгрузка Excel (`export-xlsx`), цикл, поиск, архив Parquet, перенос из SQLite, выгрузка JSONL, `export-rag` / `ask` и веб-интерфейс `fast-parser web`.
- Экспорт в RAG: `fast-parser export-rag` режет полные тексты на чанки (JSONL или Parquet) с метаданными и теми же фильтрами, что у ленты. `--incremental` дописывает только новое. `--embeddings` — локальный rubert-tiny2 из extra `ml`. `fast-parser ask` ищет по чанкам на ноутбуке; `--ollama` опционально, по умолчанию выключено.
- Инкремент и дата начала: у каждого источника checkpoint (время / id последней публикации). Повторный запуск забирает только новое. Первый прогон на пустой базе требует `--since YYYY-MM-DD` (или `collector.since` / вопрос в CLI). Расписание: `fast-parser schedule --every 30m` или страница «Настройки» при работающем `web`.
- События: `fast-parser cluster` склеивает похожие статьи в `event_id` (окно ~48 ч, порог в `pipeline.cluster`). В ленте — «ещё N источников» и страница `/events/{id}`; в сводке — число источников; Excel и RAG несут `event_id`.
- Ежедневная сводка: `fast-parser digest --date YYYY-MM-DD` (кластеры/`event_id`, тональность, рубрики, подозрительные; без LLM). Веб `/digest` и автосводка в настройках → `data/digests/`.
- Excel: страница `/export` с формой (период, лимит, фильтры, xlsx/csv); в ленте — «Скачать Excel». CLI: `fast-parser export-xlsx --out news.xlsx --limit 500 --order date --role media`. Листы «Новости», «Сводка», «Словарь полей»; крупные выгрузки — фон в `data/exports/`.
- VK: стены открытых сообществ из каталога (`config/sources_vk.yaml` и поле `vk:` у части федеральных). По умолчанию только публичный HTML, без входа и без сервисного ключа. `fast-parser vk collect` или обычный `collect` / `run` при `vk.enabled: true`.

## Что будет дальше

Дальнейшие этапы, версии и статусы — в [ROADMAP.md](ROADMAP.md). Журнал — в [CHANGELOG.md](CHANGELOG.md). Сейчас версия 0.15.3. Дальше по плану — источники X (Twitter), 0.16.0.

Источники: страница `/sources` (добавить по URL, включить/выключить/изменить/удалить) и CLI `fast-parser sources add|enable|disable|remove|discover|health|list`. Сайты без RSS собираются каналом `html`.

Публичные Telegram-каналы для детектора вбросов лежат в `config/sources_tg_public.yaml` (роль `public` или `media`). На странице «Регионы» видны счётчики RSS / Telegram / VK и ролей СМИ / власть / public.

Два уровня риска, ничего не удаляется: «возможно фейк» (высокий) и «требует проверки» (средний). В ленте — сортировка `sort=risk`, фильтр уровней и вкладка [Подозрительные](http://127.0.0.1:8765/suspicious). Пороги — в `pipeline.risk` или:

```bash
fast-parser process --risk-threshold 0.45 --risk-threshold-review 0.22
fast-parser eval --risk eval/risk_labels.jsonl
```

Повторить цифры качества на ручной выборке из `eval/labels.jsonl`:

```bash
fast-parser eval
```

Рубрики считаются по словам и полю RSS сразу. Тональность и эмбеддинги рубрик требуют extra `ml`. Ставьте их в тот же venv, из которого запускаете `fast-parser` (иначе будет WARNING с путём «чужого» Python):

```bash
fast-parser setup-ml --cpu --yes    # или --cuda при NVIDIA
fast-parser doctor                  # проверить окружение и модели
fast-parser process                 # если статьи уже собраны без тональности
```

Модели: `seara/rubert-tiny2-russian-sentiment` и `cointegrated/rubert-tiny2`, они качаются при `setup-ml` / первом `process` и дальше берутся из кэша Hugging Face. Список рубрик — `config/categories.yaml`. Если уверенность ниже `pipeline.min_confidence`, можно спросить локальную модель: `pipeline.llm.enabled: true` и endpoint вроде `http://127.0.0.1:11434/v1` (Ollama, `qwen3:8b`). По умолчанию этот запасной путь выключен. Без extra `ml` команда `process` всё равно проставляет уверенные рубрики и не падает. Пока тональности нет, лента и `doctor` подскажут: либо пакеты не в этом Python, либо нужен `process`. В вебе — блок «ML-модели» в Настройках.

## Требования

- Python 3.11 или новее.
- Ноутбук с российским IP. Часть сайтов (kremlin.ru, government.ru, redstar.ru и другие) обрывает зарубежные адреса по TLS или отвечает ошибкой. Сборщик такую ошибку логирует и идёт дальше, но сами эти ленты с иностранного IP не наполнятся.
- Запускать из корня репозитория, чтобы нашлись `config/settings.yaml`, `config/sources.yaml` и `config/sources_regional.yaml`.

## Установка

### Windows (PowerShell)

```powershell
cd fast_parser
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -U pip
python -m pip install -e ".[dev]"
```

Если `py` не находится, поставьте Python 3.11+ с python.org и отметьте «Add python.exe to PATH».

Тональность — в тот же активированный venv (`.\.venv\Scripts\Activate.ps1`). Предпочтительно одной командой (она ставит torch с CPU-индекса, extra `[ml]`, качает модели и при необходимости запускает `process`):

```powershell
fast-parser setup-ml --cpu --yes
fast-parser doctor
```

Эквивалент вручную (если нужен контроль шагов):

```powershell
python -m pip install torch --index-url https://download.pytorch.org/whl/cpu
python -m pip install -e ".[ml]" --upgrade-strategy only-if-needed
python -c "import torch; print(torch.__version__); print('cuda', torch.cuda.is_available())"
fast-parser process
```

В версии torch должна быть пометка `+cpu`, а `cuda` — `False`. Если раньше уже стояла сборка с CUDA, перед этими командами уберите её: `python -m pip uninstall -y torch`. Если WARNING про тональность остаётся после установки — почти всегда другой Python: смотрите `fast-parser doctor` (строка Python / venv) и активируйте нужный `.venv`.

Если модели/тесты падают из‑за пути кэша (часто `HF_HOME` на несуществующий диск `D:`), см. раздел «Неполадки» ниже: `fast-parser doctor` и `doctor --fix`.

Обновление уже стоящей копии (например `C:\Programms\fast_parser` или `D:\programms\fast_parser_news`):

```powershell
cd C:\Programms\fast_parser
git pull
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
fast-parser setup-ml --cpu --yes         # если ML ещё не в этом venv
fast-parser collect --since 2026-11-28   # только при первом запуске / догоне
fast-parser schedule --every 2h          # или держите открытым fast-parser web
```

Новые пределы лежат в `config/settings.yaml` (таймауты, параллельность, пауза домена). Если файл у вас свой, эти ключи можно не копировать: в коде те же значения по умолчанию. Хвост полного текста:

```powershell
fast-parser fulltext
fast-parser fulltext --retry-failed --source tass --limit 50
fast-parser doctor   # счётчик статей без полного текста по источникам
```

Повторы: 15 мин → 1 ч → 6 ч → 24 ч (до 5 попыток). В карточке статьи — статус и кнопка «Догрузить текст». Для ТАСС/РИА/РГ и др. — отдельные правила разбора страницы.

Один прогон сбора из этой папки: `.\run.bat` или `fast-parser run`. Пока тональность не посчитана, в журнале будет подсказка с путём текущего Python или просьбой запустить `process`.

### PostgreSQL в WSL

Docker не обязателен. Если он есть, из корня репозитория:

```bash
docker compose up -d
```

Поднимается PostgreSQL 16, пользователь `fast`, пароль `fast`, база `fast_parser`, порт 5432. В `config/settings.yaml` или в окружении:

```bash
export DATABASE_URL=postgresql+psycopg://fast:fast@127.0.0.1:5432/fast_parser
alembic upgrade head
```

Без Docker тот же кластер можно поставить пакетом `postgresql-16` и создать пользователя вручную. Старую SQLite-базу переносит `fast-parser migrate-sqlite --sqlite sqlite:///data/fast_parser.db`.

### WSL2 (предпочтительнее, чем каталог на диске Windows)

Клонируйте репозиторий внутрь файловой системы Linux (`~/src/fast_parser`), а не в `/mnt/c`: так база не упирается в медленный диск Windows.

```bash
cd ~/src/fast_parser
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
python -m pip install -e ".[dev]"
```

Проверка без сети:

```bash
python -m pytest
```

## Настройка

Основной файл: `config/settings.yaml`. Каталоги — снимки проверки от 22 ноября 2026, их лучше не переписывать руками. Отключать ленты и целые источники можно в настройках.

- `sources_file` — федеральный каталог.
- `regional_sources_file` — региональный каталог. Чтобы собирать только федеральные ленты, уберите эту строку или задайте пустое значение.

Переменные окружения перекрывают файл:

| Переменная | Что меняет |
| --- | --- |
| `FAST_PARSER_CONFIG` | путь к `settings.yaml` |
| `FAST_PARSER_SOURCES` | путь к федеральному каталогу |
| `FAST_PARSER_REGIONAL_SOURCES` | путь к региональному каталогу |
| `DATABASE_URL` | строка SQLAlchemy, например `sqlite:///D:/data/fast_parser.db` |
| `LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING` |
| `FAST_PARSER_INTERVAL` | секунды между прогонами в режиме `loop` |
| `FAST_PARSER_FETCH_FULLTEXT` | `1` / `0`, догружать ли текст страницы |

По умолчанию база создаётся в `data/fast_parser.db` рядом с текущим каталогом. Каталог `data/` создаётся сам.

PostgreSQL включается строкой `DATABASE_URL=postgresql+psycopg://fast:fast@127.0.0.1:5432/fast_parser`. Схема: справочники округов, регионов и рубрик, `sources`, `feeds`, `feed_states`, `fetch_logs`, `saved_searches` и `articles` с разделами по месяцу. В статье лежат короткие id источника, региона, округа и рубрики. Уникальность URL проверяет приложение: у секционированной таблицы ключ уникальности обязан включать дату. Колонка `embedding` пустая, pgvector не подключается.

Поиск один и тот же в API, в CLI и в веб-форме. Параметр можно повторить, а соседний `*_not` исключает значение. Период `today`, `24h`, `7d`, `month` считается по дате публикации или по дате сбора (`--date-on collected`). Слова ищутся в заголовке и тексте, только в заголовке (`--title`) или только в тексте (`--body`).

```bash
fast-parser search '"ключевая ставка" OR бюджет -инфляция' --period 30d --category Экономика --category-not Спорт --region-code 77
fast-parser archive --before 2024-01-01 --out data/archive
```

В ленте рядом с каждым значением стоит, сколько статей ему соответствует при остальных условиях. Адрес страницы можно сохранить или отправить. Тот же запрос сохраняется по имени и выгружается в CSV или Parquet. Счётчики отдельно: `GET /api/facets`. Полный список параметров — в OpenAPI на `/docs`. У двенадцати рубрик нет подрубрик; метки, которые пришли в самой ленте, фильтруются полем `tag`.

Какие ленты не качаются:

- `check: empty` — валидный RSS без записей (Sputnik, сайт правительства Крыма);
- `check: antibot` — вместо XML приходит HTML-челлендж (МИД);
- `check: unverified` — лента в этот прогон не подтверждена (Минобороны);
- URL из `collector.skip_feed_urls`. Сейчас там курсы валют ЦБ: лента живая, но это не новости.

Источники только с Telegram лежат в каталоге с `telegram_username`. Роль `media` — редакция, `authority` — орган власти или канал главы региона. Региональные ленты со статусом `ok` собираются вместе с федеральными: 26 региональных RSS и федеральные.

## Telegram

Сбор читает каналы каталога с `check: ok`. Сообщения не отправляются, в каналы клиент не вступает. Между каналами пауза `telegram.pause_seconds` (по умолчанию 3 секунды). Первый заход берёт не больше `first_run_limit` постов, дальше догоняет по последнему id, не больше `catchup_limit`. Пост короче 40 знаков и пост с пометкой рекламы не сохраняется. Ссылка из поста на уже лежащую RSS-статью считается тем же материалом.

Без аккаунта работает публичное превью `t.me/s/<канал>`: видна только последняя страница, глубокой истории нет. С аккаунтом история читается через Telethon.

На ноутбуке, в том числе из WSL:

1. Зайдите на https://my.telegram.org под номером, с которого будете читать. Раздел API development tools. Создайте приложение и скопируйте `api_id` и `api_hash`.
2. В корне репозитория, внутри Linux-файловой системы WSL, а не на `/mnt/c`:

```bash
cp .env.example .env
```

В `.env` две строки, без кавычек и без пробела вокруг `=`:

```bash
TELEGRAM_API_ID=123456
TELEGRAM_API_HASH=ваш_hash
```

3. Поставьте клиент и войдите один раз. Телефон, код и пароль 2FA спрашиваются в терминале и никуда, кроме локального файла сессии, не пишутся.

```bash
python -m pip install -e ".[telegram]"
fast-parser telegram login
```

Сессия: `data/telegram.session`. Её нет в git.

4. Сбор:

```bash
fast-parser telegram collect
```

Только превью, даже если сессия уже есть: `fast-parser telegram collect --preview`. Обычный `fast-parser run` тоже дочитывает каналы, потому что в `config/settings.yaml` стоит `telegram.enabled: true`. Чтобы оставить один RSS, поставьте `false`.

Если Telegram просит подождать дольше 90 секунд, этот канал пропускается до следующего запуска.

## VK (открытые сообщества)

Сбор стен из каталога без входа и без ключа. По умолчанию `vk.use_api: false`: читается публичный HTML (m.vk.com; если страница — только оболочка SPA без постов, берётся официальный виджет сообщества `widget_community.php` по `group_id`). Вежливая пауза — `vk.pause_seconds`. В каталоге у записи нужны `vk.group_id` и `vk.check: ok`.

```bash
fast-parser vk collect
# или вместе с RSS/Telegram:
fast-parser collect --since 2024-11-01
```

Фильтр в ленте и в CLI: `--channel vk`. Ссылка на пост: `https://vk.com/wall-{owner_id}_{post_id}`. Повторный запуск идёт с checkpoint (`vk_cursors`).

Замечание про сеть: с части зарубежных IP m.vk.com отдаёт SPA без постов в HTML — это не обходится. На ноутбуке в России обычно достаточно публичной страницы/виджета. Если пользуетесь VPN, VK из России работает без туннеля: можно исключить `python.exe` из VPN.

### Необязательно: сервисный ключ VK API

Официальный `wall.get` не нужен для обычной работы. Если позже включите `vk.use_api: true`, создайте приложение на [dev.vk.com](https://dev.vk.com/) / [id.vk.com](https://id.vk.com/), возьмите **сервисный ключ** и положите только у себя:

```powershell
# D:\programms\fast_parser_news\.env  (файл в .gitignore)
VK_SERVICE_TOKEN=ваш_сервисный_ключ
```

или в `data/vk_service_token.txt` (тоже не в git). В репозиторий ключ не коммитить.

## Запуск

Один прогон, он же догон с прошлого раза. Сначала пишутся ленты, потом очередь догружает полный текст. Сайт, который несколько раз не ответил, откладывается и не держит прогон. Хвост очереди подхватывает следующий запуск или отдельная команда:

```bash
fast-parser run
# то же: fast-parser collect
fast-parser fulltext
```

То же самое модулем:

```bash
python -m fast_parser run
```

### Дата начала и инкремент

На **пустой** базе нужно явно указать, с какой даты грузить новости — иначе сборщик не начнёт «всё подряд»:

```bash
fast-parser collect --since 2024-11-01
# или в config/settings.yaml: collector.since: "2024-11-01"
# в интерактивном терминале спросит дату, если флаг и конфиг пусты
```

Повторные запуски берут только новое с checkpoint источника (RSS: `etag` / `newest_published_at`; Telegram: курсор id). Уже сохранённые статьи заново не качаются и не прогоняются через полный текст / рубрики / тональность / риск. RSS честно отдаёт только последние N записей ленты — полной истории у неё нет; Telegram-превью догоняет до `--since` с лимитом глубины.

Дата в веб-интерфейсе: страница **Настройки** → поле «Дата начала».

### Расписание

Долгоживущий процесс без лишних зависимостей (пока открыто окно / сессия):

```bash
fast-parser schedule --every 30m
fast-parser schedule --every 2h
fast-parser schedule --every 1d
```

Пересекающиеся прогоны блокируются файлом-локом (`schedule.lock_file`). После каждого прогона обрабатываются новые статьи; если в настройках включён `schedule.export_rag`, делается инкрементальный `export-rag`.

Тот же планировщик крутится внутри `fast-parser web`, пока процесс жив. На странице **Настройки**: интервал, вкл/выкл, время последнего и следующего запуска, статус, дата начала, флаг export-rag, автосводка (время МСК, регионы/рубрики, каталог `data/digests/`).

### Ежедневная сводка

```bash
fast-parser digest --date 2026-11-28
fast-parser digest --date 2026-11-28 --region "Город Москва" --format md
fast-parser digest --category экономика --format html --out data/digests/day.html
fast-parser digest --query "выборы" --ollama   # пересказ только если локальная Ollama запущена
```

По умолчанию дата — вчера до полудня МСК и сегодня после. Без `--ollama` сводка чисто экстрактивная: кластеры по `event_id` (и запасной hash/title), сортировка по числу источников, 1–2 предложения из текста, распределение тональности и рубрик, блок «подозрительные» (possible/review). Страница веба: http://127.0.0.1:8765/digest

### События (кластеризация)

```bat
fast-parser cluster
fast-parser cluster --rebuild
fast-parser cluster --since 2026-11-20 --threshold 0.78
fast-parser cluster --stats-only
fast-parser eval --cluster eval\cluster_pairs.jsonl
```

С `pip install -e ".[ml]"` используются эмбеддинги rubert-tiny2 (заголовок + начало текста); без ml — символьные n-граммы и числа/сущности. Инкремент идёт после `collect`/`process`. Порог завышен намеренно: лучше не склеить разное, чем ошибочно объединить.

Пока окно открыто, старый цикл каждые 15 минут (или `--interval 600`) тоже работает:

```bash
fast-parser loop --interval 900
```

Локальный сайт, та же база. По умолчанию только на этой машине, порт из `web.port` (сейчас 8765):

```bash
fast-parser web
```

При старте браузер открывается **один раз** и только когда `GET /api/health` уже отвечает 200 (на Windows голый TCP-listen недостаточен и давал `ERR_CONNECTION_REFUSED`). Обычно это `/loading` → `location.replace` на ленту в той же вкладке. В консоли и в `logs/browser_open.log` будет строка `Открываю браузер: … (1 раз) pid=…`. `web.bat` / `run.bat` браузер сами не открывают. Флаг `--no-browser` или `FAST_PARSER_NO_BROWSER=1` — только сервер. Если `web` уже запущен — одна вкладка сразу на сайт. Порт занят чужим процессом — сообщение и подсказка `fast-parser doctor`.

На Windows выбранный порт иногда уже занят или зарезервирован системой: `uvicorn` падает с `WinError 10013`. Тогда в `config/settings.yaml` поставьте другой `web.port`. Сейчас в файле стоит `8765`.

Страницы: лента, **тренды** (`/trends`), сводка дня (`/digest`), карточка статьи, источники, покрытие 89 субъектов, статистика, **Настройки**. Кнопка «Собрать сейчас» запускает догон в фоне: в шапке сразу видны прогресс (N из M источников, этап, новые/ошибки) и спиннер; повторный запуск не стартует, пока идёт сбор (в т.ч. от планировщика/CLI). Во время сбора лента, фильтры, карточки и `/trends` остаются отзывчивыми (отдельный поток, SQLite WAL, короткие транзакции записи). JSON: `/api/collect/status`. Схема API: http://127.0.0.1:8765/docs

### Тренды

http://127.0.0.1:8765/trends — графики по дням (недели при длинном периоде): тональность, рубрики, риск, вбросы, события; топ регионов и тепловая таблица. Фильтры как в ленте; клик по точке/ячейке открывает ленту. Выгрузка: `/trends.csv`, `/trends.xlsx`, JSON `/api/trends`. Агрегаты SQL (порядка секунды на 200k статей). Графики офлайн (локальный uPlot).

### Планировщик задач Windows (ноутбук не всегда включён)

Если ноутбук выключен, долгоживущий `schedule` / `web` не крутится. Альтернатива — Планировщик заданий Windows: при включении машины один прогон догонит с последней точки.

1. Создайте задачу «При входе в систему» или по расписанию.
2. Программа: `D:\programms\fast_parser_news\.venv\Scripts\fast-parser.exe`
3. Аргументы: `collect` (checkpoint уже в базе; `--since` только при первом запуске на пустой БД)
4. Рабочая папка: `D:\programms\fast_parser_news`

```powershell
cd D:\programms\fast_parser_news
.\.venv\Scripts\Activate.ps1
fast-parser collect
```

Сводка в терминале: источники, ленты в сборе, статьи, последние ошибки, разбивка по федеральным округам и по всем субъектам:

```bash
fast-parser stats
```

Выгрузка в Excel (форма в вебе `/export` или CLI; потоковая запись на больших объёмах):

```bash
fast-parser export-xlsx --out data/news.xlsx
fast-parser export-xlsx --out data/moscow.xlsx --region "Город Москва" --limit 500 --order date
fast-parser export-xlsx --out data/news.xlsx --role media --role authority --format csv
fast-parser export-xlsx --out data/news.xlsx --fulltext yes --fake-view suspicious --also-csv
```

В файле три листа: **Новости**, **Сводка** (параметры выгрузки) и **Словарь полей**. Читается так: `pandas.read_excel("news.xlsx", sheet_name="Новости")`. В ленте — «Скачать Excel» открывает форму с текущими фильтрами.

Выгрузка уже собранного текста в JSONL:

```bash
fast-parser export --out data/articles.jsonl
```

Чанки для локального RAG (фильтры как у ленты; инкремент и эмбеддинги по желанию):

```bash
fast-parser export-rag --out data/rag/chunks.jsonl
fast-parser export-rag --out data/rag/chunks.jsonl --incremental
fast-parser export-rag --out data/rag/chunks.parquet --fulltext yes --fake-view hide
# с векторами, только если установлен extra ml:
fast-parser export-rag --out data/rag/chunks.jsonl --embeddings
```

Вопрос к чанкам на ноутбуке. Ollama не вызывается, пока не укажете флаг:

```bash
fast-parser ask "Что пишут про бюджет?" --chunks data/rag/chunks.jsonl
fast-parser ask "Что пишут про бюджет?" --chunks data/rag/chunks.jsonl --ollama
```

На Windows PowerShell те же команды после активации `.venv`.

Пример конца прогона:

```text
Прогон завершён
  ленты: 25, успешно: 22, без изменений: 1, пустые: 0, ошибки: 2
  записи: получено 480, новых 17, дублей 463, обновлено 0
```

Код возврата `0` значит, что прогон дошёл до конца. Отдельные ленты при этом могут быть в ошибках: таймаут, обрыв TLS или HTTP 500 не останавливают остальные. Код `2` — не найден конфиг или каталог.

Повторный запуск в тот же день обычно почти ничего не пишет: лента отвечает `304 Not Modified` либо все записи уже есть в базе. Состояние на ленту хранится в `feed_states` (`etag`, `last_modified`, время последнего успеха, самая новая увиденная публикация, счётчик ошибок подряд). Журнал каждого запроса — в `fetch_logs`.

Порог догрузки страницы — `collector.fulltext_min_chars` (по умолчанию 500). Текст длиннее берётся прямо из RSS, более короткий считается анонсом и ставится в очередь догрузки. Повторы с растущей паузой; `fulltext --retry-failed` форсирует failed/pending. Исходный URL статьи сохраняется как есть, для сравнения используется канонический.

## Пайплайн обработки

Интерфейс в `src/fast_parser/pipeline/`. Процессор получает `ArticleView` (источник, URL, заголовок, текст, авторы, дата) и возвращает `ProcessorResult`. Сейчас зарегистрированы заглушки `category`, `sentiment`, `fake_score`: они ничего не заполняют, статья остаётся в статусе `pending`.

На этапе 2 заглушка заменяется реализацией в `PROCESSOR_REGISTRY`, а в конфиге ставится `pipeline.enabled: true`. Если текст статьи потом изменился, категория, тональность и `fake_score` сбрасываются, статус снова `pending`.

Допустимая тональность: `positive`, `neutral`, `negative`.

## Неполадки (Windows)

### HF_HOME / кэш моделей на несуществующий диск

Симптом: `OSError`, ошибки Hugging Face / torch при `process`, `setup-ml` или в тестах; в пути фигурирует `D:\` (или другой отсутствующий диск).

Проверка:

```powershell
fast-parser doctor
```

В блоке «кэш моделей» будут HF_HOME, TRANSFORMERS_CACHE и остальные. Если путь битый:

**На текущую сессию PowerShell** (не трогает профиль навсегда):

```powershell
Remove-Item Env:HF_HOME -ErrorAction SilentlyContinue
Remove-Item Env:HF_HUB_CACHE -ErrorAction SilentlyContinue
Remove-Item Env:TRANSFORMERS_CACHE -ErrorAction SilentlyContinue
Remove-Item Env:SENTENCE_TRANSFORMERS_HOME -ErrorAction SilentlyContinue
Remove-Item Env:TORCH_HOME -ErrorAction SilentlyContinue
```

**Постоянно для пользователя** (новый терминал подхватит после перезапуска):

```powershell
[Environment]::SetEnvironmentVariable('HF_HOME', $null, 'User')
[Environment]::SetEnvironmentVariable('TRANSFORMERS_CACHE', $null, 'User')
# либо задать рабочий путь:
# [Environment]::SetEnvironmentVariable('HF_HOME', 'C:\Caches\huggingface', 'User')
```

**Без правки системных переменных** — кэш внутри проекта:

```powershell
fast-parser doctor --fix
```

В `config/settings.yaml` появится `pipeline.ml_cache: data/hf_cache`. Приложение само переключится на этот каталог, если внешний кэш недоступен.

## Тесты

Сеть в тестах не используется. Ленты лежат в `tests/fixtures/` и в фиктивном HTTP-транспорте.

```bash
python -m pytest
```

GitHub Actions гоняет то же самое на Python 3.11 и 3.12.

## Как менять проект

Номер версии один: `fast_parser.__version__` в `src/fast_parser/__init__.py`. Из него собирается пакет и ответ `fast-parser --version`. Версии ставятся по [SemVer](https://semver.org/lang/ru/).

Каждый пул-реквест:

1. Дописывает [CHANGELOG.md](CHANGELOG.md) в раздел `[Unreleased]` подзаголовками **Добавлено**, **Изменено** или **Исправлено**. Когда версия выпускается, эти записи переносятся в раздел `[X.Y.Z] - дата`.
2. Обновляет статус и целевую версию в [ROADMAP.md](ROADMAP.md), если этап сдвинулся.
3. Релиз сливается в `main` только после своей проверки и зелёных GitHub Actions. На коммит слияния ставится тег версии из CHANGELOG, например `v0.1.0`.

GitHub Actions не пропустит пул-реквест, в котором не изменён `CHANGELOG.md`. Если правка журнала действительно не нужна, на пул-реквест вешается метка `skip-changelog`.

Слияние — squash в `main`, и только когда проверки уже зелёные. Падающие или ещё не закончившиеся проверки означают, что сливать нельзя. Сначала сливается и помечается тегом более ранняя версия, потом следующая переносится на обновлённый `main`. После squash-слияния: `git checkout main && git pull && git tag vX.Y.Z && git push origin vX.Y.Z`.

Перед тем как открыть пул-реквест или обновить его описание, изменение нужно прогнать самому, а не только по зелёным тестам в голове:

1. Полный `python -m pytest`.
2. Настоящий `fast-parser run`: догон на фикстурах или на живых лентах, которые с этой машины открываются.
3. `fast-parser stats` по той же базе.
4. Если затронут веб-интерфейс — поднять `fast-parser web` и открыть страницы и JSON API. В описание пул-реквеста кладутся снимки экрана.

В описание добавляется короткий раздел **Проверено** со списком того, что реально запускалось.

## Ограничения

- Это не архив. Если между запусками лента успела вытеснить старые записи, их уже не вернуть.
- Полный текст зависит от вёрстки страницы. Если trafilatura ничего не достала, в базе остаётся анонс из RSS, а происхождение текста видно в `content_origin` (`rss` или `extracted`).
- Короткие анонсы не склеиваются по тексту: у них в хеш входит URL, иначе разные заметки с похожим заголовком схлопнулись бы в одну. Длинный одинаковый текст внутри одного источника считается дублем.
- Эмбеддинги в колонке статьи по-прежнему не пишутся: векторы для RAG живут в файле чанков при `--embeddings`. Без Ollama `ask` только показывает найденные фрагменты.
