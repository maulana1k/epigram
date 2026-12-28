from boto3.session import Session


async def get():
    return {"session": str(Session())}
