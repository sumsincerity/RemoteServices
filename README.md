# RemoteServices — конвертер валют

Учебный REST API принимает сумму и две валюты из EUR, USD, GBP и RUB. Сервис получает справочный курс и дату его публикации из Frankfurter v2, округляет результат до двух знаков по правилу `ROUND_HALF_UP` и сохраняет конвертацию в PostgreSQL. [Поддержка RUB во Frankfurter](https://frankfurter.dev/ru/currencies/rub/)

Из [официального шаблона FastAPI](https://github.com/fastapi/full-stack-fastapi-template) взяты идеи подключения SQLModel к PostgreSQL, настройки через переменные окружения и ожидания готовности БД. Код конвертера, Dockerfile, Compose и workflow написаны для этой работы.

## Локальный запуск

Понадобятся Docker и Compose. Скопируйте пример окружения, задайте два разных пароля в `.env` и запустите сервисы.

```sh
cp .env.example .env
docker compose up --build --wait
```

Если Compose установлен отдельной командой, используйте `docker-compose`.

- [Swagger UI](http://127.0.0.1:8000/docs) и [OpenAPI](http://127.0.0.1:8000/openapi.json)
- [Prometheus](http://127.0.0.1:9090/targets) собирает метрики FastAPI каждые пять секунд
- [Дашборд Grafana](http://127.0.0.1:3000/d/currency-converter) показывает запросы в секунду, долю ответов `5xx`, p95 обработки запросов, доступность сбора метрик и p95 получения курса и записи в БД. Логин `admin`, начальный пароль берётся из `GRAFANA_ADMIN_PASSWORD`. Для минутной демонстрации запустите из корня проекта `bash loadtest/api-minute.sh`. Скрипт читает историю через `GET /conversions` с паузой 0,5 с и выводит число успешных запросов и ошибок. Для демонстрации на VPS передайте базовый адрес API первым аргументом и откройте Grafana этого VPS.

```sh
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/conversions \
  -H 'Content-Type: application/json' \
  -d '{"amount":"1000.00","source":"RUB","target":"USD"}'
curl -fsS http://127.0.0.1:8000/conversions
```

`POST /conversions` возвращает `201` и сохранённую запись. PostgreSQL отдаёт поля сохранённой строки через `INSERT … RETURNING`. Чтение истории выполняет один `SELECT` с ограничением в 50 записей. Сумма должна быть больше нуля и содержать не более двух знаков после запятой и десяти до неё. Валюты должны различаться. Сумма, курс и результат возвращаются десятичными строками. Некорректные данные дают `422`. Ошибка Frankfurter даёт `502`, история при этом не меняется. `GET /conversions` отдаёт до 50 записей от новых к старым. `GET /health` возвращает `503`, если запрос к БД не проходит.

На публичном прокси действует лимит запросов к `/conversions`. При превышении лимита клиент получает `429` с JSON-полем `detail`. `docker compose down` останавливает стек. Данные PostgreSQL, Prometheus и Grafana хранятся в именованных томах.

## Разработка в `venv`

Используйте Python 3.13 и активируйте имеющийся `venv`. Если окружения ещё нет, создайте его командой `python3.13 -m venv venv`. Для тестов запустите Docker и выполните из корня проекта:

```sh
source venv/bin/activate
python -m pip install -r requirements-dev.txt
ruff check .
pytest -q
```

Если `POSTGRES_PASSWORD` не задан, pytest запускает временный PostgreSQL на свободном локальном порту и удаляет контейнер после тестов. Если пароль задан, тесты используют настроенное подключение. Для каждой проверки создаётся отдельная схема в PostgreSQL, ответы Frankfurter подменяются.

Для запуска Uvicorn из `venv` можно поднять отдельную БД на порту `55432` в новой вкладке терминала:

```sh
source venv/bin/activate
export POSTGRES_PASSWORD="$(openssl rand -hex 24)" POSTGRES_PORT=55432
docker run --rm -d --name converter-dev-db \
  -e POSTGRES_USER=converter -e POSTGRES_DB=converter -e POSTGRES_PASSWORD \
  -p 127.0.0.1:55432:5432 postgres:17-alpine
docker logs converter-dev-db
python -m uvicorn app.main:app --reload
```

Дождитесь, пока PostgreSQL в логе закончит инициализацию и начнёт принимать подключения. Если контейнер API из Compose уже занимает порт 8000, укажите для Uvicorn `--port 8001`. После работы остановите БД командой `docker stop converter-dev-db`.

## Сборка и деплой

[Проверки pull request](.github/workflows/pull-request.yml) выполняют линтинг, тесты с PostgreSQL, проверку OpenAPI, сборку со сканированием и короткий прогон JMeter с Grafana. [Релизный CI/CD](.github/workflows/ci-cd.yml) запускается при обновлении `main` или вручную. Он повторяет проверки кода, контракта и образа, публикует образ в GHCR и после деплоя запускает полный JMeter на отдельной машине. На GitHub-hosted runner выполняются Ruff и pytest с PostgreSQL. Сборка проверяет, что контейнер работает с UID `10001`. Стадия `build` в [Dockerfile](Dockerfile) устанавливает зависимости, а `runtime` получает готовое окружение и код FastAPI.

Сборка из `main` публикуется в GitHub Container Registry как `ghcr.io/sumsincerity/remoteservices:<SHA-коммита>`. На VPS workflow получает образ из GHCR и запускает Compose с `--no-build`. Для публикации и загрузки используется `GITHUB_TOKEN` с правами `packages: write` и `packages: read` соответственно.

Для деплоя понадобится отдельная Linux-VM или VPS с Docker, Compose v2, `curl` и исходящим доступом к GitHub и источникам образов. Зарегистрируйте для приватного репозитория self-hosted runner с меткой `converter-deploy`. У runner должен быть доступ к Docker. Для Linux ARM64 задайте переменную `DEPLOY_ARCH=arm64`. Значение по умолчанию соответствует x86-64. Используйте runner только для доверенного кода этого репозитория.

Добавьте секреты `POSTGRES_PASSWORD` и `GRAFANA_ADMIN_PASSWORD` в **Settings → Secrets and variables → Actions**. Когда runner будет готов, добавьте переменную `DEPLOY_ENABLED=true` и запустите workflow для `main`. В логе деплоя видны результат `/health` и строка `Развёрнутый образ` с фактическим тегом запущенного контейнера.

Деплой включает профиль `public` и запускает Nginx на TCP-порту `80` VPS. После открытия порта в сетевых правилах хостинга Swagger доступен по `http://<адрес-VPS>/docs`, а API — по `http://<адрес-VPS>/conversions`. Prometheus и Grafana доступны через SSH-туннель на `9090` и `3000`. При обычном локальном запуске Compose публичный прокси выключен.

### Откат для демонстрации

1. Разверните две версии из разных коммитов `main`. Возьмите полный 40-символьный SHA предыдущей версии из её лога `Развёрнутый образ`.
2. В **Actions → CI/CD → Run workflow** выберите `main` и введите этот SHA в `rollback_sha`.
3. После успешного деплоя сравните `Развёрнутый образ` с предыдущим тегом и покажите результат `/health`. При откате workflow скачивает выбранный образ из GHCR и переключает контейнер FastAPI. Том PostgreSQL сохраняется.

Перед переключением workflow запускает выбранный образ с доступом к БД только для чтения и проверяет `/health` и `GET /conversions`. Если история содержит записи, которые выбранная версия не может сериализовать, текущий сервис продолжает работать. После переключения обе ручки проверяются напрямую и через публичный Nginx. Для данных с `RUB` выбирайте образ с поддержкой рубля.

### Нагрузочный тест В3

[JMeter-план](loadtest/converter.jmx) проверяет `GET /health`, `POST /conversions` и `GET /conversions`. Первые 20 секунд запросы отправляют 2 клиента, следующие 20 секунд — 4, последние 20 секунд — 12. Таймер перед запросом — 150 мс. Каждый поток проверяет HTTP-коды и JSON, запоминает идентификатор своего ответа POST и находит запись с этим идентификатором и ожидаемым результатом в истории. В адресе API используются свойства `host`, `port` и `protocol`.

После обычного деплоя отдельный Compose-проект `remoteservices-loadtest` поднимается на VPS. У него свои PostgreSQL, статическая заглушка Frankfurter, Prometheus и Grafana. JMeter работает на GitHub-hosted runner и обращается к тестовому API через SSH-туннель на `127.0.0.1:18080` VPS. Через тот же туннель адрес `http://localhost:18080/d/currency-converter` открывает Grafana. Nginx различает тестовый API и дашборд по заголовку Host. На pull request короткий прогон проверяет сам JMX и экспорт Grafana в одноразовом стеке.

Для запуска зарегистрируйте на VPS отдельного SSH-пользователя `jmeter-tunnel` с ключом для перенаправления только на `127.0.0.1:18080`. В настройках GitHub Actions сохраните закрытый ключ в секрете `LOADTEST_SSH_KEY`, доверенный ключ хоста в `LOADTEST_KNOWN_HOSTS`, адрес VPS в переменной `LOADTEST_SSH_HOST` и включите `LOADTEST_ENABLED=true`. Запустите новый CI/CD для ветки `main` с пустым `rollback_sha`.

Артефакт `jmeter-<run_id>-<attempt>` содержит HTML-отчёт (`html/index.html`), сырые результаты (`results.jtl`), журнал JMeter, скриншот Grafana (`grafana.png`) и ряды метрик (`prometheus.json`) за время прогона. Стадия падает при доле ошибок выше 1% или общем p95 выше 500 мс. Порог 500 мс выбран как бюджет ответа для интерактивного API, включая PostgreSQL и туннель. JMeter измеряет полный путь запроса. Для разбора задержек Grafana отдельно показывает обработку API, обращение за курсом и запись в PostgreSQL.

### Модули В4

- **Безопасность образа.** Trivy сканирует собранный образ FastAPI перед публикацией в GHCR. Уязвимость уровня `CRITICAL` останавливает сборочный job и блокирует публикацию и обычный деплой. Отчёт доступен в логе и артефакте `trivy-<run_id>-<attempt>`.
- **Контракт API.** Стадия `Проверка контракта OpenAPI с помощью Schemathesis` запускает отдельный экземпляр API с тестовой PostgreSQL и заглушкой для всех поддерживаемых валютных пар. Он загружает `/openapi.json`, отправляет примеры и сгенерированные запросы, проверяет коды, типы и схемы ответов. Результат сохраняется как JUnit XML в артефакте `openapi-contract-<run_id>-<attempt>`.
