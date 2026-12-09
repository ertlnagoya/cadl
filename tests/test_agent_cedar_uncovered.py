"""`cadl codegen -t agent-cedar` warns about the norms that the Cedar
policies do not cover (G.10): a norm that is not static (a trigger, until:,
a deadline) has an in-force flag that only a runtime knows, so the Cedar
policies leave its permission out and do not enforce its prohibition.
Before cadl 0.3.55 only the README comment of the generated file said so."""

from __future__ import annotations

from pathlib import Path

from cadl.cli import main
from cadl.codegen.agent_policy.cedar_gen import uncovered_norms
from cadl.parser import parse_file

EXAMPLES = Path(__file__).parent.parent / "examples"


def test_uncovered_norms_listed():
    got = uncovered_norms(parse_file(EXAMPLES / "agents_change_control.cadl"))
    assert got == ["CHANGE_CONTROL.no_push_in_freeze: the prohibition is not static (its "
                   "in-force flag is state of the runtime, G.10), so agent_policy.cedar "
                   "does not enforce it"]


def test_codegen_warns(tmp_path, capsys):
    assert main(["codegen", "-t", "agent-cedar", str(EXAMPLES / "agents_change_control.cadl"),
                 "-o", str(tmp_path)]) == 0
    err = capsys.readouterr().err
    assert "CHANGE_CONTROL.no_push_in_freeze: the prohibition is not static" in err
    assert "1 norm(s) are not covered by the Cedar policies" in err
    assert (tmp_path / "agent_policy.cedar").exists()


def test_agent_rego_does_not_warn(tmp_path, capsys):
    assert main(["codegen", "-t", "agent-rego", str(EXAMPLES / "agents_change_control.cadl"),
                 "-o", str(tmp_path)]) == 0
    assert "not covered by the Cedar policies" not in capsys.readouterr().err
