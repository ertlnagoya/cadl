# Design: a period for the suspension by a power (`effects.for`)

Status: implemented in cadl (branch `claude/suspend-period-68841b`); the
spec text is drafted on the branch `suspend-period` of cadl-spec.
Origin: item 7 of section (6) of the combination study
(`iw3ip-research/combo_constraints_study_ja.md`, constraint 3, pattern P3).

## Problem

In norms 0.1 a power can suspend a norm (`effects: {suspend: [...]}`). A
suspended obligation or prohibition does not advance its deadline (F.5,
items 2 and 3). The suspension ends only when a power resumes or
discharges the norm, or when its `until:` occurs. If no such power is
exercised, the deadline stops for ever: the duty can never be violated,
and the end of the contract instance discharges it (F.5, item 6).

The IW3IP rules need "the review board may postpone the review for at
most 72 hours". norms 0.1 cannot say this. The study (guideline 6) works
around it with an extra obligation to resume, which is verbose and still
leaves the original deadline frozen when that obligation is violated.

## Syntax

`effects:` of a power takes one more, optional key:

```yaml
- id: postpone_review
  kind: power
  bearer: Board
  content: "Board -> Operator : postpone"
  effects:
    suspend: [review]
    for: 72h
```

```ebnf
power_effects   = [ "activate:"  , { "-" , identifier } ] ,
                  [ "suspend:"   , { "-" , identifier } ] ,
                  [ "resume:"    , { "-" , identifier } ] ,
                  [ "discharge:" , { "-" , identifier } ] ,
                  [ "for:"       , duration_lit ] ;
```

- `for:` gives the period of the suspension made by this power. It
  applies to every norm in `suspend:` of the same power. Another power
  with a different period is the way to give different periods.
- The value is a duration literal (`500ms`, `30s`, `15min`, `72h`, and
  `3d` once the `d` unit is merged) or a non-negative integer number of
  seconds, as `deadline:` accepts. It must be positive.
- `for:` without a non-empty `suspend:` is an error: it would have no
  effect.
- Without `for:` a suspension lasts until a power resumes or discharges
  the norm, or its `until:` occurs, as in norms 0.1 so far.

The key is named `for` because the request named it so, and because
it reads as English ("suspend review for 72h"). In YAML `for` is a plain
string key, not a reserved word.

## Semantics

Let a power with `for: D` suspend the norm instance N at an observation
whose time on the clock of the contract is `s` (the time stamp of the
observation; with regimes, its clock, F.5 "Contracts not in force").

1. **During the period.** N is `suspended`, as with an untimed suspension:
   its deadline and window do not advance, content does not count, it
   is not judged. Its *resumption time* is `r = s + D`.
2. **End of the period.** At the first observation whose clock is at or
   after `r`, before anything else is done at that observation (before
   an amendment that takes effect there, the `assume:` / `guarantee:`
   items and step 1), N becomes `active` again **as of `r`**, not as of
   that observation. Its deadline therefore runs again from `r`: the
   remaining time of the deadline is the deadline minus the active time
   before the suspension, and an obligation without its content is
   violated at the first observation after `r + remaining`. The
   observation at which the resumption is found also judges N in
   step 4, so content at that observation counts when it lies within the
   deadline. The history and the timeline record the change at time `r`
   (on the trace's own time; with regimes the time of the trace at
   clock `r`).
3. **Several suspended norms** whose resumption times have come are
   resumed in the order of their resumption times, then in the order of
   declaration.
4. **No observation after `r`.** The resumption needs an observation to
   be found, as every deadline does (F.5). A monitor that is told when to
   observe (`next_check` / `next_deadline` of the generated monitors)
   includes the deadline of a norm whose suspension ends: `r` plus the
   remaining deadline.

### Interaction with other effects

| What happens while N is suspended for a period | Result |
| --- | --- |
| a power resumes N (`resume:`) | N is `active` from that observation on; the period is cancelled. |
| a power discharges N, or its `until:` occurs | N is `discharged`; the period is cancelled. |
| a power suspends N again (with or without `for:`) | nothing: `suspend` applies only to an active norm (F.5, item 7), so the first period stands. A later period does not extend or shorten it. |
| a power activates N (`activate:`) | nothing: `activate` applies only to an inactive norm. |
| a power suspends N while it is active, and in the same observation another power (later in declaration order) resumes it | N is `active` (effects apply in the order of F.5, step 2); no period remains. |
| the same power suspends and resumes N | `suspend` comes before `resume` (F.5, step 2): N ends `active`. |
| two powers suspend N at the same observation | the first in declaration order applies and gives the period; the second does nothing. |
| N is resumed by the period and suspended again at the same observation | the resumption comes first (item 2 above), then the new suspension, with the period of the power that makes it. |

The order of F.5, step 2 is unchanged. A period is a property of one
suspension, not of the norm: once N is active again, a later untimed
suspension is untimed.

### Contracts not in force (regimes)

The period runs on the clock of the contract (F.5, "Contracts not in
force"), the clock that deadlines use. It does not advance while the
contract is not in force, and N is not resumed during that time: the
norm instances keep their states while the contract is not in force.
After the contract re-enters force, N is resumed when the clock reaches
`r`.

*Choice.* The other option is to count the period on the time of the
trace (calendar time), so that N becomes active while the contract is
out of force. We chose the clock of the contract because it is the
conservative one: it keeps the rule of F.5 that nothing about a norm
instance changes while its contract is not in force, it is the clock on
which the deadline that resumes is measured, and a resumption during a
time out of force would gain nothing (the deadline would still stand
still). The calendar reading would be a new kind of change made while
out of force, which neither the monitors nor `norms-check` know. If
the calendar meaning is wanted, it can be added later as an option
(`for: {duration: 72h, clock: calendar}` or similar) without changing
the meaning of the plain form.

### End of the contract instance

The settlement (F.5, item 6) is unchanged. At the observation at which
the instance ends, a period that has run out is applied first (item 2),
so the obligation is settled on its active time. If the instance ends
while N is still within its period, N is settled as a suspended norm
always was: an obligation whose deadline (active time) has not passed
is `discharged`. The period does not keep a duty alive after its
instance has ended; pattern P2 of the study covers that.

### Amendments (F.6, Appendix K)

- `carry_over`: the instance keeps its state and its resumption time.
  If the new version changes the `for:` of the power, that applies only
  to suspensions made after the amendment; the running period is not
  recomputed. If the new version has no power with a period at all, the
  running period still ends at `r`. (A suspension is a fact of the
  instance, made under the version in force then.)
- `discharge`: N is discharged; the period ends with it.
- `transform: M`: N is discharged and M is activated with the elapsed
  time of N, as now; M is `active`, so the period of N does not pass to
  M.
- `cadl amend-diff` / `norms-diff` report a change of `for:` of a power
  as a change of its `effects`, as for the other keys of `effects`.

An amendment that takes effect at the observation at which a period
runs out comes after the resumption (item 2).

## Diagnostics

| Code | Kind | Condition |
| --- | --- | --- |
| N-5 | error | `effects.for` is not a positive duration (`for: 0s`, `for: soon`, `for: 1.5` — write `1500ms`). |
| N-5 | error | `effects.for` without a non-empty `effects.suspend`. |
| N-5 | error | `effects:` has a key other than `activate`, `suspend`, `resume`, `discharge`, `for` (new: such a key was ignored in silence before; see Compatibility). |

No new warning code. The warning for an untimed suspension that nothing
ends (pattern P3) is N-17 of the branch `fix/norms-static-warnings`
(PR #120): a norm with a deadline that a power suspends and that no
power resumes or discharges and that has no `until:`. It leaves out a
power with `for:`, whose suspension ends by itself. (An N-20 of this
branch did the same and was dropped in favour of it; N-20 is used by
`limit:` on the branch `feature/norm-limit`.) Once both branches are
merged, N-17's message may suggest `for:`.

## Tools

| Tool | Support |
| --- | --- |
| parser, `cadl check` | the key and its errors (N-5). |
| `cadl norms-eval` (with regimes and versions) | the semantics above. |
| norms monitor, Python target | the same engine (copied); `next_deadline` / `next_check` include the deadline after a period. |
| norms monitor, OPA (Rego) target | the same semantics; the norm record has one more key, `ru` (the resumption time, or null). A stored state without it is read as null, so the state format stays `cadl-norms-monitor-state/1`. |
| norms monitor, Solidity target | the same semantics; `NormDef` gets the period and `NormRec` the resumption time. |
| `cadl agents-run` (G.5 in-force flag of a violated prohibition) | the flag follows a timed suspension too. |
| `cadl norms-check` (PRISM) | translated. Each norm that a translated power suspends for a period gets a variable `sp_<norm>`, the steps left of the period (0: none), bounded by the longest such period divided by the step. A timed suspension sets it, an untimed one sets 0; at the start of each observation (before an amendment) a suspended norm with `sp = 1` becomes active and `sp` counts down otherwise; it is 0 whenever the norm is not suspended. The step divides the periods as it divides the deadlines, so the first observation at or after the end of a period is at the end itself, and the default horizon adds each period. The amendment model keeps the counter (carry_over). Checked against norms-eval on random paths (`tests/test_norms_check.py`, `tests/test_suspend_period.py`). Up to the first version of this branch norms-check refused such a contract. |
| simulators (`cadl sim`) | unchanged: they do not model power effects. |

## Compatibility

*Choice: no new version of the norms extension.* `for:` is added to
norms 0.1, as the quantifiers, wildcards and `on_amendment:` were. A file
without `for:` means what it meant before, in every tool.

The risk is an older cadl (0.3.54 and before) reading a file with `for:`.
It ignores unknown keys of `effects:` in silence, so it would read the
suspension as untimed: the deadline would stop for ever, which is the
behaviour that `for:` is meant to remove. The options were:

1. **Bump to `norms: 0.2`.** An older cadl then says that it implements
   0.1 and treats the norms as undeclared extension keys (warning; the
   norms are neither checked nor evaluated). Loud, but every processor,
   generator and test that compares the extension version (44 places in
   cadl) and the spec's version references would change, and the whole
   extension would get a new version for one key.
2. **Stay at 0.1** and make unknown keys of `effects:` an error from now
   on, so that the next key cannot be misread in silence by this
   release or later ones.
3. **Stay at 0.1 and write the period inside the list**
   (`suspend: [{norm: review, for: 72h}]`), which an older cadl rejects
   (N-5: not a norm). Loud on old tools, but not the requested syntax,
   and harder to read.

We take option 2, the conservative one for the language: the smallest
change to the language and its versions, no change of meaning for any
existing file, and an error for unknown keys from now on. The remaining
risk (an older cadl on a new file) is stated in the CHANGELOG and in
F.3. If the user prefers option 1, the semantics above stay as they are;
only the version check changes.

The new N-5 error for unknown keys of `effects:` may reject a file that
was accepted before. Such a key had no effect, so the file did not mean
what it seemed to; the message names the key.
