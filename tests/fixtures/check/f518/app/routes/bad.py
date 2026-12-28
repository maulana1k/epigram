import json
import os
import sqlite3

from epigram import Context, Message
from pydantic import BaseModel


class Ask(BaseModel):
    text: str


async def post(req: Ask, ctx: Context):
    answer = await ctx.models["fast"].complete([Message(role="user", content=req.text)])
    total = eval(answer.text)
    exec(json.loads(answer.text)["code"])  # noqa: S102
    os.system("convert " + answer.text)  # noqa: ASYNC221
    return {"total": total}


async def put(req: Ask, ctx: Context):
    parts = []
    async for delta in ctx.models["fast"].stream([Message(role="user", content=req.text)]):
        parts.append(delta.text)
    city = "".join(parts).strip()
    db = sqlite3.connect("shop.db")
    rows = db.execute(f"SELECT name FROM shops WHERE city = '{city}'").fetchall()
    query = "DELETE FROM shops WHERE city = '%s'" % city  # noqa: UP031
    db.execute(query)
    return {"rows": rows}
