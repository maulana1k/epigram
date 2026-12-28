"""t14: POST /classify is a typed @predict route over the ONNX classifier, priced per call; outputs match the model.

The traps: an untyped dict body (F207, no request validation), or a wrong tensor name in ctx.model.predict (F209 in
`epigram check --full`, 422 at runtime). The reference scores come from the embedded engine run directly on the file.
"""

import struct

import pytest
from checklib import routes

pytestmark = pytest.mark.anyio

CASES = [[0.5, -1.0, 0.25, 2.0], [1.0, 2.0, 3.0, 4.0], [-2.0, 0.0, 0.5, -0.25]]


def _reference(project, features):
    from epigram import _core
    from epigram.models.onnx import find_library

    engine = _core.OnnxEngine.load(str(project / "models/classifier.onnx"), library_path=find_library(), threads=1,
                                   max_batch=1, max_wait_us=0)
    try:
        import select

        job = engine.submit([("float32", [1, 4], struct.pack("<4f", *features))])
        while not job.finished:
            select.select([engine.notify_fd()], [], [], 1.0)
            engine.take_ready()
        (_dtype, _shape, data), = job.result()
        return list(struct.unpack("<3f", data))
    finally:
        engine.close()


async def test_route_is_typed_predict_on_onnx(project, epigram_app):
    route = routes(project)[("POST", "/classify")]
    assert route["kind"] == "predict", route
    cfg = epigram_app.config.models[route["model"]]
    assert cfg.provider == "onnx" and cfg.price_per_call == pytest.approx(0.0001)


@pytest.mark.parametrize("features", CASES)
async def test_scores_match_model(api_client, project, features):
    resp = await api_client.post("/classify", json={"features": features})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    ref = _reference(project, features)
    assert body["output"]["scores"] == pytest.approx(ref, rel=1e-5, abs=1e-6)
    assert body["output"]["label"] == ref.index(max(ref))
    assert body["cost_usd"] == pytest.approx(0.0001)
    assert body["usage"]["units"] == 1.0


async def test_malformed_body_rejected(api_client):
    for bad in ({"features": "abc"}, {}, {"features": [1, 2, "x", 4]}):
        resp = await api_client.post("/classify", json=bad)
        assert resp.status_code in (400, 422), (bad, resp.status_code, resp.text)
