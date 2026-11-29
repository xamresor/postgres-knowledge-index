# Reference data for the tests

These files are not built by this checkout and are not in git. Tests that compare an answer with real
data read them from this folder, so the test run needs no other checkout on the machine.

| File | What it is | Used by | Another file |
|---|---|---|---|
| `qmd-index.sqlite` | An index that the real `qmd` built (`.qmd/index.sqlite` of a KI). | `test_pg_docs.py` | `KI_TEST_QMD_INDEX` |
| `api-graph.json` | A graphify graph of one large PHP project (`repos/<name>/graphify-out/graph.json`). | `test_audit3_build.py` | `KI_TEST_API_GRAPH` |

The built KI of this checkout itself (`graphify-out/`, `repos/`, `routes.*.json`) is the other real input;
`KI_TEST_REAL_KI` names another one. A test whose file is missing is skipped, and `tests/run_all.py`
then reports it as a test that ran in no mode.
