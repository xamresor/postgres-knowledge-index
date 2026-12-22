---
description: 'Knowledge Index mit Docker Compose installieren, die ersten Projekte indexieren und einen KI-Agenten per MCP verbinden.'
---
# Erste Schritte

Knowledge Index ist ein Docker-Stack: Postgres mit pgvector, ein Embedding-Server und Knowledge Index selbst. Er läuft auf
Ihrem Rechner oder Server und braucht keine Schlüssel für Cloud-KI. Sie brauchen Docker mit Docker Compose.

Wenig Zeit? [Lassen Sie es Ihren Agenten installieren (EN)](/agent-setup): eine Seite, eine Aufgabe.

1. **Stack starten.** Legen Sie `compose.postgres.yml`, eine `.env` (Datenbankpasswort und API-Token) und
   `config/ki.projects.toml` in einen Ordner, binden Sie Ihren Code unter `./code` ein, dann:
   ```bash
   docker compose -f compose.postgres.yml up -d
   ```
   Details und alle Dateien: [Docker, Postgres (EN)](/docker#postgres-database-embedding-server-and-ki-in-one-command).
2. **Projekte benennen** in `config/ki.projects.toml`: die Code-Ordner, den Doku-Ordner und bei einer API ihre
   Routentabelle (die Routen werden zu Kanten im Graphen). Die Pfade gelten innerhalb des Containers: `./code` ist `/code`,
   `./config` ist `/etc/knowledge-index`.
   ```toml
   [[project]]
   name   = "api"
   code   = ["/code/api/app"]
   docs   = "/code/api/docs"
   routes = "/etc/knowledge-index/routes/api.json"   # oder eine OpenAPI-Datei

   [[project]]
   name   = "web"
   code   = ["/code/web/src"]
   calls  = ["/code/web/src"]      # seine API-Aufrufe werden verknüpft mit ...
   serves = "api"                  # ... den Controllern dieses Projekts
   ```
   Das Image enthält kein PHP. Eine Laravel-App schreibt ihre Tabelle mit `php artisan route:list --json` nach
   `config/routes/api.json` ([so geht es (EN)](/docker#route-tables-from-the-app-s-container)); jedes andere Backend kann eine OpenAPI-Datei liefern (JSON oder YAML).
   Ein Projekt kann auch aus git kommen: `git = "git@example.com:team/api.git"`, mit Ordnern relativ zum Repository; der
   Schlüssel kommt aus der Umgebung (SSH-Agent oder Credential Helper). `ki add <path | url>` schreibt den Block für Sie.
   Knowledge Index liest Ihren Code dort, wo er liegt, und behält keine Kopie ([Konfiguration (EN)](/configuration#the-project-file-ki-projects-toml)).
3. **Index bauen:** `docker compose -f compose.postgres.yml exec ki ki build` (beim ersten Mal einige Minuten).
4. **Agenten verbinden** mit `http://127.0.0.1:8899/mcp` und dem Header `Authorization: Bearer <KI_API_TOKEN>`, zum
   Beispiel `claude mcp add --transport http ki http://127.0.0.1:8899/mcp --header "Authorization: Bearer $KI_TOKEN"`,
   danach die Sitzung neu starten.
5. **ki zum ersten Suchwerkzeug machen:** Installieren Sie den Skill `ki`, die zwei Hooks und die Regel für `CLAUDE.md`
   ([Installation, Schritt 3 (EN)](/install#_3-make-ki-the-first-search-tool-required)). Hören Sie nicht bei Schritt 4 auf: Ein Agent, dem die Werkzeuge
   nur angeschlossen wurden, sucht weiter mit grep und ruft ki nie auf.

Das ist der ganze Kern. Alles andere ist optional und bleibt aus, bis Sie es einschalten.

Probieren Sie es zuerst ohne eigenen Code: Im Repository liegt ein kleiner erfundener Shop. Kopieren Sie
`examples/demo/src` nach `./code` und `examples/demo/config` nach `./config`, starten Sie den Stack und bauen Sie den
Index. Seine Konfiguration liest die Routentabelle des Shops aus `config/routes/shop-api.json`, darum zeigt die Demo
11 Routenverknüpfungen ohne PHP im Image: `contracts_search` mit `orders` verknüpft `api.get('/orders')` aus einer
Vue-Ansicht mit `OrderController@index`. `make smoke` geht diesen ganzen Weg und prüft jede Antwort.

Weiter: [alle Einstellungen (EN)](/configuration), [der gemeinsame Server (EN)](/server), [Preise](/de/pricing).

::: tip Der frühere Prototyp
Eine dateibasierte Version für einen einzelnen Entwickler, ohne Docker, liegt in einem eigenen Repository:
[github.com/xamresor/knowledge-index](https://github.com/xamresor/knowledge-index). Sie funktioniert weiterhin.
:::
