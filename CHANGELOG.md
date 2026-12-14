# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Security
- `astroquery_execute` only runs functions that `astroquery_list_functions` shows for the
  module. Previously it ran any attribute by name, including private helpers and low-level
  request methods the listing hides.
- Auth diagnostics no longer log any part of a secret. Previously `get_token()` logged the
  first 10 characters of every `API*`/`ADS*` environment variable when a token was missing, and
  `configure_astroquery_auth()` logged the first 10 characters of `ADS.TOKEN` and `API_DEV_KEY`.
  Logs now show variable names and whether a token is set, never the value.

### Added
- Uniform size limits on every tool that returns rows. `astroquery_execute`,
  `ads_query_compact` and `ads_get_paper` take `max_rows` and/or `max_items` (elements kept in
  a list-valued field such as authors, citing bibcodes or an array cell; default 50, or 10 for
  `ads_query_compact`) and report cuts the same way: `row_count`, `truncated`, `total_rows`,
  `truncated_columns` and `limits`. Defaults can be set in the config file under `limits:`.
- `ads_get_paper`: `include_citations` (default off) and `max_items`.
- `astroquery_get_function_info` reports `row_limit_in_query`: how `max_rows` reaches the
  archive for that function.
- `limits.py` (the `Limits` object and the rules for putting a row limit into a query) and
  `serialization.py` (result serialization, moved out of `executor.py`).
- Science products are returned as artifacts instead of being put into the model context.
  FITS images and spectra, downloaded files, binary payloads and large arrays are saved in an
  artifact store (per-user cache dir; `ASTROQUERY_MCP_ARTIFACT_DIR` or config `artifacts.dir`
  to override) and described by archive, product ID, filename, content type, size, sha256,
  original download URL, local path, MCP resource URI, and a FITS header summary.
  Previously FITS results serialized as unusable `"<PrimaryHDU object at 0x...>"` strings and
  binary bytes were decoded into the response as text.
- `astroquery://artifacts/{artifact_id}` MCP resource serving an artifact's bytes to the
  client, outside the model context.
- Every function is labeled `kind: "metadata"` or `kind: "retrieval"` in
  `astroquery_list_functions`, `astroquery_get_function_info` and `astroquery_execute`
  responses, separating discovery from product retrieval.
- Retrieval calls run in their own folder in the artifact store, so archives that write to the
  current directory (XMM-Newton, ESA JWST, Gaia) no longer drop files wherever the server runs.
- Offline test suite (`uv run pytest`, no network) covering auth, configuration, argument
  conversion and result serialization, table/coordinate helpers, ADS result filtering, the MCP
  tool registry, and an import check for every module. Includes a regression test that secrets
  never appear in logs.
- `Tests` GitHub Actions workflow: offline tests on every pull request into `main` and on `main`
  after merge, on Python 3.10–3.13 plus the minimum dependency versions. Live-service tests run
  only on manual trigger. `main` requires the **Offline tests** check to pass before merging.
- `scripts/check_api_compat.py`: static check that every third-party name, attribute and
  keyword argument used by the code exists in the installed dependency versions.
- `CHANGELOG.md`.

### Changed
- `max_rows` is sent to the archive with the query instead of being applied after the full
  result was downloaded: `ROW_LIMIT` (SIMBAD, VizieR, Gaia), `pagesize` with `page=1` (MAST),
  `maxrec` (TAP/SIA queries), or `TOP n` added to ADQL/SQL that has none (Gaia `launch_job`,
  ESA Hubble, XMM-Newton, SDSS `query_sql`). One extra row is requested to detect truncation;
  when it comes back `total_rows` is `null`, since the archive was not asked for the full count.
  A 2° SIMBAD cone search now fetches 21 rows instead of 58,928, and a 1° MAST region search
  peaks at about 145 MB of memory instead of about 7.5 GB. Functions without such a
  mechanism are still cut after the result arrives. Raising `max_rows` now also lifts the
  archives' own defaults (VizieR and Gaia stop at 50 rows, ADS at 10).
- `ads_get_paper` no longer returns the list of citing papers unless `include_citations=True`
  (`citation_count` is always returned), and list fields (authors, affiliations, citations)
  are cut to `max_items`. A paper with 14,000 citations went from about 420 KB to about 7 KB.
  Its response also gains `year` and `keyword`.
- `ads_query_compact`: `max_results` is renamed `max_rows`; the response has `row_count`,
  `total_rows` and `truncated_columns` in place of `count` and `total_found`. The field preset,
  row count and `sort` are now sent to ADS: before, `sort` was ignored (results came back
  newest first), and `first_author`, `year` and `keyword` were silently missing from the
  presets. Long author lists are cut without the `"... and N more"` entry; the cut is reported
  in `truncated_columns`. A search with no matches returns an empty list instead of an error.
- `astroquery_list_functions` and `astroquery_get_function_info` for one module import only
  that module instead of every archive.
- GitHub Actions updated to Node.js 24 releases (checkout v7, setup-uv v10.3.0, upload-artifact v7,
  download-artifact v8, upload-pages-artifact v5, deploy-pages v5); Node.js 20 is deprecated on GitHub.
- `astroquery_execute`'s `max_rows` (default 20) now applies to every table in every result,
  for all modules, including lists of tables and tables nested in dicts. Previously it only
  applied to MAST `query_region`, so e.g. a MAST `get_product_list` could return thousands of
  rows (millions of characters). Tables are cut before conversion and report `row_count`,
  `total_rows` and `truncated`. `max_rows` below 1 is a validation error. Calls that used to
  return more than 20 rows now need a larger `max_rows`.
- Supported Python lowered from 3.13+ to **3.10+**. On Python 3.10 the resolver selects
  astropy 6.1.x and numpy 2.2.x, since astropy 7.x and numpy 2.3+ need Python 3.11.
- Packages the code imports directly are now declared as direct dependencies instead of being
  installed only as dependencies of other packages: `numpy`, `httpx`, `pydantic`, `pyyaml`,
  `tenacity`.
- Minimum versions: `astropy>=6.1` (was 7.2), `astroquery>=0.4.10` (was 0.4),
  `httpx>=0.28.1` and `pydantic>=2.11.7` (the floors fastmcp 2.14.2 already requires).
- The `docs` dependency group is limited to Python 3.12+ (Sphinx 9 needs it); docs are only
  built on 3.13.
- The existing live-service test scripts are marked `network` and skipped by default
  (`uv run pytest -m network` runs them).

### Fixed
- `retry.py` and `http_client.py` could not be imported because `tenacity` was never installed.
- Serializing array-valued Quantities and numpy arrays no longer fails (`float()`/`.item()` on
  arrays raised an error).
- Discovering an archive's functions no longer reads its properties. SIMBAD's `hardlimit`
  property calls the TAP capabilities endpoint, so when that endpoint was down every SIMBAD
  tool disappeared; discovery also no longer makes network requests at startup.

## [0.1.0] - 2026-09-28

Initial public release under ODSI: dynamic astroquery MCP server, ADS compact tools,
Sphinx documentation site and GitHub wiki generated from tool docstrings.

[Unreleased]: https://github.com/NASA-IMPACT/astroquery-mcp/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/NASA-IMPACT/astroquery-mcp/releases/tag/v0.1.0
