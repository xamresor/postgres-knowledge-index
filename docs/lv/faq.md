---
description: 'Jautājumi par Knowledge Index: kas tas ir, kam domāts, vai aģentam vajag kodu, salīdzinājums ar grep un Sourcegraph, cena, datu plūsma, valodas, uzstādīšana.'
---
# Biežie jautājumi

## Kas ir Knowledge Index?

Koda meklēšana MI aģentiem. KI (Knowledge Index) lasa tavus repozitorijus un to dokumentus tavā serverī un uzbūvē vienu
grafu: klases, metodes, maršruti, datubāzes tabulas, kurš frontend izsaukums nonāk pie kura kontroliera, kura dokumentu
lapa runā par kuru kodu. Aģenti tam jautā ar MCP; cilvēki var jautāt pārlūka cilnē.

## Kam tas domāts?

Nelielai komandai ar vairākiem saistītiem repozitorijiem, kas strādā ar MI aģentiem un nesūta savu kodu uz mākoņa
indeksu. Visvairāk tas palīdz tur, kur jautātājam nav koda kopijas: aģentam, kas pēc žurnāla meklē kļūdu produkcijā,
cilvēkam no atbalsta vai produkta komandas, aģentam blakus repozitorijā.

## Vai aģentam vajag koda kopiju?

Nē. Mūsu testos aģents ar tukšu mapi un tikai KI atbildēja uz jautājumiem par kodu apmēram tikpat labi kā aģents ar visu
kodu un grep:

- 40 jautājumi par īstas sistēmas sešiem repozitorijiem: 0,950 pret 0,945, par 0,84 no cenas.
- Septiņi atvērtā koda projekti septiņās valodās (PHP, Python, Go, Rust, C#, Java, C++): aģents tikai ar KI palika
  1,5 punktu robežās no aģenta ar visu kodu un trijos no tiem ieguva augstāku vērtējumu.
- ClickHouse (C++, 2,9 miljoni rindu): KI palīdzēja arī aģentam, kuram kods ir: 0,974 pret 0,951, par 15% lētāk.

Bez KI un bez koda aģents neatbildēja gandrīz uz neko.

## Ar ko tas atšķiras no grep, Sourcegraph vai RAG rīka?

grep atrod tekstu vienā koda kopijā. KI pazīst struktūru pāri daudziem repozitorijiem: kas izsauc metodi, kurš maršruts
apkalpo frontend izsaukumu, kas salūzīs, ja mainīsies klase. Sourcegraph un līdzīgi rīki ir veidoti lieliem uzņēmumiem un
pārsvarā meklē tekstu; RAG rīki meklē dokumentus pēc jēgas un nesaprot kodu. KI dara abas puses, kodu un dokumentus,
vienai komandai vienā serverī. Pilns salīdzinājums, arī par to, ko citi dara labāk:
[kur šī ir īstā vieta (EN)](/design#where-this-sits-and-where-it-does-not).

## Vai mans kods aiziet no mana servera?

Nē. KI darbojas tavā datorā vai serverī. Tajā nav ne telemetrijas, ne atjauninājumu pārbaudes, ne kļūdu ziņotāja, un
licenci pārbauda bezsaistē. Tas, ko tavs aģents sūta savam modeļa piegādātājam, ir aģenta, nevis KI datu plūsma.
Sīkāk: [drošība un datu plūsma (EN)](/security).

## Cik tas maksā?

Personīgai un nekomerciālai lietošanai viss ir bez maksas, arī papildinājumi. Kodols ir ar AGPL-3.0 licenci un bez maksas
ikvienam, arī uzņēmumiem. Uzņēmums, kas lieto maksas papildinājumus, maksā 15 € par vietu mēnesī vai 150 € par vietu gadā,
bez PVN. Skaties [cenas](/lv/pricing).

## Kuras valodas tas saprot?

Maršrutus un izsaukumus tas lasa no Laravel (PHP), Go, Python, Java un Kotlin, C#, Rust koda un JavaScript vai TypeScript
frontend. Pašu grafu veido parsētājs, kas pazīst daudz vairāk valodu. Ko lasa katrs rīks:
[rīki un papildinājumi (EN)](/tools).

## Kādus failus tas lasa?

Bez koda arī: Markdown, PDF, Word (`.docx`, `.doc`, `.rtf`), Excel (`.xlsx`, `.xlsm`, `.xls`), PowerPoint (`.pptx`),
OpenDocument tekstu, pastu ar pielikumiem (`.eml`, `.msg`), parakstītus konteinerus (`.edoc`, `.asice`), subtitrus,
e-grāmatas (`.epub`), tīmekļa lapas, Jupyter piezīmju grāmatas, vienkārša teksta formātus, kā arī skenus un foto ar OCR
tavā datorā. Tabulu rindas var meklēt pēc precīziem vārdiem. Paraksts konteinerā tiek nosaukts, bet netiek pārbaudīts.

## Kā to uzstādīt?

Viens Docker Compose fails: `docker compose -f compose.postgres.yml up -d`. Vai iedod savam MI aģentam adresi
[/agent-setup (EN)](/agent-setup): tas vienā uzdevumā uzstāda KI un pārbauda rezultātu. Soli pa solim:
[darba sākšana](/lv/getting-started).

## Kas to veido?

Romans Sereda, backend izstrādātājs Rīgā. Skaties [par mums](/lv/about).
