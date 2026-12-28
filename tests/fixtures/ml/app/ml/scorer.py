"""Fixture Python models for the runner tests. Synthetic values only."""

import os
import time


class Scorer:
    """Doubles numbers. Special inputs drive the tests: {"sleep": s} sleeps, "raise" raises, "exit" kills the worker."""

    def load(self, config: dict) -> None:
        self.entry = config.get("entry")

    def predict(self, batch: list) -> list:
        print("scoring a batch")  # goes to stderr: must not corrupt the worker protocol
        for x in batch:
            if isinstance(x, dict) and "sleep" in x:
                time.sleep(x["sleep"])
            if x == "raise":
                raise ValueError("synthetic failure with input text")
            if x == "exit":
                os._exit(7)
        return [
            {"y": x * 2 if isinstance(x, int | float) else None, "batch": len(batch), "pid": os.getpid(), "entry": self.entry}
            for x in batch
        ]


class Short:
    def load(self, config: dict) -> None:
        pass

    def predict(self, batch: list) -> list:
        return []


class BadLoad:
    def load(self, config: dict) -> None:
        raise RuntimeError("synthetic load failure")

    def predict(self, batch: list) -> list:
        return batch


class NoPredict:
    def load(self, config: dict) -> None:
        pass
