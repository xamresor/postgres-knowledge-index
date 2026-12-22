# Questions people ask

## What is Knowledge Index?

A code search for AI agents. KI (Knowledge Index) reads your repositories and their docs on your own server and builds one graph:
classes, methods, routes, database tables, which frontend call reaches which controller, which doc page talks about
which code. Agents ask it over MCP; people can ask it in a browser tab.

## Who is it for?

A small team with several related repositories that works with AI agents and does not send its code to a cloud
index. It helps most where the one who asks has no copy of the code: an agent that debugs a production error from
a log, a support or product person, an agent working in the repository next door.

## Does the agent need a copy of the code?

No. In our tests an agent with an empty folder and only KI answered code questions about as well as an agent with
the full code and grep:

- On 40 questions over six repositories of a real system: 0.950 against 0.945, at 0.84 of the cost.
- On seven open-source codebases in seven languages (PHP, Python, Go, Rust, C#, Java, C++): the agent with only KI
  stayed within 1.5 points of the agent with the full code, and scored higher on three of them.
- On ClickHouse (C++, 2.9 million lines) KI also helped the agent that has the code: 0.974 against 0.951, at 15%
  lower cost.

Without KI and without the code, the agent answered almost nothing.

## How is it different from grep, Sourcegraph or a RAG tool?

grep finds text in one checkout. KI knows the structure across many repositories: who calls a method, which route
serves a frontend call, what breaks if a class changes. Sourcegraph and similar tools are built for large companies
and mostly search text; RAG tools search documents by meaning and do not understand code. KI does both halves, code
and docs, for one team, on one server. The full comparison, with what the others do better:
[Where this sits](design.md#where-this-sits-and-where-it-does-not).

## Does my code leave my server?

No. KI runs on your machine or server. It has no telemetry, no update check and no crash reporter, and the
license check works offline. What your agent sends to its own model provider is the agent's traffic, not KI's.
Details: [Security and data flow](security.md).

## What does it cost?

For personal and non-commercial use everything is free, the add-ons too. The core is AGPL-3.0 and free for
anyone, companies too. A company that uses the paid add-ons pays €15 per seat per month, or €150 per seat per
year, excluding VAT. See [Pricing](/pricing).

## Which languages does it understand?

Routes and calls are read from source for Laravel (PHP), Go, Python, Java and Kotlin, C#, Rust and JavaScript or
TypeScript frontends. The graph itself comes from a parser that covers many more languages.
[Tools and add-ons](tools.md) lists what each tool reads.

## Which files can it read?

Besides code: Markdown, PDF, Word (`.docx`, `.doc`, `.rtf`), Excel (`.xlsx`, `.xlsm`, `.xls`), PowerPoint
(`.pptx`), OpenDocument text, mail with its attachments (`.eml`, `.msg`), signed containers (`.edoc`, `.asice`),
subtitles, e-books (`.epub`), web pages, Jupyter notebooks, plain text formats, and scans and photos through OCR on
your own machine. Rows of tables are searchable by their exact words. A signature in a signed container is named, not
verified.

## How do I install it?

One Docker Compose file: `docker compose -f compose.postgres.yml up -d`. Or point your AI agent at
[/agent-setup](agent-setup.md): it installs KI and checks the result in one task. Step by step:
[Getting started](getting-started.md).

## Who makes it?

Romans Sereda, a backend developer in Riga, Latvia. See [About](about.md).
