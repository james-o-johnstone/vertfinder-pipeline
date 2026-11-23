rule download:
    output:
        pbf="resources/osm/{source}.osm.pbf",
        record="resources/osm/{source}.json",
    params:
        url=lambda w: SOURCES[w.source]["url"],
        size=lambda w: SOURCES[w.source]["bytes"],
        md5=lambda w: SOURCES[w.source]["md5"],
        code=CODE["download"],
    log:
        "results/logs/download/{source}.log",
    resources:
        mem_mb=MEM_MB,
    shell:
        budgeted(
            "download --url {params.url:q} --bytes {params.size} --md5 {params.md5} "
            f"--output {{output.pbf:q}} --min-free-disk-gib {DISK}"
        )
