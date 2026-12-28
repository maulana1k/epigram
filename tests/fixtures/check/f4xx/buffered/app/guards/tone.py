from epigram import Context, GuardResult


async def polite(text: str, ctx: Context) -> GuardResult:
    return GuardResult.ok()
