REGION = "results/regions/{group}"
REGION_STAGES = ("graph", "elevations", "database", "way_geojson", "pmtiles")


rule graph:
    input:
        osm=lambda w: group_pbf(w.group),
    output:
        graph=temp(f"{REGION}/graph.sqlite"),
        record=f"{REGION}/stages/graph.json",
    params:
        snapshot=lambda w: f"--snapshot {GROUPS[w.group]['snapshot']}" if "snapshot" in GROUPS[w.group] else "",
        code=CODE["graph"],
    log:
        "results/logs/{group}/graph.log",
    resources:
        mem_mb=MEM_MB,
    shell:
        budgeted(
            f"graph --osm-file {{input.osm:q}} {{params.snapshot}} --graph {{output.graph:q}} --min-free-disk-gib {DISK}"
        )


rule elevations:
    input:
        graph=f"{REGION}/graph.sqlite",
    output:
        heights=temp(f"{REGION}/heights.sqlite"),
        record=f"{REGION}/stages/elevations.json",
    params:
        source=lambda w: GROUPS[w.group]["elevation_source"],
        cache=lambda w: elevation_cache(GROUPS[w.group]["elevation_source"]),
        code=CODE["elevations"],
    log:
        "results/logs/{group}/elevations.log",
    resources:
        mem_mb=MEM_MB,
    shell:
        budgeted(
            "elevations --graph {input.graph:q} --heights {output.heights:q} "
            "--elevation-source {params.source} --cache-dir {params.cache:q} "
            f"--min-free-disk-gib {DISK}"
        )


rule database:
    input:
        graph=f"{REGION}/graph.sqlite",
        heights=f"{REGION}/heights.sqlite",
    output:
        database=f"{REGION}/climbs.db",
        record=f"{REGION}/stages/database.json",
    params:
        source=lambda w: GROUPS[w.group]["elevation_source"],
        code=CODE["database"],
    log:
        "results/logs/{group}/database.log",
    resources:
        mem_mb=MEM_MB,
    shell:
        budgeted(
            "database --graph {input.graph:q} --heights {input.heights:q} --output {output.database:q} "
            f"--elevation-source {{params.source}} --min-free-disk-gib {DISK}"
        )


rule way_geojson:
    input:
        database="results/{prefix}/climbs.db",
    output:
        geojson="results/{prefix}/gradients-ways.geojson",
        record="results/{prefix}/stages/way_geojson.json",
    wildcard_constraints:
        prefix=r"regions/[^/]+|combined",
    params:
        code=CODE["way_geojson"],
    log:
        "results/logs/{prefix}/way_geojson.log",
    shell:
        logged("way-geojson --database {input.database:q} --output {output.geojson:q}")


rule pmtiles:
    input:
        geojson="results/{prefix}/gradients-ways.geojson",
    output:
        pmtiles="results/{prefix}/gradients.pmtiles",
        record="results/{prefix}/stages/pmtiles.json",
    wildcard_constraints:
        prefix=r"regions/[^/]+|combined",
    params:
        code=CODE["pmtiles"],
    log:
        "results/logs/{prefix}/pmtiles.log",
    resources:
        mem_mb=MEM_MB,
    shell:
        budgeted("pmtiles --geojson {input.geojson:q} --output {output.pmtiles:q}")


rule region_report:
    input:
        artifacts=[f"{REGION}/climbs.db", f"{REGION}/gradients-ways.geojson", f"{REGION}/gradients.pmtiles"],
        records=[f"{REGION}/stages/{name}.json" for name in REGION_STAGES],
    output:
        report=f"{REGION}/report.json",
        record=f"{REGION}/stages/report.json",
    params:
        directory=REGION,
        records=lambda w, input: " ".join(f"--input-record {shlex.quote(path)}" for path in input.records),
        source=lambda w: GROUPS[w.group]["elevation_source"],
        code=CODE["report"],
    log:
        "results/logs/{group}/report.log",
    shell:
        logged(
            "report --directory {params.directory:q} {params.records} --output {output.report:q} "
            "--build-kind regional --elevation-source {params.source}"
        )
