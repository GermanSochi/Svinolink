## Svinolink

Пришлите ссылку на Reel. При первом запросе бот сразу отвечает «Загружаю видео…» с ASCII-свином. Если загрузка дольше двух секунд, свин начинает двигаться. Когда видео готово, бот заменяет этот же ответ роликом в плеере Telegram. В подписи остаются ссылка на донат и действующая реклама. Повторные запросы используют Telegram `file_id`. Бот хранит идентификатор локально и в настроенном Postgres, чтобы повтор работал после перезапуска Render.

Для нового видео бот получает адрес MP4 через kkinstagram. Если этот источник недоступен, Render самостоятельно находит публичный MP4 в Instagram. Бот передаёт Telegram прямой URL, а при отказе скачивает видео и загружает его в тот же ответ. Для файлов от 20 до 50 МиБ используется загрузка через бота. Для фото, историй и ссылок вида `/share/` сохраняется карточка публикации. Параметр `INSTAGRAM_PAUSED=1` ставит обработку на паузу.

Самостоятельный источник доступен по адресу `/ig/reel/<shortcode>`. Он анонимно получает адрес публичного MP4, хранит его до пяти минут и перенаправляет клиента на CDN Instagram.

### Mini App «⚙️ Тригеры» (в группе)

В групповом чате: кнопка **⚙️ Тригеры** или команда `/triggers` → открывается Mini App в стиле Svinolink:

- список встроенных и своих триггеров;
- добавление, правка, удаление;
- «1 раз в сутки»;
- **«Сохранить для всех в чате»** — настройки для всех участников группы.

Нужен HTTPS: на Render задайте `WEBHOOK_BASE_URL` (или `PUBLIC_BASE_URL`) = URL сервиса, например `https://svinolink-bot.onrender.com`. Локально — ngrok и `PUBLIC_BASE_URL=https://xxxx.ngrok-free.app`.

### Триггеры в группе (настраиваются)
Файл `triggers.json` (или команды / Mini App):
- `да` → `пизда` (**1 раз в сутки** на человека)
- `300` / `триста` / `стристо` → `отсоси у тракториста`

Админ в личке:
- `/myid` — узнать свой ID → вписать в `.env` как `ADMIN_IDS=...`
- `/addtrigger слово ответ` или `... daily` — добавить триггер
- `/triggers` — список
- `/deltrigger id` — удалить

**Обязательно в @BotFather:** `/setprivacy` → **Disable**, иначе в группе бот не увидит «да» без @упоминания.

---

## Локальный запуск (polling)

```powershell
cd c:\Claude\Svinolink
py -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
$env:BOT_TOKEN="...токен..."
python main.py
```

---

## 24/7 без ПК (webhook)

В проде используем **webhook**. Нужен публичный HTTPS домен от хостинга.

Переменные окружения:
- `BOT_TOKEN` – токен бота
- `WEBHOOK_BASE_URL` – публичный URL сервиса, например `https://svinolink.onrender.com`
- `WEBHOOK_PATH` – необязательно; если не задан, берётся токен (секретный путь)
- `PORT` – порт (хостинг задаёт сам)

### Render (24/7, ПК можно выключить)

**OAuth scopes GitHub вам не нужны** — это для сторонних OAuth-приложений.
Render при логине через GitHub сам просит доступ к репозиториям (GitHub App).
Документация про scopes: [Scopes for OAuth apps](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps).

1. Репозиторий: https://github.com/GermanSochi/Svinolink
2. Render → **New** → **Web Service** → подключить GitHub → выбрать `Svinolink`
3. **Environment: Docker** (есть `Dockerfile`)
4. После создания скопируйте URL сервиса, например `https://svinolink-bot.onrender.com`
5. **Environment** (Settings → Environment):

| Переменная | Значение |
|------------|----------|
| `BOT_TOKEN` | токен от @BotFather |
| `WEBHOOK_BASE_URL` | `https://<имя>.onrender.com` **без** слэша в конце |
| `PUBLIC_BASE_URL` | то же, если Mini App на другом домене (обычно можно не задавать) |
| `YANDEX_API_KEY` | ключ Yandex Cloud (опционально, для `/ai`) |
| `YANDEX_FOLDER_ID` | `b1g3l4knr91bsq8mqhaq` |
| `ADMIN_IDS` | ваш Telegram ID (`/myid` в боте) |
| `PORT` | `8080` (Render часто подставляет сам) |

6. **Manual Deploy** → Deploy latest commit

Проверка: открой в браузере `https://<имя>.onrender.com/health` — должно быть `ok`.

После деплоя бот на webhook; локальный `python main.py` на ПК **останови**, иначе будет конфликт.

---

## Аватарка бота

Аватар ставится через `@BotFather`:
- `/setuserpic` → выбрать бота → загрузить картинку.

Промпт для генерации аватарки (если делаете через любой генератор):
> “Мультяшный поросёнок-маскот Svinolink в тёмных очках, держит значок-цепочку (link) и смартфон с иконкой play. Векторный плоский стиль, толстый контур, читаемо в маленьком размере, фон тёмно-синий, без текста.”

