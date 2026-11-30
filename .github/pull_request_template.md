- Closes #<issue>

### Checklist

- [ ] Tests added or updated for every behaviour change
- [ ] Rule or threshold changes are reflected in `docs/processing.md`, or there are none
- [ ] Climb output changes have before/after evidence from the `auditing-climb-quality` skill, summarised here, or there are none
- [ ] New runtime data files are listed in the stage's `data_files` (`CODE` in `workflow/rules/common.smk`), or there are none
- [ ] No generated data committed (databases, PMTiles, GeoJSON outside `config/coverage/`, OSM extracts, elevation tiles)
