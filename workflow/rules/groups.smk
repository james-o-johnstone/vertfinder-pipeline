def _group_input_args(group):
    settings = GROUPS[group]
    args = []
    if "coverage" in settings:
        args += ["--coverage", settings["coverage"]]
        args += ["--context-degrees", str(settings.get("context_degrees", 0.05))]
    if "snapshot" in settings:
        args += ["--snapshot", settings["snapshot"]]
    return " ".join(shlex.quote(arg) for arg in args)


rule group_input:
    input:
        sources=lambda w: [source_pbf(s) for s in GROUPS[w.input_group]["sources"]],
        coverage=lambda w: [GROUPS[w.input_group]["coverage"]] if "coverage" in GROUPS[w.input_group] else [],
    output:
        pbf="results/groups/{input_group}/input.osm.pbf",
        record="results/groups/{input_group}/input.json",
    params:
        sources=lambda w, input: " ".join(f"--source {shlex.quote(path)}" for path in input.sources),
        options=lambda w: _group_input_args(w.input_group),
        coverage=lambda w: GROUPS[w.input_group].get("coverage"),
        context_degrees=lambda w: GROUPS[w.input_group].get("context_degrees", 0.05),
        snapshot=lambda w: GROUPS[w.input_group].get("snapshot"),
        code=CODE["group_input"],
    log:
        "results/logs/{input_group}/group_input.log",
    resources:
        mem_mb=MEM_MB,
    shell:
        budgeted(f"group-input {{params.sources}} {{params.options}} --output {{output.pbf:q}} --min-free-disk-gib {DISK}")


def _audit_groups():
    return " ".join(
        "--group " + shlex.quote(f"{group}={group_pbf(group)}={GROUPS[group].get('snapshot', '-')}")
        for group in sorted(GROUPS)
    )


rule audit:
    priority: 100
    input:
        [group_pbf(group) for group in sorted(GROUPS)],
    output:
        record="results/ownership.json",
        database=temp("results/ownership.db"),
    params:
        groups=_audit_groups(),
        code=CODE["audit"],
    log:
        "results/logs/audit.log",
    resources:
        mem_mb=MEM_MB,
    shell:
        budgeted(f"audit {{params.groups}} --database {{output.database:q}} --min-free-disk-gib {DISK}")
