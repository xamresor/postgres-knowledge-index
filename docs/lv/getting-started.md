---
description: 'Uzstādi Knowledge Index ar Docker Compose, indeksē pirmos projektus un pievieno MI aģentu ar MCP.'
---
# Darba sākšana

Knowledge Index (KI) ir viens Docker komplekts: Postgres ar pgvector, vektoru serveris un pats KI. Tas darbojas tavā datorā
vai serverī, un mākoņa MI atslēgas nav vajadzīgas. Vajag Docker ar Docker Compose.

Maz laika? [Lai uzstāda tavs aģents (EN)](/agent-setup): viena lapa, viens uzdevums.

1. **Palaid komplektu.** Ieliec `compose.postgres.yml`, `.env` (datubāzes parole un API marķieris) un
   `config/ki.projects.toml` vienā mapē, savu kodu pievieno kā `./code`, tad:
   ```bash
   docker compose -f compose.postgres.yml up -d
   ```
   Sīkāk un visi faili: [Docker, Postgres (EN)](/docker#postgres-database-embedding-server-and-ki-in-one-command).
2. **Nosauc savus projektus** failā `config/ki.projects.toml`: koda mapes, dokumentu mapi un API projektam tā maršrutu
   tabulu (maršruti kļūst par grafa saitēm). Ceļi ir tādi, kādi tie ir konteinerā: `./code` ir `/code`,
   `./config` ir `/etc/knowledge-index`.
   ```toml
   [[project]]
   name   = "api"
   code   = ["/code/api/app"]
   docs   = "/code/api/docs"
   routes = "/etc/knowledge-index/routes/api.json"   # vai OpenAPI fails

   [[project]]
   name   = "web"
   code   = ["/code/web/src"]
   calls  = ["/code/web/src"]      # tā API izsaukumi tiek sasaistīti ar ...
   serves = "api"                  # ... šī projekta kontrolieriem
   ```
   Attēlā PHP nav. Laravel lietotne savu tabulu ieraksta ar `php artisan route:list --json` failā
   `config/routes/api.json` ([kā (EN)](/docker#route-tables-from-the-app-s-container)); jebkurš cits backend var dot OpenAPI failu (JSON vai YAML). Projekts var nākt
   arī no git: `git = "git@example.com:team/api.git"`, un mapes tad ir attiecībā pret repozitoriju; atslēga nāk no vides
   (SSH aģents vai credential helper). `ki add <path | url>` ieraksta bloku tavā vietā. KI lasa tavu kodu tur, kur tas ir,
   un kopiju neglabā ([konfigurācija (EN)](/configuration#the-project-file-ki-projects-toml)).
3. **Uzbūvē indeksu:** `docker compose -f compose.postgres.yml exec ki ki build` (pirmoreiz dažas minūtes).
4. **Pievieno savu aģentu** adresei `http://127.0.0.1:8899/mcp` ar galveni `Authorization: Bearer <KI_API_TOKEN>`,
   piemēram, `claude mcp add --transport http ki http://127.0.0.1:8899/mcp --header "Authorization: Bearer $KI_TOKEN"`,
   tad palaid sesiju no jauna.
5. **Padari ki par pirmo meklēšanas rīku:** uzstādi `ki` prasmi, divus hooks un `CLAUDE.md` noteikumu
   ([uzstādīšana, 3. solis (EN)](/install#_3-make-ki-the-first-search-tool-required)). Neapstājies pie 4. soļa: aģents, kuram rīki ir tikai pievienoti,
   turpina lietot grep un ki neizsauc.

Tas ir viss kodols. Pārējais ir pēc izvēles un izslēgts, līdz tu to ieslēdz.

Vispirms pamēģini bez sava koda: repozitorijā ir mazs izdomāts veikals. Nokopē `examples/demo/src` uz `./code` un
`examples/demo/config` uz `./config`, palaid komplektu un uzbūvē indeksu. Tā konfigurācija lasa veikala maršrutu tabulu no
`config/routes/shop-api.json`, tāpēc demo rāda 11 maršrutu saites bez PHP attēlā: `contracts_search` ar vārdu `orders`
sasaista Vue ekrāna `api.get('/orders')` ar `OrderController@index`. `make smoke` iziet visu šo ceļu un pārbauda katru
atbildi.

Tālāk: [visi iestatījumi (EN)](/configuration), [kopīgais serveris (EN)](/server), [cenas](/lv/pricing).

::: tip Agrākais prototips
Versija ar parastiem failiem vienam izstrādātājam, bez Docker, dzīvo savā repozitorijā:
[github.com/xamresor/knowledge-index](https://github.com/xamresor/knowledge-index). Tā joprojām darbojas.
:::
