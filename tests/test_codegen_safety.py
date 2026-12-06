"""Code generation rejects values that would escape a literal or a path."""

import pytest

from cadl.codegen import generate
from cadl.codegen.safety import UnsafeCodegenInput, check_codegen_input
from cadl.parser import parse


def _sos(role="worker", contract_id="C1", name="Demo"):
    return parse(f"""
sos:
  name: {name!r}
  type: Directed
  actors:
    - id: A
      role: {role!r}
  contracts:
    - id: {contract_id!r}
      parties: [A]
""")


def test_plain_definition_is_accepted():
    check_codegen_input(_sos())


@pytest.mark.parametrize("role", [
    'x"\n    import os\n    Z = "',
    'say "hi"',
    "trailing\\",
    "end */ of comment",
])
def test_text_that_ends_a_literal_or_comment_is_rejected(role):
    with pytest.raises(UnsafeCodegenInput):
        check_codegen_input(_sos(role=role))


def test_apostrophe_in_a_role_is_accepted(tmp_path):
    """The role of an actor is written only into a double-quoted literal and
    a docstring (cadl 0.3.55; before, it was refused like other text)."""
    sos = _sos(role="the publisher's operator")
    check_codegen_input(sos)
    for target in ("python", "solidity", "opa", "unity-csharp"):
        generate(sos, tmp_path / target, target=target)
    code = (tmp_path / "python" / "actors.py").read_text(encoding="utf-8")
    assert "ROLE = \"the publisher's operator\"" in code
    compile(code, "actors.py", "exec")


def test_apostrophe_elsewhere_is_rejected():
    sos = _sos()
    sos.actors[0].capabilities = ["it's"]
    with pytest.raises(UnsafeCodegenInput):
        check_codegen_input(sos)


@pytest.mark.parametrize("contract_id", ["../../ESCAPED", "a/b", "C 1", "1C", ""])
def test_ids_must_be_identifiers(contract_id):
    with pytest.raises(UnsafeCodegenInput):
        check_codegen_input(_sos(contract_id=contract_id))


@pytest.mark.parametrize("target", ["python", "solidity", "opa"])
def test_generate_writes_nothing_for_unsafe_input(tmp_path, target):
    out = tmp_path / "deep" / "out"
    with pytest.raises(UnsafeCodegenInput):
        generate(_sos(contract_id="../../ESCAPED"), out, target=target)
    assert not list(tmp_path.rglob("*.*"))
