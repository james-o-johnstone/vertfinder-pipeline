def _group_input_args(group):
    settings = GROUPS[group]
    args = []
    if "coverage" in settings:
        args += ["--coverage", settings["coverage"]]
    if "context_degrees" in settings:
        args += ["--context-degrees", str(settings["context_degrees"])]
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
        code=CODE["group_input"],
    log:
        "results/logs/{input_group}/group_input.log",
    resources:
        **budget("group_input"),
    shell:
        budgeted(f"group-input {{params.sources}} {{params.options}} --output {{output.pbf:q}} {DISK}")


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
        **budget("audit"),
    shell:
        budgeted(f"audit {{params.groups}} --database {{output.database:q}} {DISK}")
