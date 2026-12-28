from .._helpers import GREETING
from ..target import TARGET_ID
from ._local import SUFFIX


def get():
    return {"greeting": GREETING + SUFFIX, "target": TARGET_ID}
