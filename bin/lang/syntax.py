"""Languages that graphify parses and nothing in bin/lang/ adds to: syntax only (level `ast`).

Data, no code. The list follows graphify 0.9.25 (`graphify/detect.py`, CODE_EXTENSIONS) minus the
extensions a richer module claims (PHP, JS/TS, Vue). `.json` is left out: the code filter never stages
it (bin/project_files.py). When a module adds routes or calls for one of these languages, its
descriptor has more levels and wins the extension (lang.languages()).
"""
from __future__ import annotations

from . import Language

C_LIKE = ("//", "/*", "*")
HASH = ("#",)

LANGUAGES = (
    Language("Python", (".py",), HASH),
    Language("JavaScript (other)", (".jsx", ".mjs", ".cjs", ".mts", ".cts", ".ejs", ".ets"), C_LIKE),
    Language("Svelte/Astro", (".svelte", ".astro"), C_LIKE + ("<!--",)),
    Language("Go", (".go",), C_LIKE),
    Language("Rust", (".rs",), C_LIKE),
    Language("Java", (".java",), C_LIKE),
    Language("Groovy", (".groovy", ".gradle"), C_LIKE),
    Language("Kotlin", (".kt", ".kts"), C_LIKE),
    Language("Scala", (".scala",), C_LIKE),
    Language("C/C++", (".c", ".h", ".cpp", ".cc", ".cxx", ".hpp", ".cu", ".cuh", ".metal"), C_LIKE),
    Language("Objective-C", (".m", ".mm"), C_LIKE),
    Language("C#", (".cs", ".razor", ".cshtml", ".xaml", ".sln", ".slnx", ".csproj", ".fsproj", ".vbproj"),
             C_LIKE),
    Language("Swift", (".swift",), C_LIKE),
    Language("Dart", (".dart",), C_LIKE),
    Language("Ruby", (".rb", ".rake"), HASH),
    Language("Elixir", (".ex", ".exs"), HASH),
    Language("Lua", (".lua", ".luau", ".toc"), ("--",)),
    Language("Zig", (".zig",), ("//",)),
    Language("Julia", (".jl",), HASH),
    Language("R", (".r",), HASH),
    Language("PowerShell", (".ps1", ".psm1", ".psd1"), HASH),
    Language("Shell", (".sh", ".bash"), HASH),
    Language("SQL", (".sql",), ("--", "/*")),
    Language("Terraform/HCL", (".tf", ".tfvars", ".hcl"), ("#", "//", "/*")),
    Language("Verilog", (".v", ".sv", ".svh"), C_LIKE),
    Language("Fortran", (".f", ".f90", ".f95", ".f03", ".f08"), ("!",)),
    Language("Pascal", (".pas", ".pp", ".dpr", ".dpk", ".lpr", ".inc", ".dfm", ".lfm", ".lpk"), ("//", "{")),
    Language("Apex", (".cls", ".trigger"), C_LIKE),
    Language("DM", (".dm", ".dme", ".dmi", ".dmm", ".dmf"), C_LIKE),
)
