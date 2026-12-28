from epigram.conventions.discovery import AI_ATTR


async def post():
    return "ai"


setattr(post, AI_ATTR, {"kind": "chat", "options": {"model": "fast"}})
