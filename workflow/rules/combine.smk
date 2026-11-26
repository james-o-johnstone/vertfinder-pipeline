COMBINED = "results/combined"
COMBINED_STAGES = ("merge", "places", "way_geojson", "pmtiles")
WIKIDATA_CACHE = "resources/wikidata-population.json"


rule merge:
    input:
        databases=expand("results/regions/{group}/climbs.db", group=sorted(GROUPS)),
        reports=expand("results/regions/{group}/report.json", group=sorted(GROUPS)),
        audit="results/ownership.json",
    output:
        merged=temp(f"{COMBINED}/merged.db"),
        staging=temp(f"{COMBINED}/staging.db"),
        record=f"{COMBINED}/stages/merge.json",
    params:
        regions=" ".join(
            "--region " + shlex.quote(f"{group}=results/regions/{group}/climbs.db") for group in sorted(GROUPS)
        ),
        code=CODE["merge"],
    log:
        "results/logs/combined/merge.log",
    resources:
        **budget("merge"),
    shell:
        budgeted("merge {params.regions} --output {output.merged:q} --staging {output.staging:q}")


rule places:
    input:
        merged=f"{COMBINED}/merged.db",
        osm=raw_sources() if config["places"] else [],
    output:
        database=f"{COMBINED}/climbs.db",
        record=f"{COMBINED}/stages/places.json",
    params:
        osm=lambda w, input: " ".join(f"--osm-file {shlex.quote(path)}" for path in input.osm),
        places=config["places"],
        wikidata_cache=WIKIDATA_CACHE,
        code=CODE["places"],
    log:
        "results/logs/combined/places.log",
    resources:
        **budget("places"),
    shell:
        budgeted(
            "places --merged {input.merged:q} {params.osm} --wikidata-cache {params.wikidata_cache:q} "
            "--output {output.database:q}"
        )


rule combined_report:
    input:
        artifacts=[f"{COMBINED}/climbs.db", f"{COMBINED}/gradients-ways.geojson", f"{COMBINED}/gradients.pmtiles"],
        records=[f"{COMBINED}/stages/{name}.json" for name in COMBINED_STAGES],
    output:
        report=f"{COMBINED}/report.json",
        record=f"{COMBINED}/stages/report.json",
    params:
        records=lambda w, input: " ".join(f"--input-record {shlex.quote(path)}" for path in input.records),
        sources=" ".join(
            f"--elevation-source {GROUPS[group]['elevation_source']}" for group in sorted(GROUPS)
        ),
        code=CODE["report"],
    log:
        "results/logs/combined/report.log",
    shell:
        logged(
            f"report --directory {COMBINED} {{params.records}} --output {{output.report:q}} "
            "--build-kind combined {params.sources}"
        )
