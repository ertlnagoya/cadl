# Design: a shared model for the Solidity norms monitor (cadl 0.3.55)

Status: implemented (item 7, option B of the IW3IP combo study). The
shared form covers the monitor without versions, with or without
regimes, and the monitor with versions, with or without regimes (see
"Versions"); it is the default of `cadl codegen -t solidity`, and
`--per-instance` gives the per-instance form.

## Problem

The norms monitor of the Solidity target (Appendix F, F.5) is one
contract per contract instance. Its constructor writes the model of the
CADL contract (the expression nodes, terms, norms, counts-as rules,
items, actors, lifecycle, temporal operators) into storage, at about
20 000 gas per storage word, and every observation reads the model back
with SLOAD (2 100 gas a cold word). In the IW3IP study the monitors of
one disclosure request cost 52M gas to create (four parts, the contract
split so that each part stays under the 2^24 gas of one transaction,
EIP-7825) and 14.6M to observe. Most of that is the model, which is the
same for every request.

## Decision

The model is written once, as code: one or more *data contracts* whose
runtime code is the encoded model (the SSTORE2 pattern: a leading STOP
byte, then the data). Each contract instance is an EIP-1167 clone of
one *implementation* of the interpreter; a clone keeps only the state of
its instance and reads the model with EXTCODECOPY.

### What is written where

| | once per CADL contract (a deployment) | once per contract instance (a request) |
|---|---|---|
| libraries (CadlNormsValues, Eval, Windows, Multi, Items, Acts) | deployed and linked, as now | — |
| data contracts `<Name>Model<k>` | the model, encoded | — |
| implementation `<Name>NormsMonitor` | the interpreter (its constructor locks it) | — |
| factory `CadlNormsMonitorFactory` | the implementation and the data contracts | — |
| clone | — | `create(reporter)`: a 45-byte proxy, then `initialize(reporter, model)`: the reporter, the addresses of the data contracts, the counts |

### The encoding of the model

The model is a list of *records*, each the ABI encoding of one Solidity
struct (`abi.encode(x)`, read back with `abi.decode(b, (T))`), grouped by
kind:

| kind | record | count |
|---|---|---|
| 0 header | `Header` (contract id, counts, lifecycle initial state, has lifecycle, has a General content) | 1 |
| 1 node | `Node` | the nodes of all expressions |
| 2 term | `Term` (with its two `Pat`) | the terms |
| 3 norm | `NormDef` (with its `Pat`) | the norms |
| 4 rule | `Rule` | the counts-as rules |
| 5 assume, 6 guarantee | `Item` | the items |
| 7 actors | `(bytes32[] names, ActorDecl[] decls)` | 1 |
| 8 lifecycle | `(bytes32[] states, bytes32[] terminal)` | 1 |
| 9 temporal names | `bytes32[]` | 1 |
| 10 temporal | `Temporal` of a norm with one temporal operator (by norm) | the norms |
| 11 multi | the operators of a norm with two or more (`MultiModel`) (by norm) | the norms |
| 12 general | the operators of a General content (`GeneralModel`) (by norm) | the norms |
| 13 to 15 | the parts of nodes, terms and norms that an observation reads alone | |
| 16 regimes | `(string initial, string[] names, bool[] out)` | 1, or none without regimes |

The data starts with a table of 17 offsets (4 bytes each), one per
kind, to the kind's own table: its count (4 bytes) and count + 1
offsets of its records (4 bytes each). Reading record i of kind k
costs three EXTCODECOPY (the kind, the two offsets, the record) and one
`abi.decode`. `cadl codegen` encodes the model in Python (the same
`abi.encode` layout, checked against solc by the tests).

### More than 24 576 bytes of model

A data contract holds at most 24 575 bytes of data (EIP-170, less the
STOP byte), and its creation code, which carries the data as a literal,
at most 49 152 (EIP-3860). The data is cut into chunks of 24 000 bytes,
one data contract each (`<Name>Model0`, `<Name>Model1`, ...); a clone
keeps their addresses in order, and a read that crosses a chunk boundary
copies from both. The size of the model is therefore not limited by the
EVM; the creation of each data contract costs about 5M gas (EIP-7825
holds for each). This also removes the reason to split a contract into
parts for the creation gas: the clone of a monitor costs the same
whatever the size of its model.

### What stays in the instance

Everything the interpreter changes: the records of norms and items, the
values observed and their history, the windows and candidates of the
temporal operators, the lifecycle state, the counters and the
commitment chain. The operators of a content with two or more temporal
operators (`Multi`) and of a General content mix the model and the state
in one storage struct; for these the clone copies the model of a norm
into its storage the first time the norm is judged (a few storage words
per operator, only for the norms that have such a content and only when
they are reached). The record of a single temporal operator (`Temporal`)
is read from the model each time.

## The interface (F.5)

F.5 describes one monitor per contract instance with the operations
`begin`, `observe`, `addQuantities`, `finish` and the queries. Two forms
serve many instances:

1. **A clone per instance** (chosen): every instance is its own
   contract, with exactly the interface of F.5; only its creation
   changes, from a constructor to `factory.create(reporter)` (the event
   `MonitorCreated(clone, reporter)` gives the address). A host keeps
   one address per request, as now.
2. An instance id in every call (`observe(id, ...)`), one contract for
   all instances. Not chosen: it changes every call of the interface,
   the instances share one storage (a bug or a gas exhaustion in one can
   touch the others), and the commitment chain of an instance would have
   to be keyed by id.

The text of F.5 needs: the monitor of a contract instance may be created
from a shared model (the model is read-only and the same for every
instance of the CADL contract and version); the deployment consists of
the libraries, the data of the model, the implementation and a factory;
`initialize` replaces the constructor and can be called once.

## Compatibility

`cadl codegen -t solidity` generates the shared form by default (from
step 5), with or without regimes and versions; `--per-instance` gives
the per-instance form (`--shared-model` is kept and changes nothing).
The two forms have the same
operations, events and verdicts; the tests run the same traces on both
and compare them with the reference evaluator (`cadl norms-eval`).
The shared form and `--split-norms` combine: each part gets its model
and implementation; with the shared form a split is rarely needed.

## Costs (expected)

- Per instance: the clone (about 41 000 gas) and `initialize` (the
  reporter, the model addresses and a few counters: about 100 000 gas),
  instead of 5M to 15M per part.
- Per observation: a record read costs about 700 gas of EXTCODECOPY and
  1 000 to 3 000 of decoding, instead of 2 100 per cold storage word of
  the record. Records read again in the same call cost the same again
  (storage would be warm), so contents read many times per observation
  gain less.
- Once: the data contracts (200 gas a byte of model) and the
  implementation.

## Compiled contents and terms

Measured on the IW3IP disclosure request, the observations of the shared
form cost about the same as those of the monitor per instance: the gas
is in the interpreter, not in the reads of the model. Of the 2.75M gas of
the first observation, CadlNormsEval took 0.65M and CadlNormsValues
0.19M: for every node, a read and a decoding of its record, and for
every quantity a `string.concat` of its key, a keccak256 and a call of
`binop`.

So the shared form compiles what does not need the interpreter
(`norms_monitor_compiled.py`):

- **Contents.** A node that only reads values (a literal, a name, a
  quantity `A.q` or `A[k].q`, a key of the request, NOT, AND, OR, a
  comparison, IN) gets a Solidity function of its own, `n<id>`, with its
  keys hashed at compile time and `binop` inside the library. The roots
  of such subtrees are in libraries `CadlNormsCompiled<k>` (120 nodes at
  most each, so that each stays well below EIP-170; a larger subtree
  stays interpreted). `croot(id)`, a constant table, gives the library of
  a root; `CadlNormsEval.ev` and `evalTruth` call it before reading the
  node. The temporal operators, the values of a General content and the
  actor references with an index variable stay interpreted, and so do
  the operands they read (each operand that can be compiled is a root of
  its own).
- **Terms.** The event and message terms that `CadlNormsActs.occurs`
  matches (a trigger, an `until:`, the content of a message norm) get a
  function `t<j>` in libraries `CadlNormsTerms<k>` (30 terms each): the
  name of the message hashed at compile time, the patterns of the sender
  and the receiver with the declaration of their actor read at compile
  time (only the index of the actual actor, and the binding of an index
  variable, are read at run time). `ctroot(j)` gives the library.

A compiled node or term gives what the interpreter gives: the same order
of cases as `nameVal`, `memVal`, `andOr`, `inVals`, `binop`,
`actorMatches` and `isMember`. AND and OR stop at a decisive left operand,
which changes nothing since a compiled node only reads. The tests run
the random traces with the contents and terms compiled, split into many
libraries (3 nodes and 2 terms each), and not compiled at all, against
`cadl norms-eval`.

What is left of an observation is mostly the state of the instance: the
history of the values (`record`, `makeKnown`), the records of the norms
(`setSt`), the windows cleared at the end, and the commitment.

## The state of an instance

With the contents compiled, the observations of the IW3IP request cost
4.9M gas, and 3.1M of it is storage: 1.9M of new words written and 1.1M of
cold reads. A new storage word costs 22 100 gas, so the shared form
writes fewer words (`_state`, `_status` and `_words` in
`norms_monitor_shared.py`; the per-instance form, with or without
regimes and versions, is as before):

- **Values.** A value of a quantity is one word: its observation (32
  bits), its kind, and the number as int128; a string, or a number beyond
  int128, goes to `EvalData.wide` with a flag in the word. The word of a
  quantity, `EvalData.history[h]`, holds its last value, the count of its
  values and the first one kept (`prune`); the earlier values are in
  `hold`. A quantity observed once costs one word instead of four (the
  array length, the observation, the kind and the number), and a lookup
  of its last value reads one word. An instance has at most 2^32
  observations.
- **Known quantities.** A name with a value is known: its word is not
  zero. `known` is written only by `begin` and `addQuantities`, and the
  check of `makeKnown` (a name read inside a temporal operator) runs only
  after the first observation, where it cannot fail.
- **Norms.** The state, verdict and flags of a norm are 16 bits of
  `Monitor.sw`, 16 norms to a word: activating seven norms at the first
  observation writes one word. The times of a norm (`act`, `from`,
  `before`, `activatedAt`, `since`) are two words of its record, as
  int96 and 64 bits (|t| <= MAX_T < 2^74); two flag bits say which of
  them were written, so a time never written is not read, and a first
  activation at time 0 writes none. `from`, set for a reparation only, is
  read only when its flag is set. A norm that the end of the instance
  closes while it is active does not write `before` (a new word for most
  norms): a flag bit says that it was active until the last observation,
  where the instance was settled, and `nbefore` adds that time.
- **Observations.** The time of an observation on the clock of the
  contract, the time of the trace (`now`, which differs with regimes) and
  the lifecycle state before it (1 + its index among the states of the
  model) are one word, `EvalData.obs[n]` (`opush`, `otime`, `onow`,
  `ostate`), instead of a new word in each of two arrays (three with
  regimes) and their lengths.
- **Operators.** A norm that is fulfilled, violated or discharged clears
  only the operators of its kind of content (one temporal operator, the
  tree, or General), and none at the end of the instance, when nothing
  reads them again; at the end, the pending check reads only those too.
- **Counters.** The count of observations, the last time and the flags
  of the instance share one word, and `keepFrom` shares the word of
  `hasLifecycle`.

The state hash of the commitments is unchanged: the same fields, encoded
as before. The tests compare the shared form with `cadl norms-eval` as
before, and its chain of commitments with that of the per-instance form
on the same calls (with and without regimes); the per-instance form is
unchanged.

Measured with Hardhat (solc 0.8.28, 200 runs) on the IW3IP disclosure
request, the same on Prague and Osaka:

| gas | interpreted | contents compiled | and the state above | and the observations, `before`, the ids |
|---|---|---|---|---|
| create (clone and initialize) | 0.34M | 0.34M | 0.34M | 0.34M |
| begin | 0.35M | 0.35M | 0.21M | 0.21M |
| 3 observations | 7.09M | 4.88M | 2.79M | 2.42M (0.99 / 0.72 / 0.71M) |
| per request | 7.78M | 5.58M | 3.34M | **2.97M** |
| once (libraries, data, implementation, factory) | 39.8M | 42.8M | 43.9M | 44.6M |

The last column has the changes of "Regimes" below: `record` in
`CadlNormsItems` costs 12 500 gas per request, and reading the id of a
norm alone saves about 50 000 per observation that changes a norm
(`NormChanged`). With one optimizer run a request costs 2.99M. `begin` costs less because the state hash of its commitment
reads one word for the norms instead of seven per norm. What is left is
mostly the values observed (a new word per value), the reads of the
model, and the commitment.

## Regimes

A contract that some regime of the file does not have in force (A.7.1)
gets the regime part of the per-instance monitor
(`norms_monitor_regimes.sol`): the clock of the contract stops while it is
not in force, `observe`, `finish` and `nextDeadline` wrap those of the
base, and an orchestrator sets the regime with `setRegime`. In the shared
form (`shared_regimes` in `norms_monitor_shared.py`):

- the regimes are in the model, kind 16: the initial regime, the names
  and whether each has the contract out of force. `setRegime` reads them
  and keeps one flag, whether the current regime has the contract out of
  force, so an observation does not read the model for it; `regime()`
  gives the initial regime until the first `setRegime`;
- the state of the regimes (the orchestrator, the flags, the time of the
  trace, the time out of force and when the contract left force) is three
  words, the times as int96;
- the factory creates a clone with `create(reporter, orchestrator)`, and
  `initialize` takes the orchestrator;
- the values of an observation at which the contract is not in force are
  recorded by `CadlNormsItems.hold`.

The regime part adds about 3.3 KB to the implementation, more than the
room left below EIP-170. So the shared form, with or without regimes,
moves code from the implementation to the libraries: the recording of an
observation (`record`, with `prune` and `newKnown`) to `CadlNormsItems`,
and the copies of the operators of a norm (`loadMulti`, `loadGeneral`,
with their decoders) to `CadlNormsMulti`, and the implementation reads
the id of a norm (for `NormChanged` and `normIds`) without the decoder of
the whole record. The implementation without regimes goes from 23.2 KB
to about 19.2 KB, and with them is about 22.7 KB (solc 0.8.37, 200 runs),
plus about 88 B per 32 node ids up to the last compiled root (the table `croot`, which the implementation reads):
`shared_runtime` estimates it, and `cadl codegen` refuses a model whose
implementation it estimates above EIP-170. The tests run the random traces with regimes of the
per-instance form (`test_regime_targets.py`) on the shared form against
the reference, and check that only the orchestrator sets a regime, and
only one of the file.

## Versions

A contract that follows the versions of a run (K.11; `--version OTHER`)
gets the versions part of the per-instance monitor
(`norms_monitor_versions.sol`): the constructor fills the definitions of
the contract in every version, one version after the other, and an
instance has its own list of norms, each with the definition it follows,
and its own items; when a version takes effect, the amendment of F.6
rebuilds the lists. In the shared form
(`norms_monitor_shared_versions.py`):

- the definitions of every version are the norms, terms, rules and items
  of the model, as without versions. Kind 17 holds the versions: their
  names, transitional rules (keep, switch, switch with in_states), the
  first definition of a norm, item and rule of each, and their
  in_states. Kind 18 holds, per definition of a norm, one record of one
  size (`VDef`): the slot of its temporal content (that of the same norm
  in an earlier version when the content is the same text, so that F.6
  keeps its candidates), its on_amendment, and the numbers of its id, of
  the norm a transform activates and of its reparation. The numbers are
  only compared with each other, so the model needs no hash of an id;
- norm i of an instance follows definition `dbase + i`, where `dbase` is
  the first definition of the version it started with or was last
  amended to, unless bit 11 of its bits is set: then `dpx[i]` holds it.
  The first observation writes no word per norm (the list is its length
  and `dbase`); an amendment writes `dpx` only for a norm kept from an
  older version. The operators of a temporal content are kept per slot;
  everything the per-instance form reads as `normDefs[dp[i]]` and
  `windows[sl[dp[i]]]` the shared form reads as `mhead(ndef(i))` and
  `windows[nslot(i)]`;
- an item has its definition, start, identity and whether an amendment
  closed it in one word; the model keeps the texts of the items, which
  an amendment compares;
- `CadlNormsVersions` (a library, about 18 KB) plans the versions before
  an observation (only when the version in force changed or a switch
  waits), amends the instance (the rules of F.6, as in the per-instance
  form), and gives the marks and changes by id when an amendment changed
  the lists; otherwise the implementation reports the changes by index,
  as without versions;
- the factory creates a clone with `create(reporter, orchestrator)`;
  only the orchestrator calls `setVersion`.

The implementation is at most 20.7 KB (solc 0.8.24 and 0.8.37, 1 and 200
runs, plus the table `croot`). The tests run the random runs of versions
of the per-instance form (`test_version_targets.py`, with and without
changes of the items) against the reference, check the orchestrator, and
compare the chain of commitments with that of the per-instance form. On
the two versions of `examples/amendment_norms_v1.cadl` an instance with
five observations (one of them amended by switch with in_states) costs
2.7M gas, the clone 0.22M, instead of 11.3M per instance, the deployment
8.1M; the model, implementation and factory take about 11M once.

### Versions with regimes

A run whose versions have regimes (K.11, "Versions and regimes") gets the
part of `norms_monitor_regimes_versions.sol`: the regime is current before
the versions take effect, the contract is in force by the bindings of the
version in force, a version that takes effect while the contract is out
of force still reaches the instance and amends it at the next
observation in force (or at its end), and a regime current at some
observation must be a regime of every version used. In the shared form:

- kind 16 holds, per version, its initial regime, its regimes and
  whether each has the contract out of force;
- the state of the regimes (the current regime, the clock out of force,
  the versions used and the regimes seen, the lifecycle state the
  instance saw last) is in the Monitor, so that `CadlNormsVersions`
  reads it: `enter` (the regime and the clock of an observation; the
  model is read only when the version or the regime changed),
  `setRegime` and `settleOut` (the settlement out of force, after the
  amendments that waited) are there, and the implementation keeps
  `observe`, `finish` and `nextDeadline` as thin wrappers;
- the regime edits of the base (times of the trace in the events, the
  observation word, `CadlNormsItems.hold`) are those of the shared form
  with regimes (`regime_edits`).

The implementation is at most 22.8 KB and `CadlNormsVersions` at most
23.0 KB (solc 0.8.24 and 0.8.37, 1 and 200 runs). The tests run the random
runs of versions with regimes of the per-instance form against the
Python monitor with run_versions, check the orchestrator, and compare
the chain of commitments with that of the per-instance form. With the
regime STORM (which suspends the contract) in both versions of
`examples/amendment_norms_v1.cadl`, an instance with five observations,
one out of force and one amended, costs 2.9M gas, the clone 0.22M,
instead of 13.0M per instance, the deployment 9.4M.

## Steps

1. Plain monitor (no regimes, no versions): data contracts,
   implementation, factory, clones; `--shared-model`; tests against the
   reference on the random traces of the existing EVM tests; the
   measurement of the IW3IP disclosure request.
2. Regimes: the regime tables move into the model (kind 16). Done (see
   "Regimes").
3. Versions: the definitions of all versions are already one list; the
   version tables (`idh`, the ranges, the transitional rules) move into
   the model (kinds 17 and 18). Done, without regimes (see "Versions").
4. Versions with regimes: the regimes of every version in the model
   (kind 16), the state and logic of the regimes in `CadlNormsVersions`.
   Done (see "Versions with regimes").
5. Retire the per-instance form once the shared form covers the four
   variants (or keep it for small contracts, where it is simpler to
   deploy). Done: the shared form is the default and the per-instance
   form is kept behind `--per-instance`. Its generator is also the text
   that the shared form is derived from (`norms_monitor_shared*.py`
   edit it), so it stays in the code.
