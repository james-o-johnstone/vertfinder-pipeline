# Workflow

- Rules stay thin: inputs, outputs, params, resources, log and one `stages` call (`python -m vertfinder_pipeline.stages`); logic lives in the package
- Stage reruns are driven by `code_hash`; a new runtime data file must be listed in that stage's `data_files` (`CODE` in `rules/common.smk`)
- Memory and disk limits come from `budget()` in `rules/common.smk`; set per-stage caps in config `stage_max_rss_gib`, not in rules
- A new config key needs a matching entry in `schemas/config.schema.yaml` and the example `config/config.yaml`
- Workflow behaviour (config, reruns, outputs) is documented in `docs/workflow.md`; keep it in step
