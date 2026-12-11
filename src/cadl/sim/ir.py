"""3-layer Intermediate Representation for CADL simulator config generation.

The IR explicitly separates three research-relevant layers:

Layer 1 — Institution / Governance
    Actors, contracts, governance parameters (alpha/beta/lambda),
    decision authority, information sharing, incentives.

Layer 2 — Interaction Protocol
    Events, message sequences, timing constraints,
    fallback/rollback, preconditions/postconditions.

Layer 3 — Operational Algorithm
    Central planner reference, local planner reference.

Cross-cutting:
    Task Arbitration  — FCFS delivery assignment, claim resolution, retirement.
    Motivation Config — agent motivation delays, max deliveries, wandering goal mode.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# ---------------------------------------------------------------------------
# Layer 1: Institution / Governance
# ---------------------------------------------------------------------------

@dataclass
class ActorSpec:
    """An actor template in the SoS."""
    id: str
    role: str
    autonomy: str  # "low" | "medium" | "high"
    count: int | None = None  # None = singleton
    capabilities: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    # Agent governance extension (Appendix G, G.13); `agent_kind` is None
    # for an actor without `agent:`.
    agent_kind: str | None = None
    agent_protocol: str | None = None
    agent_tools: list[str] = field(default_factory=list)


@dataclass
class GovernanceParams:
    """Institutional parameters for a contract."""
    alpha: float | None = None      # information transparency [0, 1]
    beta: float | None = None       # authority centralization [0, 1]
    lambda_: float | None = None    # incentive strength [0, 1]
    decision_holder: str | None = None
    sharing_mode: str | None = None  # e.g. "uplink + broadcast"
    incentive_type: str | None = None


# --- SoS-DSL extension (Appendix E) IR specs --------------------------------

@dataclass
class LifecycleTransitionSpec:
    """Lifecycle transition in normalized IR form."""
    id: str
    from_states: list[str] = field(default_factory=list)
    to_state: str = ""
    on: str = ""
    when: str | None = None
    deadline_ms: int | None = None
    on_violation_transition: str | None = None
    on_violation_severity: str | None = None
    emit: list[str] = field(default_factory=list)


@dataclass
class LifecycleSpecIR:
    """Per-instance lifecycle in normalized IR form."""
    states: list[str] = field(default_factory=list)
    initial: str | None = None
    terminal: list[str] = field(default_factory=list)
    transitions: list[LifecycleTransitionSpec] = field(default_factory=list)


@dataclass
class MonitorSpecIR:
    """Declarative observation rule in normalized IR form."""
    id: str
    observe: list[str] = field(default_factory=list)
    sampling_kind: str = "event"      # "event" | "periodic"
    sampling_period_ms: int | None = None
    rule: str = ""
    on_match_violation: str | None = None
    on_match_transition: str | None = None
    on_match_severity: str | None = None


# --- Norms extension (Appendix F) IR specs -----------------------------------

@dataclass
class NormSpecIR:
    """A norm in flattened IR form (F.9); events and content stay text."""
    id: str
    kind: str = ""
    bearer: str = ""
    counterparty: str | None = None
    trigger: str | None = None
    until: str | None = None
    content: str = ""
    deadline_ms: int | None = None
    limit: int | None = None
    on_violation_severity: str | None = None
    on_violation_sanction: str | None = None
    on_violation_reparation: str | None = None
    on_violation_transition: str | None = None
    effects_activate: list[str] = field(default_factory=list)
    effects_suspend: list[str] = field(default_factory=list)
    effects_resume: list[str] = field(default_factory=list)
    effects_discharge: list[str] = field(default_factory=list)
    on_amendment: str = "carry_over"
    transform_to: str | None = None
    # Agent governance extension (Appendix G, G.13): `on_denied:`, flattened;
    # all None for a norm without it. The fallback stays text.
    on_denied_escalate_to: str | None = None
    on_denied_timeout_ms: int | None = None
    on_denied_fallback: str | None = None
    on_denied_notify: str | None = None
    # Grounding extension (Appendix J, J.10); serialized only for a file
    # that declares it. Magnitudes are None when absent.
    shares: list[str] = field(default_factory=list)
    on_violation_magnitude: Any = None
    on_fulfilment_reward: str | None = None
    on_fulfilment_magnitude: Any = None


@dataclass
class DelegationSpecIR:
    """An entry of `delegations:` in IR form (G.13); `until` stays text."""
    norm: str = ""
    to: list[str] = field(default_factory=list)
    grant: str = ""
    revoke: str | None = None
    max_depth: int = 1
    until: str | None = None


@dataclass
class CountsAsSpecIR:
    """A counts-as rule in IR form (F.9). ``if_`` is serialized as ``if``."""
    when: str = ""
    creates: str = ""
    if_: str | None = None


@dataclass
class ContractSpec:
    """A contract between actors with governance parameters."""
    id: str
    parties: list[str] = field(default_factory=list)
    assume: list[str] = field(default_factory=list)
    guarantee: list[str] = field(default_factory=list)
    governance: GovernanceParams = field(default_factory=GovernanceParams)
    violation_detect: str | None = None
    violation_action: str | None = None
    # SoS-DSL extension (Appendix E)
    lifecycle: LifecycleSpecIR | None = None
    monitors: list[MonitorSpecIR] = field(default_factory=list)
    # Norms extension (Appendix F)
    norms: list[NormSpecIR] = field(default_factory=list)
    counts_as: list[CountsAsSpecIR] = field(default_factory=list)
    # Agent governance extension (Appendix G, G.13). `enforcement_default`
    # is None when `default:` is omitted: the default then depends on the
    # kind of message, and applying it is left to the consumer.
    enforced: bool = False
    enforcement_default: str | None = None
    enforcement_point: str | None = None
    delegations: list[DelegationSpecIR] = field(default_factory=list)
    # Grounding extension (Appendix J, J.10): items, tolerance and the
    # derived indices; serialized only for a file that declares it.
    grounding: Any = None


@dataclass
class InstitutionLayer:
    """Layer 1: institutional structure and governance."""
    actors: list[ActorSpec] = field(default_factory=list)
    contracts: list[ContractSpec] = field(default_factory=list)
    # Grounding extension (Appendix J, J.10): the quantities of the SoS
    # over all contracts; serialized only when it is not None (a file that
    # declares the extension and has two or more contracts).
    grounding: Any = None


# ---------------------------------------------------------------------------
# Layer 2: Interaction Protocol
# ---------------------------------------------------------------------------

@dataclass
class StepSpec:
    """A single step in a protocol (flattened from AST nesting)."""
    type: str  # "message" | "compute" | "condition" | "barrier"
    sender: str | None = None
    receiver: str | None = None
    content: str = ""
    condition: str | None = None


@dataclass
class ProtocolSpec:
    """An interaction protocol."""
    id: str
    trigger: str = ""
    steps: list[StepSpec] = field(default_factory=list)
    timing: dict[str, str] = field(default_factory=dict)
    fallback: dict[str, str] = field(default_factory=dict)
    precondition: str | None = None
    postcondition: str | None = None


@dataclass
class ProtocolLayer:
    """Layer 2: interaction protocols and events."""
    protocols: list[ProtocolSpec] = field(default_factory=list)
    events: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Layer 3: Operational Algorithm
# ---------------------------------------------------------------------------

@dataclass
class AlgorithmSpec:
    """An algorithm pair (central + local)."""
    name: str
    central: str | None = None
    local: str | None = None


@dataclass
class AlgorithmLayer:
    """Layer 3: operational algorithms."""
    algorithms: list[AlgorithmSpec] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Cross-cutting concerns
# ---------------------------------------------------------------------------

@dataclass
class TaskArbitrationSpec:
    """FCFS task arbitration configuration (DELIVERY_ASSIGNMENT protocol).

    Maps directly to the Unity ``taskArbitration`` JSON block.
    """
    enabled: bool = False
    protocol: str = "fcfs"            # "fcfs" | "priority" | ...
    max_claim_delay_sec: float = 5.0
    delivery_interval_sec: float = 1.0
    goal_sequence: list[int] = field(default_factory=list)
    startup_delay_sec: float = 0.0
    parallel: bool = True
    deadlock_recovery_enabled: bool = False
    deadlock_detection_sec: float = 15.0
    claim_resolution: str = "all-robot-wait"  # "all-robot-wait" | "first-come"


@dataclass
class MotivationSpec:
    """Agent motivation and wandering-goal configuration.

    Maps directly to the Unity ``motivationConfig`` JSON block.

    agent_motivation:     per-robot claim-delay weight (0 = first to claim).
    max_deliveries:       per-robot delivery cap before retirement.
    wandering_goal_mode:  "random" (default) | "select" (deterministic list).
    wandering_goal_list:  ordered goal IDs used when wandering_goal_mode == "select".
    """
    enabled: bool = False
    model: str = "none"               # "none" | "fatigue" | ...
    agent_motivation: list[float] = field(default_factory=list)
    max_deliveries: list[int] = field(default_factory=list)
    wandering_goal_mode: str = "random"
    wandering_goal_list: list[int] = field(default_factory=list)


@dataclass
class MetricSpec:
    """A metric definition."""
    id: str
    formula: str | None = None
    target: str | None = None


@dataclass
class TransitionSpec:
    """A regime transition."""
    from_regime: str
    to_regime: str
    condition: str | None = None
    protocol: str | None = None
    # The predicate of `safety_invariant:`, as written (like `condition`).
    # Serialized only when the transition has one.
    safety_invariant: str | None = None


# ---------------------------------------------------------------------------
# Root IR node
# ---------------------------------------------------------------------------

@dataclass
class SimIR:
    """Root of the 3-layer intermediate representation.

    Attributes:
        name: SoS name.
        sos_type: "Directed" | "Acknowledged" | "Collaborative" | "Virtual".
        environment: key-value environment parameters.
        institution: Layer 1 — actors and contracts with governance.
        protocol: Layer 2 — interaction protocols and events.
        algorithm: Layer 3 — operational algorithms.
        metrics: cross-cutting metric definitions.
        transitions: cross-cutting regime transitions.
        task_arbitration: optional FCFS task arbitration config (→ Unity taskArbitration).
        motivation: optional agent motivation / wandering-goal config (→ Unity motivationConfig).
        motivation_block: the `motivation:` block of the source, kept verbatim (Appendix C).
        regimes: per-regime parameter values and active contracts (A.7.1).
    """
    name: str
    sos_type: str = ""
    description: str = ""
    environment: dict[str, Any] = field(default_factory=dict)
    institution: InstitutionLayer = field(default_factory=InstitutionLayer)
    protocol: ProtocolLayer = field(default_factory=ProtocolLayer)
    algorithm: AlgorithmLayer = field(default_factory=AlgorithmLayer)
    metrics: list[MetricSpec] = field(default_factory=list)
    transitions: list[TransitionSpec] = field(default_factory=list)
    task_arbitration: TaskArbitrationSpec | None = None
    motivation: MotivationSpec | None = None
    # The source's `motivation:` block of Appendix C, verbatim (§C.6).
    # Absent from the serialized IR when the source has no such block.
    motivation_block: Any = None
    # True when the source declares the agent governance extension
    # (`agents: 0.1` with `norms: 0.1`). Not serialized: the fields of
    # Appendix G (G.13) are part of the serialized IR only when it is set,
    # so the IR of a file without the extension is unchanged (G.14).
    agents_extension: bool = False
    # Stochastic model extension (Appendix H, H.13): the interpreted
    # `model:` block, or None (serialized as null) when the file has none
    # or does not declare `stochastic: 0.1`.
    stochastic_model: Any = None
    # Amendment extension (Appendix K, K.8): amendable parameters, the
    # version, its transitional provisions, decision records and how the
    # metrics are measured. Absent from the serialized IR when the file
    # does not declare `amendment: 0.1` or uses none of its keys.
    amendment: Any = None
    # True when the source declares the grounding extension (`grounding:
    # 0.1` with `norms: 0.1`). Not serialized: the fields of Appendix J
    # (J.10) are part of the serialized IR only when it is set.
    grounding_extension: bool = False
    # Purpose extension (Appendix M, M.9): sources, interests and the
    # interests and basis of every norm. Absent from the serialized IR when
    # the file does not declare `purpose: 0.1` with `norms: 0.1`.
    purpose: Any = None
    # Regime bindings (`sos.regimes:`, Appendix A, A.7.1): one entry per
    # regime, {name, parameters, active_contracts, suspended_contracts}, or
    # None when the block breaks a rule. Serialized only for a file that has
    # the block (`regimes_declared`).
    regimes: Any = None
    regimes_declared: bool = False
