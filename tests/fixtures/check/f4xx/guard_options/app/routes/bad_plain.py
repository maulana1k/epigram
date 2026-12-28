from epigram import guard


@guard.input(pii="mask")
async def get():
    return {"ok": True}
