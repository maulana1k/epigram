import asyncio
import time


def slow() -> None:
    time.sleep(1)  # sync function: run it with asyncio.to_thread


async def get():
    await asyncio.sleep(0)
    await asyncio.to_thread(slow)

    def nested() -> None:
        time.sleep(1)

    await asyncio.to_thread(nested)
    return {"ok": True}
