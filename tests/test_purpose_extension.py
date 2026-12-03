"""Purpose extension (Appendix M, purpose 0.1): the keys sources:, interests:,
serves: and basis:, the effective interests and basis of a norm (M.4), the
rules M-0 to M-13 of M.5, `cadl purpose-report` (M.6), the comparison of
two versions in `cadl amend-diff` (M.7, M.11), `cadl purpose-impact` (M.8)
and the IR addition (M.9).

Most cases change one or two lines of the example of M.10 and expect one
rule."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cadl import purpose as M
from cadl.amendment import diff_versions
from cadl.cli import _ir_to_dict, main
from cadl.parser import parse, parse_file
from cadl.sim import lower_to_ir
from cadl.type_checker import type_check

ROOT = Path(__file__).parent.parent
EXAMPLES = ROOT / "examples"
V1 = EXAMPLES / "purpose_av_responder_v1.cadl"
V2 = EXAMPLES / "purpose_av_responder_v2.cadl"


def text(path: Path = V1) -> str:
    return path.read_text(encoding="utf-8")


def variant(*subs: tuple[str, str], base: Path = V1) -> str:
    s = text(base)
    for old, new in subs:
        assert s.count(old) >= 1, old
        s = s.replace(old, new, 1)
    return s


def findings(src: str) -> list:
    return [str(x) for x in type_check(parse(src)).errors + type_check(parse(src)).warnings]


def rule(src: str, name: str) -> list:
    return [f for f in findings(src) if f"Appendix M, {name})" in f]


# --- The example ---------------------------------------------------------------


@pytest.mark.parametrize("path", [V1, V2])
def test_example_is_clean(path):
    r = type_check(parse_file(path))
    assert r.ok
    assert not [w for w in r.warnings if "Appendix M" in str(w)]


def test_extension_is_known():
    r = type_check(parse_file(V1))
    assert not [i for i in r.infos if "'purpose' is not known" in str(i)]


def test_effective_serves_and_basis():
    m = M._Model(parse_file(V2))
    hot = m.norms["answer_call"]
    assert (hot.serves, hot.serves_from) == (["realtime_contact"], "contract")
    assert hot.basis_from == "norm"
    # suspend writes no basis: it takes the one of its contract
    assert (m.norms["suspend"].basis_from, m.norms["suspend"].basis[0]["provision"]) == \
        ("contract", "228.20")
    ack = m.norms["acknowledge_geofence"]
    assert ack.serves == ["scene_access", "realtime_contact"] and ack.serves_from == "norm"


def test_power_passes_its_interests_to_the_norm_it_activates():
    # Without serves: on the contract, cease_operation takes the interests of
    # the power suspend, which activates it.
    src = variant(("      serves: [oversight]\n      basis:\n        - { source: ccr13_av_2026, provision: \"228.20\" }\n",
                   "      basis:\n        - { source: ccr13_av_2026, provision: \"228.20\" }\n"),
                  ("        - id: suspend\n          kind: power\n",
                   "        - id: suspend\n          kind: power\n          serves: [oversight]\n"))
    m = M._Model(parse(src))
    assert m.norms["cease_operation"].serves == ["oversight"]
    assert m.norms["cease_operation"].serves_from == "power:suspend"
    assert rule(src, "M-6") == []


# --- M-0 and M-1 ---------------------------------------------------------------


def test_m0_keys_without_the_declaration():
    src = variant(("    - purpose: 0.1\n", ""))
    found = rule(src, "M-0")
    assert len(found) == 1 and "sources:" in found[0] and "serves:" in found[0]
    assert type_check(parse(src)).ok


def test_m1_needs_norms():
    src = variant(("    - norms: 0.1\n", ""))
    assert rule(src, "M-1")


def test_file_without_the_keys_has_no_finding():
    for path in sorted(EXAMPLES.glob("*.cadl")):
        if path.name.startswith("purpose_"):
            continue
        assert not [f for f in findings(path.read_text(encoding="utf-8"))
                    if "Appendix M" in f], path.name


# --- Errors: M-2 to M-4 ------------------------------------------------------


def test_m2_duplicate_and_shared_ids():
    src = variant(("    - id: oversight\n", "    - id: veh38750\n"))
    assert any("already declared under sources" in f for f in rule(src, "M-2"))
    src = variant(("    - id: sb1246_findings\n", "    - id: veh38750\n"))
    assert rule(src, "M-2")


@pytest.mark.parametrize("old,new,needle", [
    ("      kind: regulation\n", "      kind: rule\n", "kind 'rule'"),
    ('in_force: { from: "2026-04-28" }', 'in_force: { from: "28.4.2026" }', "must be a date"),
    ('in_force: { from: "2026-07-01", until: "2028-07-01" }',
     'in_force: { from: "2028-07-01", until: "2026-07-01" }', "before in_force.until"),
    ("      delegated_by: veh38750\n", "      delegated_by: veh_38750\n", "delegated_by 'veh_38750'"),
    ('      title: "Vehicle Code §38750"\n', "", "title: is required"),
])
def test_m3_sources(old, new, needle):
    assert any(needle in f for f in rule(variant((old, new)), "M-3"))


@pytest.mark.parametrize("old,new,needle", [
    ("      serves: [realtime_contact]\n", "      serves: [real_time_contact]\n", "real_time_contact"),
    ('{ source: veh38751_ab1777, provision: "(d)(2)" }', '{ source: veh_38751, provision: "(d)(2)" }', "veh_38751"),
    ('{ source: veh38751_ab1777, provision: "(d)(2)" }',
     '{ source: veh38751_ab1777, provision: "(d)(2)", role: binding }', "role 'binding'"),
    ('{ source: veh38751_ab1777, provision: "(d)(2)" }',
     '{ source: veh38751_ab1777, article: "(d)(2)" }', "unknown key(s) article"),
    ("      benchmarks: [m_hotline_late]\n", "      benchmarks: [m_hotline]\n", "benchmark 'm_hotline'"),
    ("      holder: MANUFACTURER\n", "      holder: OPERATOR\n", "holder 'OPERATOR'"),
])
def test_m4_references(old, new, needle):
    found = rule(variant((old, new)), "M-4")
    assert any(needle in f for f in found), found


def test_errors_suppress_the_warnings():
    src = variant(("      serves: [realtime_contact]\n", "      serves: [nothing]\n"),
                  ("      benchmarks: [m_long_obstructions]\n", ""))
    assert rule(src, "M-4") and not rule(src, "M-7")


# --- Warnings: M-6 to M-13 ---------------------------------------------------


def test_m6_norm_without_interest():
    src = variant(("      serves: [realtime_contact]\n      basis:\n", "      basis:\n"))
    assert len(rule(src, "M-6")) == 1 and "answer_call" in rule(src, "M-6")[0]


def test_m7_interest_without_benchmark():
    src = variant(('      unmeasured: "no public record counts the suspensions"\n', ""))
    assert len(rule(src, "M-7")) == 1 and "interests.oversight" in rule(src, "M-7")[0]


def test_m8_legal_interest_served_by_no_norm():
    # service_level is a stakeholder interest: no norm serves it, and that is not reported
    assert rule(text(), "M-8") == []
    src = variant(("      kind: stakeholder\n", ""))
    assert len(rule(src, "M-8")) == 1 and "service_level" in rule(src, "M-8")[0]


def test_m9_norm_without_basis():
    src = variant(("      basis:\n        - { source: ccr13_av_2026, provision: \"228.20\" }\n", ""))
    assert len(rule(src, "M-9")) == 1 and "norms.suspend" in rule(src, "M-9")[0]


def test_m10_basis_not_in_force_when_the_version_takes_effect():
    # version 2 takes effect on 2028-07-01, when the AB 1777 version of §38751 ceases
    src = variant(('{ source: veh38751_sb1246, provision: "(b)(1)(B)" }',
                   '{ source: veh38751_ab1777, provision: "(b)(1)(B)" }'), base=V2)
    found = rule(src, "M-10")
    assert len(found) == 1 and "answer_call" in found[0] and "until 2028-07-01" in found[0]
    # version 1 cannot rest on the SB 1246 version before it is in force
    src = variant(('    - id: ccr13_av_2026\n',
                   '    - id: veh38751_sb1246\n      title: "x"\n      kind: statute\n'
                   '      in_force: { from: "2028-07-01" }\n    - id: ccr13_av_2026\n'),
                  ('{ source: veh38751_ab1777, provision: "(d)(2)" }',
                   '{ source: veh38751_sb1246, provision: "(d)(2)" }'))
    assert ["relay_directive" in f for f in rule(src, "M-10")] == [True]


def test_m11_finding_only():
    src = variant(('{ source: ccr13_av_2026, provision: "228.20(c)" }',
                   '{ source: sb1246_findings, provision: "SEC. 1" }'))
    assert len(rule(src, "M-11")) == 1 and "cease_operation" in rule(src, "M-11")[0]


def test_m12_benchmark_without_target():
    src = variant(('      formula: "hotline_late"\n      target: "<= 1.0"\n',
                   '      formula: "hotline_late"\n'))
    assert len(rule(src, "M-12")) == 1 and "metrics.m_hotline_late" in rule(src, "M-12")[0]


def test_m13_safety_parameter_that_cannot_be_measured():
    src = variant(("      benchmarks: [m_hotline_late]\n", '      unmeasured: "x"\n'))
    found = rule(src, "M-13")
    assert len(found) == 1 and "hotline_answer" in found[0]


# --- purpose-report (M.6) and purpose-impact (M.8) ------------------------------


def test_report():
    r = M.report(parse_file(V2))
    assert (r["norms"], r["norms_with_serves"], r["norms_with_basis"]) == (6, 6, 6)
    by = {i["id"]: i for i in r["interests"]}
    assert by["realtime_contact"]["served_by"] == ["answer_call", "acknowledge_geofence"]
    assert by["service_level"]["served_by"] == [] and by["service_level"]["kind"] == "stakeholder"
    assert r["effective_at"] == "2028-07-01"


def test_impact_by_provision():
    sos = parse_file(V2)
    r = M.impact(sos, "veh38751_sb1246", "(d)(2)")
    assert r["norms"] == ["relay_directive"] and r["parameters"] == ["geofence_deadline"]
    assert r["interests"] == ["scene_access"] and r["benchmarks"] == ["m_long_obstructions"]
    r = M.impact(sos, "veh38751_sb1246", "(d)")
    assert r["norms"] == ["issue_geofence", "relay_directive", "acknowledge_geofence"]
    assert r["parameters"] == ["geofence_deadline"]


def test_impact_follows_delegation():
    r = M.impact(parse_file(V1), "veh38750")
    assert r["delegated_sources"] == ["ccr13_av_2026"]
    assert r["norms"] == ["suspend", "cease_operation"]


PARAM_AT = "        at: [contracts.EMERGENCY_GEOFENCE.norms.relay_directive.deadline]\n"
PARAM_BASIS = PARAM_AT + "        basis:\n          - { source: veh38751_ab1777, provision: \"(z)\" }\n"


def test_parameter_takes_a_basis():
    # M.3 adds basis: to an amendable parameter of K.3: K-1 accepts it, and
    # purpose-impact lists the parameter when its basis matches.
    src = variant((PARAM_AT, PARAM_BASIS))
    r = type_check(parse(src))
    assert r.ok, [str(e) for e in r.errors]
    assert not [w for w in r.warnings if "Appendix M" in str(w)]
    assert M.impact(parse(src), "veh38751_ab1777", "(z)")["parameters"] == ["geofence_deadline"]


def test_parameter_basis_without_the_declaration_is_m0():
    src = variant((PARAM_AT, PARAM_BASIS), ("    - purpose: 0.1\n", ""))
    assert type_check(parse(src)).ok
    assert len(rule(src, "M-0")) == 1


def test_parameter_basis_is_not_a_change_of_the_rules():
    r = diff_versions(parse_file(V1), parse(variant((PARAM_AT, PARAM_BASIS),
                                                   ('  version: "1"\n', '  version: "1a"\n'),
                                                   ('effective: { at: "2026-07-01" }',
                                                    'effective: { at: "2026-08-01" }'))))
    assert r["ok"]
    assert not [f for f in r["findings"] if f["kind"] in ("structural_change", "unexplained_change")]


def test_impact_unknown_source():
    with pytest.raises(M.PurposeError):
        M.impact(parse_file(V1), "nope")


def test_cli(capsys, tmp_path):
    assert main(["purpose-report", str(V1)]) == 0
    assert "realtime_contact [legal, public]" in capsys.readouterr().out
    assert main(["purpose-report", str(V1), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["norms"] == 5
    assert main(["purpose-impact", str(V2), "--source", "veh38751_sb1246",
                 "--provision", "(b)", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["norms"] == ["answer_call"]
    assert main(["purpose-impact", str(V2), "--source", "nope"]) == 2
    assert main(["purpose-report", str(EXAMPLES / "norms_robot_delivery.cadl")]) == 2
    assert main(["purpose-report", str(tmp_path / "none.cadl")]) == 2
    bad = tmp_path / "bad.cadl"
    bad.write_text(variant(("      serves: [realtime_contact]\n", "      serves: [x]\n")))
    assert main(["purpose-report", str(bad)]) == 2


# --- Two versions (M.7, M.11) ----------------------------------------------------


def kinds(result: dict) -> list:
    return [f["kind"] for f in result["findings"]]


def test_amend_diff_example():
    r = diff_versions(parse_file(V1), parse_file(V2))
    assert r["ok"]
    m15 = [f for f in r["findings"] if f["kind"] == "basis_replaced"]
    assert sorted(f["location"].rsplit(".", 1)[1] for f in m15) == \
        ["answer_call", "relay_directive"]
    assert kinds(r).count("interest_coverage") == 2
    assert "source_added" in kinds(r)
    # findings on sources are defined in M.7, not M.11
    assert all(f["text"].endswith("(Appendix M, M.7)") for f in r["findings"]
               if f["kind"].startswith("source_"))
    # the keys of the extension are not compared by K.7: only the added norm
    # and the changed effects are structural changes
    structural = [f["location"] for f in r["findings"] if f["kind"] == "structural_change"]
    assert structural == ["contracts.EMERGENCY_GEOFENCE.norms.issue_geofence.effects.activate",
                          "contracts.EMERGENCY_GEOFENCE.norms.acknowledge_geofence"]
    assert not any("basis" in loc or "serves" in loc or "sources" in loc for loc in structural)


def test_m16_content_changed_under_the_same_basis(tmp_path):
    new = parse(variant(("          deadline: 30s\n", "          deadline: 60s\n"),
                        ('  version: "1"\n', '  version: "1a"\n')))
    r = diff_versions(parse_file(V1), new)
    m16 = [f for f in r["findings"] if f["kind"] == "content_changed_same_basis"]
    assert [f["location"] for f in m16] == ["contracts.RESPONDER_HOTLINE.norms.answer_call"]
    assert "deadline" in m16[0]["text"] and m16[0]["level"] == "warning"


def test_m14_last_norm_no_longer_serves():
    new = parse(variant(("      serves: [realtime_contact]\n      basis:\n", "      serves: [scene_access]\n      basis:\n"),
                        ('  version: "1"\n', '  version: "1a"\n')))
    r = diff_versions(parse_file(V1), new)
    lost = [f for f in r["findings"] if f["kind"] == "interest_coverage"
            and f["location"] == "interests.realtime_contact"]
    assert len(lost) == 1 and lost[0]["level"] == "warning" and "any more" in lost[0]["text"]


def test_source_changed_is_reported():
    new = parse(variant(('in_force: { from: "2026-04-28" }', 'in_force: { from: "2026-05-01" }'),
                        ('  version: "1"\n', '  version: "1a"\n')))
    r = diff_versions(parse_file(V1), new)
    assert [f["location"] for f in r["findings"] if f["kind"] == "source_changed"] == \
        ["sources.ccr13_av_2026"]
    assert all("M.11" not in f["text"] for f in r["findings"])


def test_amend_diff_without_the_extension_is_unchanged():
    # the keys are compared as before when neither version declares the extension
    old = variant(("    - purpose: 0.1\n", ""))
    new = variant(("    - purpose: 0.1\n", ""), ('{ source: veh38751_ab1777, provision: "(d)(2)" }',
                                                 '{ source: veh38751_ab1777, provision: "(d)(3)" }'),
                  ('  version: "1"\n', '  version: "1a"\n'))
    r = diff_versions(parse(old), parse(new))
    assert any("basis" in (f.get("location") or "") for f in r["findings"])
    assert not any("Appendix M" in f["text"] for f in r["findings"])


# --- IR (M.9) --------------------------------------------------------------------


def test_ir():
    d = _ir_to_dict(lower_to_ir(parse_file(V2)))
    p = d["purpose"]
    assert p["version"] == "0.1"
    assert [s["id"] for s in p["sources"]][:2] == ["veh38750", "veh38751_ab1777"]
    assert p["norms"]["cease_operation"] == {
        "contract": "PERMIT", "serves": ["oversight"], "serves_from": "contract",
        "basis": [{"source": "ccr13_av_2026", "provision": "228.20(c)", "role": "direct"}],
        "basis_from": "norm"}
    json.dumps(d)


def test_ir_absent_without_the_extension():
    for path in (EXAMPLES / "norms_robot_delivery.cadl", EXAMPLES / "amendment_norms_v1.cadl"):
        assert "purpose" not in _ir_to_dict(lower_to_ir(parse_file(path)))
    src = variant(("    - purpose: 0.1\n", ""))
    assert "purpose" not in _ir_to_dict(lower_to_ir(parse(src)))
