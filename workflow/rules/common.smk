import re
import shlex

from vertfinder_pipeline.code_hash import stage_code_hash

SOURCES = config["sources"]
GROUPS = config["groups"]


def budget(rule_name):
    gib = config["stage_max_rss_gib"].get(rule_name, config["max_rss_gib"])
    return {
        "mem_mb": int(gib * 1024),
        "max_rss_gib": str(gib),
        "min_free_disk_gib": str(config["min_free_disk_gib"]),
    }


DISK = "--min-free-disk-gib {resources.min_free_disk_gib}"


def _check_config():
    for group, settings in GROUPS.items():
        for source in settings["sources"]:
            if source not in SOURCES:
                raise ValueError(f"Group {group} references unknown source {source}")
        if "context_degrees" in settings and "coverage" not in settings:
            raise ValueError(f"Group {group} sets context_degrees without coverage")
        if "snapshot" not in settings and any("url" in SOURCES[s] for s in settings["sources"]):
            raise ValueError(f"Group {group} has a downloaded source and needs a snapshot")
        settings.setdefault("elevation_source", config["elevation_source"])
    for source in SOURCES:
        snapshots = {g: s["snapshot"] for g, s in GROUPS.items() if source in s["sources"] and "snapshot" in s}
        if len(set(snapshots.values())) > 1:
            raise ValueError(f"Source {source} is used by groups with different snapshots: {', '.join(sorted(snapshots))}")


_check_config()

URL_SOURCES = sorted(s for s, settings in SOURCES.items() if "url" in settings)
INPUT_GROUPS = sorted(g for g, s in GROUPS.items() if len(s["sources"]) > 1 or "coverage" in s)


def _alternatives(names):
    return "|".join(re.escape(name) for name in names) or "(?!)"


wildcard_constraints:
    source=_alternatives(URL_SOURCES),
    group=_alternatives(sorted(GROUPS)),
    input_group=_alternatives(INPUT_GROUPS),


def source_pbf(source):
    settings = SOURCES[source]
    return settings["path"] if "path" in settings else f"resources/osm/{source}.osm.pbf"


def group_pbf(group):
    if group in INPUT_GROUPS:
        return f"results/groups/{group}/input.osm.pbf"
    return source_pbf(GROUPS[group]["sources"][0])


def source_groups(source):
    return sorted(g for g, settings in GROUPS.items() if source in settings["sources"])


def source_snapshot(source):
    return next((GROUPS[g]["snapshot"] for g in source_groups(source) if "snapshot" in GROUPS[g]), None)


def raw_sources():
    return sorted({source_pbf(s) for settings in GROUPS.values() for s in settings["sources"]})


def elevation_cache(source):
    return f"{config['elevation_cache']}/{source}"


def code(entries, data_files=(), tools=()):
    return stage_code_hash(entries, data_files=["stages.py", *data_files], tools=tools)


CODE = {
    "download": code(["osm_acquisition"]),
    "group_input": code(["osm_extract"]),
    "audit": code(["source_ownership"]),
    "graph": code(["disk_graph", "disk_chaining", "osm_acquisition", "options"]),
    "elevations": code(["disk_pipeline", "options"]),
    "database": code(["disk_pipeline", "options"], data_files=["gap_model.json"]),
    "way_geojson": code(["process"]),
    "pmtiles": code([], tools=["tippecanoe"]),
    "merge": code(["regional_assembly"]),
    "places": code(["places", "hubs"]),
    "report": code(
        ["regional_artifacts", "toolchain", "options"],
        data_files=["validate_pmtiles.mjs"],
        tools=["node", "pmtiles"],
    ),
}


def stage(command):
    return f"python -m vertfinder_pipeline.stages {command} --record {{output.record:q}}"


def budgeted(command):
    return (
        "python -m vertfinder_pipeline.budget --record {output.record:q} --log {log:q} "
        f"--max-rss-gib {{resources.max_rss_gib}} {DISK} -- {stage(command)}"
    )


def logged(command):
    return f"{stage(command)} > {{log:q}} 2>&1"
