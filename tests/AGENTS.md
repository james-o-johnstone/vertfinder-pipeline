# Tests

- Tests are `unittest.TestCase` classes run by pytest: `uv run pytest tests/test_module.py -k name`
- Build OSM inputs with `osm_fixtures.py` (`write_osm` and friends), never real extracts or downloads
- Tests need tippecanoe on `PATH` and Node.js 22 (`.tool-versions`) with `npm ci`
- Every behaviour change gets a test; a bug fix gets a regression test that fails without the fix
