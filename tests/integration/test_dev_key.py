"""Only the dev profile accepts the admin key that `epigram dev` makes (decision A33)."""

import logging

import pytest
from _harness import write_app
from epigram.config import load_config
from epigram.storage import DEV_KEY_FILE, db_path
from epigram.storage.sqlite import SqliteStore
from epigram.testing import make_client, running_app

pytestmark = pytest.mark.anyio
ROUTE = "async def get():\n    return {'ok': True}\n"


async def _status(root, data, profile, key):
    async with running_app(root, data_dir=data, profile=profile) as app, make_client(app) as client:
        headers = {"Authorization": f"Bearer {key or app.dev_key}"}
        return app.dev_key, [(await client.get(p, headers=headers)).status_code for p in ("/a", "/metrics")]


async def test_other_profiles_refuse_the_dev_key(tmp_path, caplog):
    root = write_app(tmp_path / "p", "", {"app/routes/a.py": ROUTE})
    data = tmp_path / "d"
    key, codes = await _status(root, data, "dev", None)
    assert key and codes == [200, 200]
    (data / DEV_KEY_FILE).unlink()  # the database alone is enough to know the key
    with caplog.at_level(logging.WARNING, logger="epigram.app"):
        _, codes = await _status(root, data, "prod", key)
    assert codes == [401, 401]
    assert "admin key of `epigram dev`" in caplog.text and key not in caplog.text
    _, codes = await _status(root, data, "dev", key)
    assert codes == [200, 200]


async def test_a_dev_key_made_before_the_mark_gets_it(tmp_path):
    root = write_app(tmp_path / "p", "", {"app/routes/a.py": ROUTE})
    data = tmp_path / "d"
    key, _ = await _status(root, data, "dev", None)
    config = load_config(root, "dev", env={"EPIGRAM__STORAGE__PATH": str(data)})
    store = SqliteStore(db_path(config))
    await store.run(lambda c: store._tx(c, lambda: c.execute("UPDATE api_keys SET dev = 0")))
    await store.close()
    assert (await _status(root, data, "dev", None))[0] == key
    assert (await _status(root, data, "prod", key))[1] == [401, 401]
