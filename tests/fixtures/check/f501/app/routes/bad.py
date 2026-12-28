import openai

client = openai.OpenAI()


async def get():
    return {"client": str(client)}
