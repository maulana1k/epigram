import os
from os import environ, getenv

from epigram import Chat, Context, chat

KEY = os.environ["OPENAI_API_KEY"]


@chat(model="fast")
async def post(req: Chat, ctx: Context):
    vendor = getenv("VENDOR_API_KEY")
    other = environ.get("VENDOR_API_KEY", "")
    del vendor, other
    return ctx.model.stream(req.messages)
