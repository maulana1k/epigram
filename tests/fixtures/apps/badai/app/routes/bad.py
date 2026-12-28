from epigram.conventions.discovery import AI_ATTR


async def get():
    return "x"


setattr(get, AI_ATTR, {"kind": "chat", "options": {}})
