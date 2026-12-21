"""Order of the pending queue"""

import pytest

from gbs.build.context import BuildContext


@pytest.mark.asyncio
async def test_add_pending_before(tmp_path):
    ctx = BuildContext(base_output_path=tmp_path)
    a, b, c = (ctx.get_resource(tmp_path / n, file_type="vhdl") for n in "abc")
    ctx.add_pending(a)
    ctx.add_pending(b)

    ctx.add_pending(c, before=b)

    assert [r.path.name for r in ctx.filter_pending()] == ["a", "c", "b"]


@pytest.mark.asyncio
async def test_add_pending_before_a_missing_resource_appends(tmp_path):
    ctx = BuildContext(base_output_path=tmp_path)
    a, b = (ctx.get_resource(tmp_path / n, file_type="vhdl") for n in "ab")
    ctx.add_pending(a)

    ctx.add_pending(b, before=ctx.get_resource(tmp_path / "gone"))

    assert [r.path.name for r in ctx.filter_pending()] == ["a", "b"]
