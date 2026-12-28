import ast
import sqlite3

from epigram import Context, Message
from pydantic import BaseModel

COLUMNS = {"name", "city"}


class Ask(BaseModel):
    text: str


class Workflow:
    def execute(self, step: str) -> None:
        """Not a database."""


async def post(req: Ask, ctx: Context):
    answer = await ctx.models["fast"].complete([Message(role="user", content=req.text)])
    total = ast.literal_eval(answer.text)
    limit = int(answer.text)
    column = answer.text.strip()
    if column not in COLUMNS:
        return {"error": "unknown column"}
    db = sqlite3.connect("shop.db")
    db.execute("SELECT name FROM shops WHERE city = ?", (answer.text,))
    db.execute(f"SELECT name FROM shops LIMIT {limit}")
    db.execute(f"SELECT {column} FROM shops")
    Workflow().execute(f"send {answer.text}")
    return {"total": total}
