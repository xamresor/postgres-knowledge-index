---
description: 'Fragen zu Knowledge Index: was es ist, für wen, ob Agenten den Code brauchen, Vergleich mit grep und Sourcegraph, Kosten, Datenfluss, Sprachen, Installation.'
---
# Häufige Fragen

## Was ist Knowledge Index?

Eine Codesuche für KI-Agenten. Knowledge Index liest Ihre Repositories und deren Doku auf Ihrem eigenen Server und baut
einen Graphen: Klassen, Methoden, Routen, Datenbanktabellen, welcher Frontend-Aufruf welchen Controller erreicht, welche
Doku-Seite von welchem Code handelt. Agenten fragen es per MCP, Menschen können in einem Browser-Tab fragen.

## Für wen ist es?

Für ein kleines Team mit mehreren zusammengehörigen Repositories, das mit KI-Agenten arbeitet und seinen Code nicht an
einen Cloud-Index gibt. Am meisten hilft es dort, wo der Fragende keine Kopie des Codes hat: einem Agenten, der anhand
eines Logs einen Fehler in der Produktion sucht, jemandem aus Support oder Produkt, einem Agenten im Nachbar-Repository.

## Braucht der Agent eine Kopie des Codes?

Nein. In unseren Tests beantwortete ein Agent mit leerem Ordner und nur Knowledge Index Fragen zum Code etwa so gut wie
ein Agent mit dem vollen Code und grep:

- 40 Fragen zu sechs Repositories eines echten Systems: 0,950 gegen 0,945, bei 0,84 der Kosten.
- Sieben Open-Source-Projekte in sieben Sprachen (PHP, Python, Go, Rust, C#, Java, C++): Der Agent nur mit Knowledge Index
  blieb höchstens 1,5 Punkte hinter dem Agenten mit dem vollen Code und lag bei drei davon vorn.
- ClickHouse (C++, 2,9 Millionen Zeilen): Knowledge Index half auch dem Agenten, der den Code hat: 0,974 gegen 0,951, bei
  15 % geringeren Kosten.

Ohne Knowledge Index und ohne den Code beantwortete der Agent fast nichts.

## Was ist anders als bei grep, Sourcegraph oder einem RAG-Werkzeug?

grep findet Text in einer Kopie des Codes. Knowledge Index kennt die Struktur über viele Repositories hinweg: wer eine
Methode aufruft, welche Route einen Frontend-Aufruf bedient, was bricht, wenn sich eine Klasse ändert. Sourcegraph und
ähnliche Werkzeuge sind für große Firmen gebaut und durchsuchen meist Text; RAG-Werkzeuge suchen Dokumente nach Bedeutung
und verstehen keinen Code. Knowledge Index macht beide Hälften, Code und Doku, für ein Team auf einem Server. Der volle
Vergleich, auch mit dem, was andere besser können:
[wo der richtige Platz ist (EN)](/design#where-this-sits-and-where-it-does-not).

## Verlässt mein Code meinen Server?

Nein. Knowledge Index läuft auf Ihrem Rechner oder Server. Es hat keine Telemetrie, keine Update-Prüfung und keine
Absturzberichte, und die Lizenz wird offline geprüft. Was Ihr Agent an seinen Modellanbieter sendet, kommt vom Agenten,
nicht von Knowledge Index. Mehr dazu: [Sicherheit und Datenfluss (EN)](/security).

## Was kostet es?

Für private und nicht kommerzielle Nutzung ist alles kostenlos, auch die Add-ons. Der Kern steht unter AGPL-3.0 und ist
für alle kostenlos, auch für Firmen. Eine Firma, die die kostenpflichtigen Add-ons nutzt, zahlt 15 € pro Platz und Monat
oder 150 € pro Platz und Jahr, ohne MwSt. Siehe [Preise](/de/pricing).

## Welche Programmiersprachen versteht es?

Routen und Aufrufe liest es aus dem Quellcode von Laravel (PHP), Go, Python, Java und Kotlin, C#, Rust und aus
JavaScript- oder TypeScript-Frontends. Der Graph selbst kommt aus einem Parser, der viele weitere Sprachen abdeckt. Was
jedes Werkzeug liest: [Werkzeuge und Add-ons (EN)](/tools).

## Welche Dateien kann es lesen?

Neben Code: Markdown, PDF, Word (`.docx`, `.doc`, `.rtf`), Excel (`.xlsx`, `.xlsm`, `.xls`), PowerPoint (`.pptx`),
OpenDocument-Text, E-Mails mit Anhängen (`.eml`, `.msg`), signierte Container (`.edoc`, `.asice`), Untertitel, E-Books
(`.epub`), Webseiten, Jupyter-Notebooks, einfache Textformate sowie Scans und Fotos per OCR auf Ihrem eigenen Rechner.
Tabellenzeilen sind über ihre genauen Wörter auffindbar. Eine Signatur in einem Container wird genannt, nicht geprüft.

## Wie installiere ich es?

Eine Docker-Compose-Datei: `docker compose -f compose.postgres.yml up -d`. Oder geben Sie Ihrem KI-Agenten die Adresse
[/agent-setup (EN)](/agent-setup): Er installiert Knowledge Index und prüft das Ergebnis in einer Aufgabe. Schritt für
Schritt: [Erste Schritte](/de/getting-started).

## Wer steht dahinter?

Romans Sereda, Backend-Entwickler in Riga, Lettland. Siehe [Über uns](/de/about).
