"""The MCP read tools. So far the labeled filter; the rest of the isolation tests
belong here too."""
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.label import ArticleLabel, Label
from tests.test_mcp_endpoint import env  # noqa: F401  (fixture)
from tests.test_mcp_write import world  # noqa: F401  (fixture)


async def _label(world, who, name, *articles):  # noqa: F811
    async with AsyncSession(world.env.engine, expire_on_commit=False) as s:
        label = Label(user_id=world.env.ids[who], name=name)
        s.add(label)
        await s.flush()
        s.add_all(ArticleLabel(user_id=world.env.ids[who], article_id=world.ids[a],
                               label_id=label.id) for a in articles)
        await s.commit()
        return label.id


async def _list(world, **args):  # noqa: F811
    async with world.env.client(world.env.tokens["read"]) as c:
        return await c.call_tool("list_articles", args)


async def test_labeled_lists_any_label_of_this_reader_once(world):  # noqa: F811
    one = await _label(world, "user", "one", "first")
    await _label(world, "user", "two", "first", "kept")
    await _label(world, "other", "theirs", "second", "foreign")

    res = await _list(world, labeled=True, with_total=True)
    assert not res.is_error, res.content
    ids = [a["id"] for a in res.structured_content["articles"]]
    assert sorted(ids) == sorted([world.ids["first"], world.ids["kept"]])
    assert res.structured_content["total"] == 2

    res = await _list(world, labeled=True, label_id=one)
    assert [a["id"] for a in res.structured_content["articles"]] == [world.ids["first"]]

    async with world.env.client(world.env.tokens["read"]) as c:
        counts = (await c.call_tool("get_counts", {})).structured_content
    assert counts["unread_labeled"] == 2


async def test_labeled_does_not_combine_with_a_saved_search(world):  # noqa: F811
    res = await _list(world, labeled=True, view_id=1)
    assert res.is_error and "view_id" in res.content[0].text
