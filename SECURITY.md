# Security policy

## Reporting a vulnerability

Please report security problems privately through
[GitHub's private vulnerability reporting](https://github.com/james-o-johnstone/vertfinder-pipeline/security/advisories/new)
rather than in a public issue. Include the command you ran, the input or manifest that
triggers the problem (with any private paths removed) and what you expected to happen.

You should get a reply within two weeks. Fixes land on `main`; there are no maintained
release branches.

## Scope

The pipeline downloads OSM extracts and elevation tiles, reads manifests and runs
`tippecanoe` and Node.js. Reports about path handling, manifest validation, downloads
or child processes are all in scope.
