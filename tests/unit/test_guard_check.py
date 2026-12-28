"""Guard coverage in `epigram check` (F406 to F409, F806), the ledger kinds `custom_guard` and `guard_weakened`,
`epigram generate guard` and the `epigram doctor` guard summary. Fixtures: tests/fixtures/check/f4xx and f8xx."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from epigram.check.engine import run_check
from epigram.cli.main import main

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "check"


def _project(tmp_path: Path, name: str) -> Path:
    root = tmp_path / "project"
    shutil.copytree(FIXTURES / name, root)  # `epigram check` writes .epigram/ in the project
    return root


def _found(result, code: str) -> list:
    return [d for d in result.diagnostics if d.code == code]


def _files(result, code: str) -> list[str]:
    return sorted({Path(d.file).name for d in _found(result, code)})


def test_f406_reports_every_misuse_once(tmp_path):
    result = run_check(_project(tmp_path, "f4xx/guard_options"))
    found = _found(result, "F406")
    assert sorted(Path(d.file).name for d in found) == [
        "bad_fallback.py", "bad_on_fail.py", "bad_option.py", "bad_plain.py", "bad_predict_schema.py",
        "bad_repeated.py", "bad_value.py",
    ]  # one each: the copy discovery raises is dropped, and good.py is not reported
    assert all(d.line for d in found)
    assert next(d for d in found if d.file.endswith("bad_option.py")).hint == "did you mean 'max_chars'?"
    assert not result.ok


@pytest.mark.parametrize(("name", "code"), [("f4xx/schema", "F407"), ("f4xx/buffered", "F409")])
def test_route_checks(tmp_path, name, code):
    result = run_check(_project(tmp_path, name))
    assert _files(result, code) == ["bad.py"]


def test_f407_follows_the_fallback_chain(tmp_path):
    root = _project(tmp_path, "f4xx/schema")
    toml, bad = root / "epigram.toml", root / "app" / "routes" / "bad.py"
    toml.write_text(toml.read_text().replace("[models.hosted]\n", '[models.hosted]\nfallback = ["local"]\n'))
    bad.write_text(bad.read_text().replace('model="local"', 'model="hosted"'))
    assert "bad.py" in _files(run_check(root), "F407")


def test_f408_prompt_references(tmp_path):
    result = run_check(_project(tmp_path, "f4xx/prompts"))
    assert sorted((Path(d.file).name, d.message) for d in _found(result, "F408")) == [
        ("bad.py", "prompt 'suport' does not exist"),
        ("bad.py", "prompt 'support@v9' does not exist"),
        ("bad_latest.py", "prompt= must be \"name@vN\" (an explicit version); got 'support@latest'"),
        ("bad_route.py", "prompt 'support@v2' does not exist"),
    ]


def test_paths_scope_limits_guard_checks(tmp_path):
    root = _project(tmp_path, "f4xx/guard_options")
    result = run_check(root, paths=[root / "app" / "routes" / "good.py"])
    # The api stage reports nothing outside PATHS; discovery always covers the whole project and stops at its first.
    (only,) = _found(result, "F406")
    assert only.line is None and not only.file.endswith("good.py")


def test_f806_policy_stage_and_ledger(tmp_path):
    root = _project(tmp_path, "f8xx/weakened")
    result = run_check(root)
    (warning,) = _found(result, "F806")
    assert warning.file == "epigram.toml" and warning.line == 9
    entries = json.loads((root / ".epigram" / "ledger.json").read_text())["entries"]
    assert [(e["kind"], e["where"]) for e in entries] == [
        ("custom_guard", "app/routes/chat.py:6"),
        ("custom_guard", "app/routes/chat.py:7"),
        ("guard_weakened", "epigram.toml:9"),
    ]
    assert entries[1]["bypasses"] == ["built-in guards (the output check polite is project code)"]


def test_f806_block_without_secret_policy_stage_and_ledger(tmp_path):
    """output_pii = "block" with detectors lacking "secret" is weakened like "mask" without it."""
    root = _project(tmp_path, "f8xx/weakened")
    toml = root / "epigram.toml"
    toml.write_text(toml.read_text().replace("[guard]\n", '[guard]\noutput_pii = "block"\n'))
    result = run_check(root)
    (warning,) = _found(result, "F806")
    assert warning.file == "epigram.toml" and "secret" in warning.message
    entries = json.loads((root / ".epigram" / "ledger.json").read_text())["entries"]
    (weak,) = [e for e in entries if e["kind"] == "guard_weakened"]
    assert weak["where"] == "epigram.toml:10" and "output_detectors" in weak["bypasses"][0]


def test_f806_disabled_by_check_config(tmp_path):
    root = _project(tmp_path, "f8xx/weakened")
    toml = root / "epigram.toml"
    toml.write_text(toml.read_text() + '\n[check]\ndisable = ["F806"]\n')
    result = run_check(root)
    assert not _found(result, "F806")
    assert _found(result, "F802")


def test_generate_guard(tmp_path, capsys):
    root = _project(tmp_path, "f4xx/buffered")
    assert main(["generate", "guard", "no-competitors", "--root", str(root), "--dry-run", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["file"] == "app/guards/no_competitors.py" and data["function"] == "no_competitors"
    assert not (root / data["file"]).exists()

    assert main(["generate", "guard", "no-competitors", "--root", str(root)]) == 0
    assert (root / data["file"]).read_text() == data["files"][0]["content"]
    assert main(["generate", "guard", "no-competitors", "--root", str(root)]) == 1  # never overwritten
    result = run_check(root)
    assert result.ok, result.diagnostics  # the generated guard passes discovery (F212)


@pytest.mark.parametrize("name", ["class", "1guard", "../x", "a.b", ""])
def test_generate_guard_bad_name(tmp_path, name):
    root = _project(tmp_path, "f4xx/buffered")
    before = sorted(root.rglob("*.py"))
    assert main(["generate", "guard", name, "--root", str(root)]) == 2
    assert sorted(root.rglob("*.py")) == before


def test_doctor_guard_summary(tmp_path, capsys):
    root = _project(tmp_path, "f8xx/weakened")
    (root / "rules.txt").write_text("zebracorp\n")
    (root / "app" / "routes" / "open.py").write_text(
        "from epigram import Chat, Context, chat, guard, stream\n\n\n"
        '@chat(model="fast", unsafe_no_guard=True)\n'
        '@guard.input(blocklist="rules.txt", max_chars=50)\n'
        "async def post(req: Chat, ctx: Context) -> stream[str]:\n"
        "    return ctx.model.stream(req.messages)\n"
    )
    assert main(["doctor", "--root", str(root), "--json"]) == 0
    out = capsys.readouterr().out
    assert "zebracorp" not in out  # phrases are never printed
    data = json.loads(out)["data"]
    routes = {r["path"]: r for r in data["guards"]["routes"]}
    assert routes["/chat"]["input"]["custom"] == ["polite"] == routes["/chat"]["output"]["custom"]
    assert routes["/open"]["unsafe_no_guard"] is True
    assert routes["/open"]["output"]["pii"] == "allow"
    assert routes["/open"]["input"]["blocklist"] == {"source": "rules.txt", "phrases": 1}
    assert routes["/open"]["input"]["max_chars"] == 50
    messages = [c["message"] for c in data["checks"] if c["status"] == "warn"]
    assert any("F806" in m for m in messages) and any("unsafe_no_guard" in m for m in messages)

    assert main(["doctor", "--root", str(root)]) == 0
    text = capsys.readouterr().out
    assert "Guards" in text and "blocklist rules.txt (1)" in text and "zebracorp" not in text


WEAK_TOML = """edition = "2026"

[models.fast]
provider = "mock"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0

[models.safety]
provider = "safe"
endpoint = "/check"
price_per_call = 0.0

[providers.safe]
base_url = "https://example.test/v1"
protocol = "http"

[guard]
images = "allow"
links = "allow"
hidden_text = "allow"
injection = "off"

[guard.classifier]
model = "safety"
format = "scores"
on_error = "allow"

[profile.prod.guard]
mode = "observe"
"""
WEAK_ROUTE = """from epigram import Chat, Context, chat, guard, stream


@chat(model="fast")
@guard.input(injection="off", mode="observe")
@guard.output(images="allow", pii="allow")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""


def _weak(tmp_path: Path) -> Path:
    root = _project(tmp_path, "f8xx/weakened")
    (root / "epigram.toml").write_text(WEAK_TOML)
    (root / "app" / "routes" / "chat.py").write_text(WEAK_ROUTE)
    return root


def _line(needle: str) -> int:
    return WEAK_TOML.splitlines().index(needle) + 1


def test_new_guard_options_in_check_and_ledger(tmp_path):
    root = _weak(tmp_path)
    result = run_check(root, profile="prod")
    at = {(d.code, d.line) for d in result.diagnostics if d.file == "epigram.toml" and d.code.startswith("F80")}
    assert at == {
        ("F806", _line('images = "allow"')), ("F806", _line('hidden_text = "allow"')),
        ("F807", _line('on_error = "allow"')), ("F808", _line('mode = "observe"')),
        ("F805", _line("[guard.classifier]") + 1),
    }
    assert [d.file for d in _found(result, "F808") if d.file != "epigram.toml"] == ["app/routes/chat.py"]
    entries = json.loads((root / ".epigram" / "ledger.json").read_text())["entries"]
    weak = [(e["where"], e["bypasses"][0]) for e in entries if e["kind"] == "guard_weakened"]
    for key, line in (("images", 'images = "allow"'), ("links", 'links = "allow"'), ("hidden_text", 'hidden_text = "allow"'),
                      ("injection", 'injection = "off"'), ("classifier.on_error", 'on_error = "allow"'),
                      ("mode", 'mode = "observe"')):
        assert [w for w, b in weak if f"[guard] {key}:" in b] == [f"epigram.toml:{_line(line)}"], key
    route = sorted(b for w, b in weak if w.startswith("app/routes/chat.py:"))
    assert len(route) == 4 and all("guard.input" in b or "guard.output" in b for b in route)
    (sent,) = [e for e in entries if e["kind"] == "text_export"]
    assert sent["where"] == f"epigram.toml:{_line('[guard.classifier]') + 1}" and "safety" in sent["bypasses"][0]


def test_observe_mode_in_dev_is_not_a_finding(tmp_path):
    root = _weak(tmp_path)
    result = run_check(root, profile="dev")
    assert not _found(result, "F808")
    entries = json.loads((root / ".epigram" / "ledger.json").read_text())["entries"]
    assert not [e for e in entries if "observe" in e["bypasses"][0]]


def test_guard_key_line_reads_the_profile_table(tmp_path):
    from epigram.check.index import build_index
    from epigram.ledger import guard_key_line

    root = _weak(tmp_path)
    toml = root / "epigram.toml"
    toml.write_text(WEAK_TOML + 'images = "strip"\n')
    index = build_index(root, None)
    assert guard_key_line(index, "images", "prod") == len(WEAK_TOML.splitlines()) + 1
    assert guard_key_line(index, "images", "dev") == _line('images = "allow"')
    assert guard_key_line(index, "model", "dev") is None  # not in [guard]
    toml.write_text('[guard]\nclassifier = { model = "x" }\n')
    assert guard_key_line(build_index(root, None), "classifier.model", "dev") == 2


def test_doctor_shows_the_new_guard_options(tmp_path, capsys):
    root = _weak(tmp_path)
    assert main(["doctor", "--root", str(root), "--profile", "prod", "--json"]) in (0, 1)
    data = json.loads(capsys.readouterr().out)["data"]
    d = data["guards"]["defaults"]
    assert (d["mode"], d["images"], d["links"], d["hidden_text"], d["injection"]) == ("observe", "allow", "allow", "allow", "off")
    assert data["guards"]["classifier"] == {"model": "safety", "format": "scores", "on_error": "allow", "hosted": True}
    (route,) = data["guards"]["routes"]
    assert route["input"]["mode"] == "observe" and route["input"]["injection"] == "off"
    assert route["output"]["images"] == "allow" and route["output"]["link_hosts"] == []
    warned = " ".join(c["message"] for c in data["checks"] if c["status"] == "warn")
    for part in ("F805", "F806", "F807", "F808", "images", "links", "route POST /chat"):
        assert part in warned, part
    assert main(["doctor", "--root", str(root), "--profile", "prod"]) in (0, 1)
    text = capsys.readouterr().out
    assert "mode observe" in text and "hidden_text allow" in text and "images allow" in text and "classifier" in text


def test_doctor_table_names_every_check(tmp_path, capsys):
    root = _project(tmp_path, "f8xx/weakened")
    (root / "epigram.toml").write_text(WEAK_TOML.split("[guard]")[0] + '[guard]\nuntrusted = "drop"\n\n'
                                       '[guard.classifier]\nmodel = "safety"\nformat = "scores"\n')
    (root / "app" / "routes" / "chat.py").write_text(
        WEAK_ROUTE.replace('injection="off", mode="observe"', 'injection="block", moderation={"abuse": "block"}')
        .replace('images="allow", pii="allow"',
                 'images="block", links="strip", link_hosts=["cdn.example.com"], leak="observe", mode="observe"'))
    main(["doctor", "--root", str(root)])
    text = capsys.readouterr().out
    for part in ("mode enforce", "mode observe", "hidden_text strip", "injection block", "moderation abuse=block",
                 "images block", "links strip", "link_hosts cdn.example.com", "leak observe", "untrusted drop"):
        assert part in text, part
