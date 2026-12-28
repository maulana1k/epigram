import boto3


async def get():
    return {"client": str(boto3.client("s3"))}
