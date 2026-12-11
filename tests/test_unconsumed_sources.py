"""Tests for the check that every enumerated source is read by the plan."""

from types import SimpleNamespace

import pytest

from gbs.build.context import BuildContext
from gbs.build.task import ResourceTypology
from gbs.planner.planner import PlanningError
from gbs.project.project import PlanRealization


def context_with(tmp_path, typologies):
    ctx = BuildContext()
    for name, typology in typologies.items():
        ctx.add_pending(ctx.get_resource(
            tmp_path / name, file_type="some-type", typology=typology))
    return ctx


def realization(ctx, partial):
    """Stands for a PlanRealization: dispatch() only reads these"""
    return SimpleNamespace(
        build_ctx=ctx,
        project=SimpleNamespace(partial_source_coverage=partial),
    )


async def test_only_sources_are_reported(tmp_path):
    ctx = context_with(tmp_path, {
        "b.src": ResourceTypology.SOURCE,
        "a.src": ResourceTypology.SOURCE,
        "i": ResourceTypology.INTERMEDIATE,
        "d": ResourceTypology.DEFINITION,
    })

    assert [r.path.name for r in ctx.get_pending_unconsumed_sources()] == ["a.src", "b.src"]


async def test_dispatch_fails_on_unconsumed_source(tmp_path):
    ctx = context_with(tmp_path, {"a.src": ResourceTypology.SOURCE})

    with pytest.raises(PlanningError, match=r"some-type at .*a\.src"):
        await PlanRealization.dispatch(realization(ctx, partial=False))


async def test_partial_coverage_tolerates_unconsumed_source(tmp_path):
    ctx = context_with(tmp_path, {"a.src": ResourceTypology.SOURCE})

    await PlanRealization.dispatch(realization(ctx, partial=True))
