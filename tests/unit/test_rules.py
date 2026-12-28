"""Project rules F501 to F519 and the [check] config section.

Each rule has a fixture project under tests/fixtures/check/<code>/: files whose name contains "bad" must be reported,
every other file must not.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
from epigram.check import flow_rules, rules
from epigram.check.engine import run_check
from epigram.check.index import build_index
from epigram.config import _config_diagnostics

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "check"
RULE_OF = {
    "F501": rules.provider_sdk,
    "F502": rules.secret_literal,
    "F503": rules.route_without_test,
    "F504": rules.blocking_call,
    "F505": rules.service_imports_route,
    "F506": rules.pii_literal,
    "F507": rules.provider_key_env,
    "F510": rules.forbidden_import,
    "F511": rules.domain_imports,
    "F512": flow_rules.shared_history,
    "F513": flow_rules.never_awaited,
    "F514": flow_rules.dropped_task,
    "F515": flow_rules.request_in_system,
    "F516": flow_rules.swallowed_cancel,
    "F517": flow_rules.shared_tenant_answer,
    "F518": flow_rules.model_output_runs,
    "F519": flow_rules.chunk_too_big,
}
# Line numbers each flow rule reports in its fixture project: every bug, and nothing next to it.
FLOW_LINES = {
    "F512": {"app/routes/bad_history.py": [19, 25, 31]},
    "F513": {"app/routes/bad.py": [11, 12, 13, 15], "app/jobs/bad_save.py": [12]},
    "F514": {"app/routes/bad.py": [17, 18, 19]},
    "F515": {"app/routes/bad.py": [12, 17, 25], "app/routes/bad_prompt.py": [7, 13]},
    "F516": {"app/routes/bad.py": [10], "app/jobs/bad_job.py": [16, 26]},
    "F517": {"app/routes/bad.py": [4], "app/routes/bad_lookup.py": [11]},
    "F518": {"app/routes/bad.py": [15, 16, 17, 27, 29]},
    "F519": {"app/jobs/bad.py": [18, 25]},
}


def index_of(root: Path):
    index = build_index(root)
    index.config, diags = _config_diagnostics(root, env={})
    assert [d for d in diags if d.severity == "error"] == []
    return index


@pytest.mark.parametrize("code", list(RULE_OF))
def test_rule(code):
    assert RULE_OF[code] in rules.RULES
    root = FIXTURES / code.lower()
    index = index_of(root)
    found = list(RULE_OF[code](index))
    assert found, f"{code}: nothing reported"
    assert {d.code for d in found} == {code}
    reported = {d.file for d in found}
    positive = {rel for rel in index.files if "bad" in Path(rel).name}
    assert reported == positive, found
    for d in found:
        assert d.line and d.line >= 1 and d.hint
    if code == "F502":  # the message names the variable, never the value
        assert all("abcd1234" not in d.message and "0000" not in d.message for d in found)
    if code == "F504":
        names = sorted(d.message.split()[2] for d in found if d.file == "app/routes/bad.py")
        assert names == ["requests.get()", "subprocess.run()", "time.sleep()", "time.sleep()"]
    if code == "F506":  # kinds only: the message never holds the value
        assert sorted(d.message.split("(")[1].rstrip(")") for d in found) == ["card", "nik", "npwp", "phone"]
        assert all(v not in d.message for d in found for v in ("5424", "9946", "99.328", "7946"))
        nik = next(d for d in found if "(nik)" in d.message)
        assert nik.line == 4  # line inside the triple-quoted string
    if code == "F507":
        assert sorted(d.line for d in found) == [6, 11, 12]
        assert {d.message.split()[-2] for d in found} == {"OPENAI_API_KEY", "VENDOR_API_KEY"}
    if code == "F510":
        assert {d.message for d in found} == {"call storage through app/services/storage.py"}
    if code == "F511":
        kinds = sorted(d.message.split(" imports ")[1].rsplit(" ", 1)[0] for d in found)
        assert kinds == sorted([
            "a route module", "an adapter module", "the HTTP client", "the epigram runtime module",
            "the epigram runtime module", "the provider SDK", "the storage module", "the storage module",
        ]), found


@pytest.mark.parametrize("code", list(FLOW_LINES))
def test_flow_rule_lines(code):
    found = RULE_OF[code](index_of(FIXTURES / code.lower()))
    lines: dict[str, list[int]] = {}
    for d in found:
        lines.setdefault(d.file, []).append(d.line)
    assert {f: sorted(ls) for f, ls in lines.items()} == FLOW_LINES[code], found


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")


ROUTE = """
import time

from epigram import Chat, Context, chat


@chat(model="fast")
async def post(req: Chat, ctx: Context):
    time.sleep(0)
    return ctx.model.stream(req.messages)
"""

TOML = """
edition = "2026"

[models.fast]
provider = "mock"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
"""


def test_disable_records_f802(tmp_path):
    write(tmp_path, {"epigram.toml": TOML, "app/routes/chat.py": ROUTE})
    before = run_check(tmp_path)
    assert {(d.code, d.severity) for d in before.diagnostics} == {("F503", "warning"), ("F504", "error")}
    assert not before.ok

    write(tmp_path, {"epigram.toml": TOML + '\n[check]\ndisable = ["F503"]\nseverity = { F504 = "warning" }\n'})
    after = run_check(tmp_path)
    assert after.ok
    assert sorted((d.code, d.severity) for d in after.diagnostics) == [
        ("F504", "warning"), ("F701", "info"), ("F701", "info"), ("F802", "warning"), ("F802", "warning"),
    ]
    f802 = sorted(d.message for d in after.diagnostics if d.code == "F802")
    assert f802[0].startswith("[check] changes the severity of F504 to warning")
    assert f802[1].startswith("[check] disables F503")
    assert all(d.file == "epigram.toml" and d.line for d in after.diagnostics if d.code == "F802")

    # F802 itself cannot be disabled: every change stays visible.
    write(tmp_path, {"epigram.toml": TOML + '\n[check]\ndisable = ["F503", "F802"]\n'})
    assert sum(d.code == "F802" for d in run_check(tmp_path).diagnostics) == 2

    # Unknown codes are config errors with a "did you mean" hint.
    write(tmp_path, {"epigram.toml": TOML + '\n[check]\ndisable = ["F5O3"]\nseverity = { F504 = "loud" }\n'})
    _, diags = _config_diagnostics(tmp_path, env={})
    by_code = {d.code: d for d in diags}
    assert by_code["F101"].message == "check.disable: unknown diagnostic code 'F5O3'"
    assert by_code["F101"].hint == "did you mean 'F503'?"
    assert "check.severity.F504" in by_code["F102"].message
    result = run_check(tmp_path)
    assert {d.code for d in result.diagnostics} >= {"F101", "F102"} and not result.ok


# -- F502 coverage. Fake values are built at runtime so this file holds no key-shaped literal. ---------
FAKE = "x" * 24


def f502_lines(tmp_path: Path, source: str) -> dict[int, str]:
    write(tmp_path, {"epigram.toml": TOML})
    (tmp_path / "app").mkdir(exist_ok=True)
    (tmp_path / "app" / "creds.py").write_text(source, encoding="utf-8")
    return {d.line: d.message for d in rules.secret_literal(index_of(tmp_path))}


def test_f502_positives(tmp_path):
    lines = [
        f'CONFIG = {{"api_key": "{FAKE}"}}',                       # 1 dict entry
        f'client = make_client(api_key="{FAKE}")',                 # 2 keyword argument
        f'HEADERS = {{"Authorization": "Bearer {FAKE}"}}',         # 3 header value
        f'STRIPE = "{"sk_live_" + FAKE}"',                         # 4 prefixes on names without "key"
        f'RESTRICTED = "{"rk_live_" + FAKE}"',                     # 5
        f'GOOGLE = "{"AIza" + FAKE}"',                             # 6
        f'GH = "{"github_pat_" + FAKE}"',                          # 7
        f'OAUTH = "{"gho_" + FAKE}"',                              # 8
        f'GITLAB = "{"glpat-" + FAKE}"',                           # 9
        f'call(header="Bearer {"sk_live_" + FAKE}")',              # 10 prefix after "Bearer "
        f'session_token: str = "{FAKE}"',                          # 11 annotated assignment
    ]
    found = f502_lines(tmp_path, "\n".join(lines) + "\n")
    assert sorted(found) == list(range(1, len(lines) + 1)), found
    assert "'api_key'" in found[1] and "'api_key'" in found[2] and "'Authorization'" in found[3]
    assert "'sk_live_'" in found[4] and "'glpat-'" in found[9]
    assert all(FAKE not in m for m in found.values())  # never the value


def test_f502_negatives(tmp_path):
    lines = [
        'CONFIG = {"api_key": "<your-api-key-here>"}',               # placeholder
        'client = make_client(api_key="MY_PROVIDER_API_KEY_NAME")',  # an env var name
        'HEADERS = {"Authorization": "Bearer <token>"}',             # placeholder after Bearer
        'HELP = {"password": "use a long passphrase with spaces"}',  # whitespace
        'short = make_client(token="abc")',                          # too short
        f'OTHER = {{"region": "{FAKE}"}}',                           # name is not secret-like
        f'call(model="{FAKE}")',
        'NOTE = "sk_live_"',                                         # prefix alone
        'HEADERS2 = {"Authorization": "Bearer"}',
    ]
    assert f502_lines(tmp_path, "\n".join(lines) + "\n") == {}


def test_f502_plain_words_under_key_or_token(tmp_path):
    """Words joined by separators name something: a cache key, a token type. Under a name for a credential they
    are still reported, and so is anything that does not read as words."""
    quiet = [
        'CACHE_KEY = "orders:list:by-status"',
        'BODY = {"token_type": "authorization_code_v2"}',
        'sort(key="created_at.descending")',
    ]
    assert f502_lines(tmp_path, "\n".join(quiet) + "\n") == {}
    loud = [
        'DB_PASSWORD = "correct-horse-battery-staple"',
        'client_secret = "orders-list-by-status"',
        'API_KEY = "my-company-internal-key"',
        'access_token = "orders-list-by-status"',
        'apiKey = "my-company-internal-key"',
        'CACHE_KEY = "orders:list:9f3kQz81LmXw"',
        'token = "qwertyuiopasdfghjk"',
        'token = "tok-abcdef-123456"',
        f'CACHE_KEY = "{"sk-" + "live-words-only-here"}"',
    ]
    found = f502_lines(tmp_path, "\n".join(loud) + "\n")
    assert sorted(found) == list(range(1, len(loud) + 1)), found


def test_f506_fixture_data_files(tmp_path):
    write(tmp_path, {
        "epigram.toml": TOML,
        "tests/fixtures/users.jsonl": '{"name": "x", "nik": "9946542604415789"}\n{"email": "a@example.org"}\n',
        "tests/fixtures/notes.txt": "contact: test+budi@example.net\n",
        "tests/fixtures/image.bin": "9946542604415789",
    })
    found = list(rules.pii_literal(index_of(tmp_path)))
    assert [(d.file, d.line, d.message) for d in found] == [
        ("tests/fixtures/users.jsonl", 1, "fixture data looks like personal data (nik)")]


def test_a_file_is_walked_once_and_paths_limit_the_rules(tmp_path, monkeypatch):
    """The cost on a large project: one walk for each file, and no per-file rule on files outside PATHS."""
    import ast

    from epigram.check import index as index_mod
    from epigram.check.rules import blocking_call

    (tmp_path / "app").mkdir()
    for name in ("one", "two"):
        (tmp_path / "app" / f"{name}.py").write_text("import time\nasync def f():\n    time.sleep(1)\n")
    walked = []
    real = ast.walk
    monkeypatch.setattr(index_mod.ast, "walk", lambda node: walked.append(node) or real(node))
    whole = index_mod.build_index(tmp_path)
    assert [d.file for _ in range(3) for d in blocking_call(whole)] == ["app/one.py", "app/two.py"] * 3
    assert len(walked) == 2
    scoped = index_mod.build_index(tmp_path, [tmp_path / "app" / "two.py"])
    assert [d.file for d in blocking_call(scoped)] == ["app/two.py"]
    assert len(walked) == 3
