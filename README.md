# DownloadTTBot

[Русский](#русский) · [English](#english)

Telegram-бот на `aiogram` для загрузки видео из TikTok и Instagram Reels.

---

## Русский

### Возможности

- Загружает видео из TikTok и Instagram Reels.
- Для обычных видео бот выбирает совместимый H.264/AAC источник и не выполняет
  долгое перекодирование видеопотока. Если такого источника нет, бот сообщает
  об этом вместо многоминутной обработки.
- Меню выбора качества больше не показывается. Фото-галереи по-прежнему
  собираются в MP4 с исходным треком, если он доступен.
- Работает в личных сообщениях, группах и inline-режиме.
- В личке отправьте видео и выберите кружок (первые 60 секунд), распознавание
  музыки, извлечение MP3 или голосовое сообщение. Для аудиофайлов доступны
  распознавание музыки и голосовое. Длительность голосового не ограничена минутой.
  Видео и аудио можно также отправить как документы.
- В группе ответьте на видео или аудио сообщением с `@dwlttbot` или укажите
  бота в подписи к файлу. Меню доступно автору запроса 10 минут, до первого
  выбора или перезапуска бота.
- Бот не добавляет такие вложения и результаты в медиакеш или канал хранения.
  Для распознавания используется ShazamIO. После обработки временные файлы удаляются.
  Через облачный Bot API скачиваются вложения до 20 МБ, через локальный — до 2 ГБ.
  Для локального Bot API процессу бота нужен доступ к путям, возвращаемым `getFile`.
- В личном чате и inline-режиме позволяет убрать описание, скрыть видео под
  спойлером или применить оба варианта.
- Кешированные видео отправляются по Telegram `file_id` сразу после выбора режима
  и не попадают в очередь; в группах они отправляются сразу после ссылки. Для
  новых загрузок рекламная заглушка показывается минимум пять секунд.
- Обычные видео имеют приоритет над ещё не начатым распознаванием музыки, при этом
  внутри каждого типа сохраняется FIFO и одновременно работает одна тяжёлая задача.
- Не принимает больше двух незавершённых загрузок от одного пользователя.
- Повторно использует Telegram `file_id`, чтобы не скачивать уже известные видео заново.
- После отправки ссылки в личном чате кнопку `🎵 Распознать музыку` можно
  нажать сразу или использовать карточку под уже загруженным видео. После
  нажатия сообщение меняется на «Идёт распознавание», а затем — на список
  найденных треков из последовательных 12-секундных фрагментов. В inline-режиме есть
  отдельный текстовый результат `🎵 Распознать музыку` с тем же сценарием;
  длинный список в нём листается стрелками.
  Режим «без описания» остаётся без дополнительного сообщения.
- Лимит распознавания — 7 минут. Один процесс FFmpeg передаёт звук в ShazamIO.
  Бот пропускает тишину и делает до двух дополнительных проверок со сдвигом на
  6 секунд или изменением скорости на 5% для короткой записи. Полные списки треков
  по ссылкам хранятся в памяти до часа (128 записей). Вложения Telegram не кэшируются.
  В разделе «Функции» видны ошибки распознавания и число фрагментов без совпадений.
- После распознавания кнопка «🎵 Распознать по фрагменту» позволяет повторить
  поиск на выбранном участке. Ошибки отдельных проверок видны в статистике.
- Для длинного видео или аудио ответьте на сообщение бота диапазоном времени,
  например `12:30–18:45` или `1:02:00–1:09:00`. Отрывок может длиться до 7 минут
  включительно. Подойдут дефис и тире. Ввести диапазон можно в течение 10 минут,
  в inline-режиме кнопка открывает личный чат. Таймкоды отсчитываются от начала
  исходной записи. Лимит размера исходного файла по-прежнему действует, так как
  для доступа к отрывку может потребоваться скачать запись целиком.
- Распознавание использует неофициальный ShazamIO, поэтому работает в режиме
  best effort: часть треков может не найтись, а сервис может быть временно недоступен.

### Требования

- Python 3.10 или новее. Для Windows рекомендуется Python 3.12, под который
  есть готовый пакет `shazamio-core` для распознавания музыки.
- Токен Telegram-бота от [@BotFather](https://t.me/BotFather).
- Доступ к Telegram, TikTok и Instagram с машины, на которой запущен бот.

FFmpeg отдельно устанавливать не нужно: исполняемый файл предоставляет пакет
`imageio-ffmpeg`.

### Установка

```powershell
git clone https://github.com/imPOLARI5/DownloadTikTokBot.git
cd DownloadTikTokBot
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Для Linux/macOS замените последние две команды:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Создайте файл `.env` в корне проекта:

```dotenv
TOKEN=your_telegram_bot_token

# Необязательно: ID закрытого канала для хранения и кеширования видео.
STORAGE_CHAT_ID=-1001234567890
```

`TOKEN` обязателен. `STORAGE_CHAT_ID` необязателен для обычных сообщений, но
обязателен для доставки незакешированных видео в inline-режиме. Добавьте бота
администратором указанного канала.

После копирования проекта на сервер один раз выполните `.venv/bin/python
upload_ad_placeholder.py`. Скрипт отправит GIF загрузки в storage-канал и
сохранит `file_id` в `assets/video_loading_minimal.file_id`. Если GIF уже загружена
этим ботом, можно скопировать этот файл на сервер до запуска бота.

### Настройка BotFather

- Отключите Privacy Mode через `/setprivacy`, если бот должен автоматически
  замечать ссылки в группах.
- Включите inline-режим через `/setinline`, если хотите использовать бота как
  `@dwlttbot <ссылка>`.
- Включите `/setinlinefeedback` на `100%`: бот получает выбранный inline-результат
  через `ChosenInlineResult` и только после этого ставит загрузку в очередь.

### Запуск

Перед первым запуском и после изменений схемы базы данных выполните
идемпотентный скрипт инициализации:

```powershell
.venv\Scripts\python.exe init_db.py
.venv\Scripts\python.exe main.py
```

Linux/macOS:

```bash
.venv/bin/python init_db.py
.venv/bin/python main.py
```

Бот работает через long polling. Остановить его можно сочетанием `Ctrl+C`.

### Переключение Telegram Bot API

В `.env` установите `TELEGRAM_BOT_API_MODE=cloud` для облачного API или
`TELEGRAM_BOT_API_MODE=local` для локального. Бот читает режим при запуске.

```dotenv
TELEGRAM_BOT_API_MODE=cloud
TELEGRAM_BOT_API_URL=http://127.0.0.1:8081
```

Для режима `local` запустите сервер с флагом `--local` и укажите базовый
адрес, доступный боту. Для режима `cloud` адрес можно оставить в `.env`.
Старый конфиг без `TELEGRAM_BOT_API_MODE` выбирает локальный API при
заполненном `TELEGRAM_BOT_API_URL` и облачный при пустом.
[Telegram Bot API Server](https://github.com/tdlib/telegram-bot-api#usage)

Перед переходом на локальный API остановите бота и вызовите `logOut` на
облачном API. При возврате в облако вызовите `logOut` на локальном сервере,
если он доступен. Затем запустите бота с выбранным режимом. После `logOut`
на облачном API Telegram блокирует возврат в облако на 10 минут.
[Документация `logOut`](https://core.telegram.org/bots/api#logout) ·
[Возврат в облако](https://github.com/tdlib/telegram-bot-api/issues/324)

Лимит на исходное видео — **2 ГБ**. Через локальный Bot API бот может
отправить видео такого размера одним файлом. В облачном режиме бот делит
обычные видео на части до **48 МБ**. При разбиении требуется место на диске
для исходника и временных частей.

### Использование

- **Личный чат:** отправьте ссылку и выберите формат. Для роликов доступны
  видеокружок и отдельная аудиодорожка.
- **Группа:** отправьте ссылку. Бот загрузит доступные материалы публикации.
  Фото и видео из одной публикации отправляются альбомом.
- **Inline-режим:** в любом чате введите `@dwlttbot <ссылка>`. Бот проверит
  доступность ссылки и покажет превью. Для подходящих источников с настроенным
  хранилищем доступны «Отправить как кружок» (MP4 с круглой маской, до 60 секунд)
  и «Только звук · MP3».
  Кружок и голосовое отправляются отдельным сообщением. Нажмите кнопку под
  уведомлением о готовности и выберите запись в этом чате в течение 10 минут.
  Выбрать её может только автор запроса.

Поддерживаются отдельные публикации TikTok, Instagram, X (Twitter), Threads,
YouTube, VK Видео, Pinterest, Bluesky и треки
SoundCloud. В зависимости от публикации бот извлекает ролики, фото, GIF,
аудио, доступные файлы и текст постов X и Threads.

YouTube и Shorts доступны только в личке. В группах бот игнорирует эти ссылки,
а в inline предлагает открыть личку без обращения к YouTube. Бот выбирает 720p
по короткой стороне при загрузке, без отдельного запроса качества. Если 720p
нет, выбирается лучший доступный поток до 728 пикселей включительно, чтобы
поддержать нестандартные размеры вроде 722p.

За раз выполняется одна операция YouTube. Интервал между загрузками и повторами
составляет минимум 5 секунд. При временной ошибке бот делает до четырёх попыток
без авторизации, затем через 8 секунд до четырёх с первым файлом cookies
(`youtube.cookies.txt` в `MEDIA_COOKIES_DIR`). Три итоговых отказа доступа
или ограничения частоты за 5 минут приостанавливают запросы YouTube на 5 минут.
В это время новые запросы завершаются общей ошибкой. Статистика повторов и
итоговых ошибок не содержит ссылок и текстов исключений.

Для YouTube установите зависимости из `requirements.txt` и добавьте
Deno или совместимую версию Node.js в `PATH`.

### Текущие ограничения

- Запускайте только один экземпляр бота: получение заданий из очереди не
  синхронизировано между несколькими процессами.
- Одна тяжёлая задача выполняется за раз; параллельные загрузки или распознавания
  музыки не запускаются.
- Для обычных TikTok-роликов и Reels нужен совместимый H.264/AAC источник.
- Из публикации извлекается до 20 вложений. В inline-режиме бот показывает
  первое доступное вложение. Только если есть дополнительные файлы, появляется
  кнопка «Получить весь альбом». При переходе в личку бот выдаёт все файлы
  по случайному коду. Общий кеш AlbumCache в DownloadTT.db хранит типы файлов,
  Telegram file_id, площадку и признак спойлера без ссылок и ID пользователей.
- **Голосовые по ссылке.** В личке выберите «Отправить как голосовое». В inline
  при наличии звука и канала хранения выберите тот же пункт. После подготовки
  нажмите «Отправить голосовое» и выберите готовую запись в текущем чате.
  Карточка подготовки остаётся в чате. Запись доступна только инициатору 10 минут
  или до перезапуска. Временное сообщение в канале хранения бот пытается удалить
  сразу после получения Telegram file_id.
- **Приватность источника.** В подписи, кнопки и текстовые описания попадают
  проверенные адреса публикаций без параметров шаринга. Если короткую ссылку
  нельзя развернуть в прямую, она остаётся только для загрузки. Бот не меняет
  исходное сообщение пользователя, авторство публикации и содержимое видео.
- Доступ к публикации зависит от площадки. Некоторые ссылки требуют
  настроенных cookie или открытого доступа.
- Кнопки выбора в личном чате действуют 10 минут и сбрасываются при перезапуске.
- Из одного сообщения обрабатывается только первая поддерживаемая ссылка.

### Как это работает

1. Обработчик проверяет ссылку и для известного ID медиа ищет сохранённый
   Telegram `file_id`.
2. Кешированный ролик отправляется сразу и не добавляется в `BotDownloadQueue`;
   для новой загрузки рекламная заглушка остаётся видимой не меньше пяти секунд.
3. Воркер берёт обычные видео раньше ожидающих задач распознавания музыки,
   сохраняя FIFO внутри каждого типа, и выполняет только одну тяжёлую задачу.
4. Для обычного видео воркер выбирает совместимый H.264/AAC источник. Готовый
   совместимый MP4 отправляется напрямую; иначе выполняется быстрый remux с
   копированием видеопотока и, при необходимости, перекодированием только
   аудио в AAC. Если такого источника нет, бот сообщает об этом без долгого
   перекодирования. Затем видео загружается через `yt-dlp`; при ошибке
   используется `gallery-dl`. Для фотопостов и других публикаций бот
   извлекает отдельные вложения и подготавливает их для отправки в Telegram.
5. После доставки бот сохраняет доступный `file_id`, удаляет временный файл и
   запись очереди.

### Структура проекта

| Путь | Назначение |
|---|---|
| `main.py` | Создание бота, middleware, роутеров и фонового воркера |
| `handlers/link.py` | Личные и групповые ссылки, варианты загрузки |
| `routers/inline_router.py` | Inline-запросы и выбор результата |
| `services/queue.py` | Очередь, загрузка, слайдшоу, доставка и кеш |
| `db/models.py` | Модели очереди и кеша |
| `db/session.py` | Асинхронное подключение к SQLite |
| `middleware/db_session.py` | Передача SQLAlchemy-сессии обработчикам |
| `init_db.py` | Создание и обновление схемы SQLite |
| `caption.py` | Описание видео и ссылка на источник |
| `promo.py` | Имя бота и общий промотекст |
| `utils/links.py` | Поиск и проверка поддерживаемых ссылок |

Во время работы создаются `DownloadTT.db`, каталог `videos/` для временных
файлов и `bot.log`. Автоматизированные тесты имеют имена `test_*.py`; `test.py`
— ручной скрипт для проверки одной загрузки.

### Панель управления

Команда `/admin` работает в личном чате. Только владелец с Telegram ID 8105928566
может выдавать и отзывать доступ через «Администраторы». Остальные администраторы
могут просматривать отчёты, менять настройки и управлять рекламой. Ввод отменяется
командой /cancel. Для получения отчётов администратору нужно начать диалог с ботом.

- Время отчётов — UTC. Начальная и конечная даты включены. «Новые» впервые
  замечены в периоде, «вернувшиеся» были активны и до него. Сбор начинается
  после первого запуска этой версии. Посещения до него не восстанавливаются.
- В admin.db таблицы аудитории содержат Telegram ID пользователей и групп
  и календарные дни активности. Отдельные почасовые счётчики и CSV не содержат ID,
  названий, ссылок, текстов запросов, имён файлов и идентификаторов заданий.
  Один завершённый запрос учитывается отдельно от числа отправленных вложений.
  Размер учитывается для измеренных файлов. Экономия от кеша приблизительная.
- Очередь в DownloadTT.db хранит данные доставки до завершения задания. Общий
  кеш и ссылки на распознавание не содержат привязки к скачавшему пользователю.
  Привязка кнопок распознавания вне очереди живёт в памяти час или до перезапуска.
  При старте снимается привязка старых завершённых запросов. Старые журналы
  и резервные копии автоматически не переписываются.
- Права и подписки сохраняются в admin_access.db. Владельцу по умолчанию включены
  оповещения, сводка за вчера и по понедельникам за прошлую неделю. Изменить это
  можно в «Подписках». Мониторинг работает внутри запущенного процесса раз в минуту.
  Для обнаружения полной остановки процесса нужен внешний мониторинг.
- Настройки сохраняются в admin_settings.json. Ограничения задач по ссылкам и
  вложений Telegram считаются отдельно. Длительность кружка не превышает 60 секунд.
  Техработы блокируют новые пользовательские запросы, очередь продолжает работу.
- Кампании в ads.db создаются выключенными. Даты и лимит показов необязательны.
  Показ учитывается после публикации заглушки. CTR учитывает первое нажатие
  кнопки за показ. Бот присылает ссылку в личку или показывает её во всплывающем
  окне, если личка недоступна. Посещения сайта не отслеживаются.

---

## English

### Features

- Downloads videos from TikTok and Instagram Reels.
- For regular videos, the bot selects a compatible H.264/AAC source and does not
  perform lengthy video-stream transcoding. If no such source exists, it reports
  this instead of processing for many minutes.
- The quality-selection menu is no longer shown. Photo galleries are still
  assembled into MP4 with the original track when available.
- Works in private chats, groups, and inline mode.
- Send a video in a private chat to make a video note (first 60 seconds),
  identify music, extract an MP3 or send a voice message. For audio files choose
  between music recognition and voice conversion. Voice messages use OGG/Opus.
  For inline links, select the voice option, then tap the ready button and choose
  the recording in the same chat within ten minutes. Unverified source links
  are omitted from captions and buttons.
  Video and audio documents also work.
- In groups, mention `@dwlttbot` in a reply to the media or in the attachment
  caption. Only the requester can use the menu. It expires after one selection,
  ten minutes, or a restart.
- Attachments and results bypass the media cache and storage channel. Recognition
  uses ShazamIO. Temporary files are removed after processing. Incoming files
  are limited to 20 MB with the cloud Bot API or 2 GB with a local Bot API.
  The bot process needs access to the paths returned by the local server's `getFile`.
- In private chats and inline mode, it can omit the description, hide the video
  behind a spoiler, or apply both options.
- Cached videos are sent with Telegram `file_id` immediately after a delivery
  mode is chosen and do not enter the queue; in groups, they are sent immediately
  after the link. New downloads show an advertising placeholder for at least five
  seconds.
- Regular video jobs take priority over music recognition that has not started;
  FIFO is preserved within each type and only one heavy job runs at a time.
- Limits each user to two unfinished downloads in the queue.
- Reuses Telegram `file_id` values instead of downloading known videos again.
- In private chat, `🎵 Recognize music` is available immediately after sending
  the link and also below a downloaded video. After it is pressed, the message
  changes to "Recognizing" and then to the tracks found in sequential
  12-second chunks. Inline mode has a separate text-only
  `🎵 Recognize music` result with the same flow; long lists use arrow buttons
  for pagination. No-description mode stays free of the extra message.
- Recognition is limited to 7 minutes. One FFmpeg process streams audio to ShazamIO.
  Silent chunks are skipped. Up to two extra checks use a 6-second offset or a 5%
  speed change for short clips. Only complete link matches are cached in memory
  for one hour (128 entries). Telegram uploads bypass this cache. The features
  report includes recognition errors and unmatched windows.
- After recognition, select “🎵 Распознать по фрагменту” to search a specific
  interval again. Individual recognition errors remain in the admin report.
- For longer audio or video, reply to the bot's prompt within 10 minutes with
  a range such as `12:30–18:45` or `1:02:00–1:09:00` (up to 7 minutes inclusive).
  Hyphens and dashes work. Inline requests open a private chat. Track timestamps
  are relative to the original recording. Source file size limits still apply
  since the full recording may need to be downloaded before seeking.
- Recognition uses the unofficial ShazamIO client on a best-effort basis: some
  tracks may not be found and the service can be temporarily unavailable.

### Requirements

- Python 3.10 or newer. On Windows, Python 3.12 is recommended because a
  prebuilt `shazamio-core` package is available for music recognition.
- A Telegram bot token from [@BotFather](https://t.me/BotFather).
- Network access to Telegram, TikTok, and Instagram.

You do not need a separate FFmpeg installation: `imageio-ffmpeg` provides the
executable.

### Installation

```powershell
git clone https://github.com/imPOLARI5/DownloadTikTokBot.git
cd DownloadTikTokBot
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

On Linux/macOS, replace the last two commands with:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Create a `.env` file in the project root:

```dotenv
TOKEN=your_telegram_bot_token

# Optional: private channel ID used for video storage and caching.
STORAGE_CHAT_ID=-1001234567890
```

`TOKEN` is required. `STORAGE_CHAT_ID` is optional for regular messages, but it
is required to deliver uncached videos in inline mode. Add the bot to that
channel as an administrator.

After copying the project to the server, run `.venv/bin/python
upload_ad_placeholder.py` once. The script sends the loading GIF to the
storage channel and saves its Telegram `file_id` in `assets/video_loading_minimal.file_id`.
If the same bot already uploaded the GIF, copy that file to the server before startup.

### BotFather setup

- Disable Privacy Mode with `/setprivacy` if the bot should detect links
  automatically in groups.
- Enable inline mode with `/setinline` to use `@dwlttbot <link>`.
- Set `/setinlinefeedback` to `100%`: the bot receives the selected inline result
  through `ChosenInlineResult` and only then queues the download.

### Running

Before the first start and after database schema changes, run the idempotent
initialization script:

```powershell
.venv\Scripts\python.exe init_db.py
.venv\Scripts\python.exe main.py
```

Linux/macOS:

```bash
.venv/bin/python init_db.py
.venv/bin/python main.py
```

The bot uses long polling. Stop it with `Ctrl+C`.

### Switching Telegram Bot API modes

In `.env`, set `TELEGRAM_BOT_API_MODE=cloud` for the cloud API or
`TELEGRAM_BOT_API_MODE=local` for the local API. The bot reads the mode at startup.

```dotenv
TELEGRAM_BOT_API_MODE=cloud
TELEGRAM_BOT_API_URL=http://127.0.0.1:8081
```

For `local`, start the server with `--local` and set a base URL the bot can
reach. For `cloud`, you can leave the URL in `.env`. Existing configurations
without `TELEGRAM_BOT_API_MODE` use the local API when `TELEGRAM_BOT_API_URL`
has a value and the cloud API otherwise.
[Telegram Bot API Server](https://github.com/tdlib/telegram-bot-api#usage)

Before moving to the local API, stop the bot and call `logOut` on the cloud
API. When returning to the cloud, call `logOut` on the local server if it is
reachable. Then start the bot in the selected mode. After `logOut` on the
cloud API, Telegram blocks cloud login for 10 minutes.
[`logOut` documentation](https://core.telegram.org/bots/api#logout) ·
[Returning to the cloud](https://github.com/tdlib/telegram-bot-api/issues/324)

The source video limit is **2 GB**. With the local Bot API, the bot can send
a video of that size in a single upload. In cloud mode, the bot splits regular
videos into parts of up to **48 MB**. Splitting requires disk space for both
the source and the parts.

### Usage

- **Private chat:** send a link and choose a delivery format. Videos can also
  be sent as Telegram video notes or separate audio tracks.
- **Group:** send a link to download the post's available attachments. Photos
  and videos from the same post are sent as an album.
- **Inline mode:** type `@dwlttbot <link>` in any chat to check availability
  and see a preview. With a storage channel configured, compatible sources
  offer circular-mask MP4 (up to 60 seconds) and audio-only MP3 delivery.
  Round videos and voice messages are sent separately. Only the requester can
  use the ready button to select the recording in the same chat within 10 minutes.

Supported sources include TikTok, Instagram, X (Twitter), Threads, YouTube,
VK Video, Pinterest, Bluesky, and SoundCloud tracks.
Depending on the post, the bot can extract videos, photos, GIFs, audio,
available files, and the text of X and Threads posts.

YouTube and Shorts work only in private chats. The downloader selects 720p
on the shorter side without an extra metadata request. If unavailable, it
uses the highest resolution up to 728 pixels to accommodate sizes like 722p.
Downloads and retries are at least 5 seconds apart. After four anonymous
attempts, the bot waits 8 seconds before up to four authenticated attempts
with the first cookie file (`youtube.cookies.txt` in `MEDIA_COOKIES_DIR`).
Three final access or rate-limit failures within five minutes pause YouTube
for five minutes. Requests during the pause return the generic error.
Retry and error statistics contain no URLs or exception text.

For YouTube, install the packages in `requirements.txt` and add Deno or a
supported version of Node.js to `PATH`.

### Current limitations

- Run only one bot instance: queue jobs are not claimed atomically across
  multiple processes.
- One heavy job runs at a time; parallel downloads or music recognition jobs are
  not started.
- Regular TikTok videos and Reels require a compatible H.264/AAC source.
- The bot extracts up to 20 attachments per post. Inline mode displays the
  first available attachment. Only multi-file posts have a button that opens
  the bot to deliver all files privately. AlbumCache in DownloadTT.db maps a
  random token to Telegram file IDs, file types, platform and spoiler status.
  It stores no user IDs, chat IDs or source URLs.
- Post availability depends on the platform. Some links require configured
  cookies or public access.
- Private-chat option buttons expire after 10 minutes and are lost on restart.
- Only the first supported link in each message is processed.

### How it works

1. A handler validates the link and looks up a cached Telegram `file_id` for a
   known media ID.
2. A cached video is sent immediately and is not inserted into `BotDownloadQueue`;
   for a new download, the advertising placeholder remains visible for at least
   five seconds.
3. A worker takes regular video jobs before waiting music-recognition jobs,
   preserves FIFO within each type, and runs only one heavy job.
4. For regular videos, the worker selects a compatible H.264/AAC source. A
   compatible MP4 is sent directly; otherwise a fast remux copies the video
   stream and, when needed, transcodes only the audio to AAC. If no such source
   exists, the bot reports this without lengthy transcoding. The video is then
   downloaded with `yt-dlp`; `gallery-dl` is used as a fallback. For photo posts
   and other publications, the bot extracts individual attachments and
   prepares them for Telegram.
5. After delivery, the bot stores an available `file_id`, deletes the temporary
   file, and removes the queue entry.

### Project structure

| Path | Purpose |
|---|---|
| `main.py` | Creates the bot, middleware, routers, and background worker |
| `handlers/link.py` | Private/group links and delivery options |
| `routers/inline_router.py` | Inline queries and result selection |
| `services/queue.py` | Queue processing, downloads, slideshows, delivery, and cache |
| `db/models.py` | Queue and cache models |
| `db/session.py` | Asynchronous SQLite connection |
| `middleware/db_session.py` | Injects SQLAlchemy sessions into handlers |
| `init_db.py` | Creates and updates the SQLite schema |
| `caption.py` | Video captions and source links |
| `promo.py` | Bot username and shared promotional text |
| `utils/links.py` | Supported-link matching and extraction |

At runtime, the project creates `DownloadTT.db`, a `videos/` directory for
temporary files, and `bot.log`. Automated tests are named `test_*.py`; `test.py`
is a manual single-download script.


### Administration

Use /admin in a private chat. Only Telegram user 8105928566 can change administrator
roles. Administrators can manage campaigns, runtime settings, monitoring and their
own subscriptions. Reports and CSV exports use UTC, inclusive dates and aggregate
counters without user IDs or media URLs. The audience registry stores IDs and
calendar days separately. Delivery routing is temporary. Keep admin.db,
admin_access.db, ads.db and admin_settings.json private and persistent across releases.
