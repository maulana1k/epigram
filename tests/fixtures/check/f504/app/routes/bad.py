import subprocess
import time
from time import sleep

import requests


async def get():
    time.sleep(1)  # noqa: ASYNC251
    sleep(1)  # noqa: ASYNC251
    subprocess.run(["true"], check=False)  # noqa: ASYNC221
    return requests.get("http://localhost:1").json()  # noqa: ASYNC210
