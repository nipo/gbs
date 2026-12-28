"""Sources of the reference modules of a DFX platform, for any backend"""

from __future__ import annotations

from ..build.context import BuildContext
from ..build.task import Resource

__all__ = ["reference_sources"]


def reference_sources(context: BuildContext, partition: str) -> list[Resource]:
    """Sources of the reference module of a partition and its dependencies"""
    fileset = context.dfx_filesets[partition]
    resources: list[Resource] = []
    for name in fileset.partitions:
        generated = context.generated_sources.get(name)
        if generated:
            # Built from a description: what a plugin generated from it
            resources.extend(r for r in generated if r not in resources)
            continue
        resources.extend(
            context.source_resource_get(name, source, context.plan.types_with_library)
            for source in fileset.sources.get(name, []))
    return resources
