import asyncio

from epigram import service


async def work() -> None:
    await asyncio.sleep(0)


@service
class Poller:
    def __init__(self) -> None:
        self.tasks: set[asyncio.Task] = set()

    async def startup(self) -> None:
        self.main = asyncio.create_task(work())
        task = asyncio.create_task(work())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def once(self) -> None:
        async with asyncio.TaskGroup() as tg:
            tg.create_task(work())  # the group keeps it and waits for it
        await asyncio.create_task(work())
        pair = [asyncio.create_task(work()), asyncio.create_task(work())]
        await asyncio.gather(*pair)
