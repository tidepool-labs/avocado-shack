"""Add one dated website letter. The store's existing history op reverses the exact list change."""
import copy

from hass import newsletter
from hass.content_model import shop_today
from hass.ops import Arg, Op, Refused
from hass.ops.store import _touch


def _add(content, args, ctx):
    if why := newsletter.problem(args["paragraphs"]):
        return Refused(why)
    if not newsletter.valid([args]):
        return Refused(newsletter.CHECK)
    earlier = content.store.get("newsletters", [])
    if (args["date"] > shop_today(ctx.now).isoformat() or earlier and args["date"] <= earlier[0]["date"]
            or any(row["paragraphs"] == args["paragraphs"] for row in earlier)):
        return Refused("A newsletter must be new and dated no later than today.")
    before = copy.deepcopy(content.store)
    content.store["newsletters"] = [args, *earlier]
    return _touch(before, content.store)


OPS = (Op(newsletter.OP, {"date": Arg("date"), "paragraphs": Arg("text_list"), "subject": Arg("text", required=False)}, _add),)
