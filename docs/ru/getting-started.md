---
description: 'Установите Knowledge Index через Docker Compose, проиндексируйте первые проекты и подключите ИИ-агента по MCP.'
---
# Начало работы

Knowledge Index (KI) — это один набор Docker: Postgres с pgvector, сервер эмбеддингов и сам KI. Он работает на вашей машине
или сервере, ключи облачного ИИ не нужны. Нужен Docker с Docker Compose.

Мало времени? [Пусть установит ваш агент (EN)](/agent-setup): одна страница, одна задача.

1. **Запустите набор.** Положите `compose.postgres.yml`, `.env` (пароль базы данных и токен API) и
   `config/ki.projects.toml` в одну папку, подключите свой код как `./code`, затем:
   ```bash
   docker compose -f compose.postgres.yml up -d
   ```
   Подробности и все файлы: [Docker, Postgres (EN)](/docker#postgres-database-embedding-server-and-ki-in-one-command).
2. **Назовите свои проекты** в `config/ki.projects.toml`: папки с кодом, папку документации, а для API его таблицу маршрутов
   (маршруты станут рёбрами графа). Пути указываются как внутри контейнера: `./code` это `/code`,
   `./config` это `/etc/knowledge-index`.
   ```toml
   [[project]]
   name   = "api"
   code   = ["/code/api/app"]
   docs   = "/code/api/docs"
   routes = "/etc/knowledge-index/routes/api.json"   # или файл OpenAPI

   [[project]]
   name   = "web"
   code   = ["/code/web/src"]
   calls  = ["/code/web/src"]      # его вызовы API связываются с ...
   serves = "api"                  # ... контроллерами этого проекта
   ```
   В образе нет PHP. Приложение Laravel пишет свою таблицу командой `php artisan route:list --json` в
   `config/routes/api.json` ([как (EN)](/docker#route-tables-from-the-app-s-container)); любой другой бэкенд может дать файл OpenAPI (JSON или YAML). Проект можно
   брать и из git: `git = "git@example.com:team/api.git"`, папки тогда указываются от корня репозитория; ключ берётся из
   окружения (SSH-агент или credential helper). `ki add <path | url>` запишет блок за вас. KI читает код там, где он лежит,
   и не хранит его копию ([настройка (EN)](/configuration#the-project-file-ki-projects-toml)).
3. **Постройте индекс:** `docker compose -f compose.postgres.yml exec ki ki build` (в первый раз несколько минут).
4. **Подключите агента** к `http://127.0.0.1:8899/mcp` с заголовком `Authorization: Bearer <KI_API_TOKEN>`, например
   `claude mcp add --transport http ki http://127.0.0.1:8899/mcp --header "Authorization: Bearer $KI_TOKEN"`,
   затем перезапустите сессию.
5. **Сделайте ki первым инструментом поиска:** установите навык `ki`, два хука и правило для `CLAUDE.md`
   ([установка, шаг 3 (EN)](/install#_3-make-ki-the-first-search-tool-required)). Не останавливайтесь на шаге 4: агент, которому инструменты только подключили,
   продолжает искать через grep и не зовёт ki.

Это всё ядро. Остальное по желанию и выключено, пока вы его не включите.

Сначала попробуйте без своего кода: в репозитории есть маленький выдуманный магазин. Скопируйте `examples/demo/src` в
`./code` и `examples/demo/config` в `./config`, запустите набор и постройте индекс. Его настройка читает таблицу маршрутов
магазина из `config/routes/shop-api.json`, поэтому демо показывает 11 связей с маршрутами без PHP в образе:
`contracts_search` со словом `orders` связывает `api.get('/orders')` из экрана Vue с `OrderController@index`.
`make smoke` проходит весь этот путь и проверяет каждый ответ.

Дальше: [все настройки (EN)](/configuration), [сервер для команды (EN)](/server), [цены](/ru/pricing).

::: tip Прежний прототип
Версия на обычных файлах, для одного разработчика и без Docker, лежит в своём репозитории:
[github.com/xamresor/knowledge-index](https://github.com/xamresor/knowledge-index). Она по-прежнему работает.
:::
