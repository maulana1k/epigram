# Imports another route file under its real name before discovery reaches it.
from app.routes.target import TARGET_ID

from ..services.counter import Counter


def get(counter: Counter):
    return {"target": TARGET_ID, "loads": counter.loads()}
