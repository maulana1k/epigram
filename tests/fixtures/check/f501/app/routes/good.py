import httpx


async def get():
    return {"httpx": httpx.__name__}
