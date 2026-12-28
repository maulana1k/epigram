"""Hexagonal app layout (decision A21): `[adapters]` in epigram.toml, ports resolved to the chosen adapter by
dependency injection, `epigram generate port` and `epigram generate adapter`, and the chat template's worked example."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest
from epigram.check.engine import run_check
from epigram.cli.main import main
from epigram.config import _config_diagnostics, load_config
from epigram.errors import StartupError
from epigram.testing import make_client, running_app

pytestmark = pytest.mark.anyio

TOML = """edition = "2026"

[models.fast]
provider = "mock"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
"""

PORT = '''
from typing import Protocol


class Mailer(Protocol):
    async def send(self, to: str, text: str) -> str: ...
'''

ROUTE = '''
from pydantic import BaseModel

from app.ports.mailer import Mailer


class Mail(BaseModel):
    to: str


async def post(req: Mail, mailer: Mailer) -> dict:
    return {"id": await mailer.send(req.to, "hi"), "impl": type(mailer).__name__}
'''


def adapter(cls: str, result: str) -> str:
    return f'''
from epigram import service


@service
class {cls}:
    async def send(self, to: str, text: str) -> str:
        return "{result}"
'''


def write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text).lstrip("\n"))
    return root


def project(tmp_path: Path, adapters: str = '[adapters]\nmailer = "fake"\n', **extra: str) -> Path:
    files = {
        # a table goes after the models; a top-level key (`adapters = ...`) before them
        "epigram.toml": TOML + "\n" + adapters if adapters.startswith("[") or not adapters else adapters + TOML,
        "app/ports/mailer.py": PORT,
        "app/adapters/mailer/fake.py": adapter("FakeMailer", "fake-1"),
        "app/adapters/mailer/smtp.py": adapter("SmtpMailer", "smtp-1"),
        "app/routes/mail.py": ROUTE,
    }
    files.update({k.replace("__", "/").removesuffix("_py") + ".py": v for k, v in extra.items()})  # a__b_py: a/b.py
    return write(tmp_path / "proj", files)


# -- [adapters] config ------------------------------------------------------------------------------------------
def test_adapters_config_and_profiles(tmp_path):
    root = project(tmp_path, '[adapters]\nmailer = "fake"\n\n[profile.prod.adapters]\nmailer = "smtp"\n')
    assert load_config(root, "dev", env={}).adapters == {"mailer": "fake"}
    assert load_config(root, "prod", env={}).adapters == {"mailer": "smtp"}
    assert load_config(root, "dev", env={"EPIGRAM__ADAPTERS__MAILER": "smtp"}).adapters == {"mailer": "smtp"}


@pytest.mark.parametrize("table", ['adapters = "fake"', '[adapters]\nmailer = 1', '[adapters]\nmailer = "../x"',
                                   '[adapters]\nMailer = "fake"'])
def test_adapters_config_errors(tmp_path, table):
    root = project(tmp_path, table + "\n")
    _, diags = _config_diagnostics(root, env={})
    assert [d.code for d in diags if d.severity == "error"] == ["F102"], diags


# -- dependency injection ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(("profile", "impl", "result"), [("test", "FakeMailer", "fake-1"), ("prod", "SmtpMailer",
                                                                                              "smtp-1")])
async def test_port_resolves_to_the_chosen_adapter(tmp_path, profile, impl, result):
    root = project(tmp_path, '[adapters]\nmailer = "fake"\n\n[profile.prod.adapters]\nmailer = "smtp"\n')
    async with running_app(root, profile=profile, data_dir=tmp_path / "data") as app, make_client(app) as client:
        resp = await client.post("/mail", json={"to": "someone"})
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"id": result, "impl": impl}


async def test_service_receives_a_port(tmp_path):
    root = project(tmp_path, app__services__notify_svc_py='''
        from epigram import service

        from app.ports.mailer import Mailer


        @service
        class Notify:
            def __init__(self, mailer: Mailer) -> None:
                self.mailer = mailer
        ''', app__routes__notify_py='''
        from app.services.notify_svc import Notify


        async def get(svc: Notify) -> dict:
            return {"id": await svc.mailer.send("x", "y")}
        ''')
    async with running_app(root, data_dir=tmp_path / "data") as app, make_client(app) as client:
        resp = await client.get("/notify")
        assert resp.json() == {"id": "fake-1"}


@pytest.mark.parametrize(("adapters", "extra", "needle"), [
    ("", {}, 'has no adapter; choose one in epigram.toml: [adapters] mailer = "<impl>"'),
    ('[adapters]\nmailer = "nope"\n', {}, "app/adapters/mailer/nope.py does not exist"),
    ('[adapters]\nmailer = "two"\n', {"app__adapters__mailer__two_py": adapter("A", "a") + adapter("B", "b")},
     "exactly one @service class (found 2)"),
])
def test_port_problems_are_f301(tmp_path, adapters, extra, needle):
    root = project(tmp_path, adapters, **extra)
    result = run_check(root)
    found = [d for d in result.diagnostics if d.code == "F301"]
    assert len(found) == 1 and needle in found[0].message, result.diagnostics
    with pytest.raises(StartupError, match="F301|adapter"):
        from epigram.app import Epigram

        Epigram(root, config=load_config(root, None, env={})).asgi()


# -- generators -------------------------------------------------------------------------------------------------
def test_generate_port(tmp_path, capsys):
    root = write(tmp_path / "proj", {"epigram.toml": TOML})
    assert main(["generate", "port", "payments", "--root", str(root), "--dry-run", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert [f["path"] for f in data["files"]] == ["app/ports/payments.py", "app/adapters/payments/fake.py"]
    assert data["config"] == {"file": "epigram.toml", "table": "adapters", "key": "payments", "value": "fake"}
    assert not (root / "app").exists() and (root / "epigram.toml").read_text() == TOML

    assert main(["generate", "port", "payments", "--root", str(root)]) == 0
    for f in data["files"]:
        assert (root / f["path"]).read_text() == f["content"]
    assert load_config(root, None, env={}).adapters == {"payments": "fake"}
    assert main(["generate", "port", "payments", "--root", str(root)]) == 1  # never overwritten

    # a second port joins the existing [adapters] table
    assert main(["generate", "port", "crm", "--root", str(root)]) == 0
    assert load_config(root, None, env={}).adapters == {"payments": "fake", "crm": "fake"}
    assert (root / "epigram.toml").read_text().count("[adapters]") == 1

    assert main(["generate", "adapter", "payments", "stripe", "--root", str(root)]) == 0
    text = (root / "app/adapters/payments/stripe.py").read_text()
    assert "class StripePayments:" in text and "async def call(self, data: dict) -> dict:" in text
    assert load_config(root, None, env={}).adapters["payments"] == "fake"  # generate adapter leaves epigram.toml alone
    result = run_check(root)
    assert result.ok, result.diagnostics


def test_generate_port_refuses_a_configured_port(tmp_path):
    root = write(tmp_path / "proj", {"epigram.toml": TOML + '\n[adapters]\npayments = "stripe"\n'})
    assert main(["generate", "port", "payments", "--root", str(root)]) == 1
    assert not (root / "app").exists()


@pytest.mark.parametrize("args", [["port", "Payments"], ["port", "class"], ["port", "../x"],
                                  ["adapter", "payments", "Bad-Name"], ["adapter", "missing", "stripe"]])
def test_generate_bad_names(tmp_path, args):
    root = write(tmp_path / "proj", {"epigram.toml": TOML})
    assert main(["generate", "port", "payments", "--root", str(root)]) == 0
    before = sorted(root.rglob("*")), (root / "epigram.toml").read_text()
    assert main(["generate", *args, "--root", str(root)]) == 2
    assert (sorted(root.rglob("*")), (root / "epigram.toml").read_text()) == before


def test_generate_adapter_copies_the_port_methods(tmp_path):
    root = project(tmp_path)
    assert main(["generate", "adapter", "mailer", "ses", "--root", str(root)]) == 0
    text = (root / "app/adapters/mailer/ses.py").read_text()
    assert "class SesMailer:" in text
    assert "    async def send(self, to: str, text: str) -> str:\n        raise NotImplementedError(\"send\")" in text


# -- the chat template's worked example --------------------------------------------------------------------------
def test_chat_template_worked_example(tmp_path, capsys):
    dest = tmp_path / "app1"
    assert main(["new", str(dest), "--template", "chat", "--agent", "none"]) == 0
    for rel in ("app/domain/support.py", "app/ports/tickets.py", "app/adapters/tickets/fake.py",
                "app/routes/escalate.py", "tests/test_escalate.py"):
        assert (dest / rel).is_file(), rel
    assert load_config(dest, None, env={}).adapters == {"tickets": "fake"}
    result = run_check(dest)
    assert result.ok and not [d for d in result.diagnostics if d.code == "F511"], result.diagnostics

    (dest / "app/domain/support.py").write_text(
        (dest / "app/domain/support.py").read_text() + "\nfrom app.adapters.tickets.fake import FakeTickets\n")
    result = run_check(dest)
    assert [d.code for d in result.diagnostics if d.severity == "error"] == ["F511"]


@pytest.mark.parametrize("template", ["minimal", "local"])
def test_other_templates_have_the_layout(tmp_path, template, capsys):
    dest = tmp_path / "app1"
    assert main(["new", str(dest), "--template", template, "--agent", "none"]) == 0
    for rel in ("app/domain/__init__.py", "app/ports/__init__.py", "app/adapters/__init__.py"):
        assert (dest / rel).is_file(), rel
