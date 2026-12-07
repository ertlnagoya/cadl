# Design: a shared model for the Solidity norms monitor (cadl 0.3.55)

Status: being implemented on branch `claude/solidity-monitor-scale-64819a`
(item 7, option B of the IW3IP combo study). The first step covers the
monitor without regimes and versions; the rest is listed under "Steps".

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

The data starts with a table of 13 offsets (4 bytes each), one per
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

`cadl codegen -t solidity` keeps the per-instance form by default.
`--shared-model` generates the shared form (for the monitors without
regimes and versions, first step). The two forms have the same
operations, events and verdicts; the tests run the same traces on both
and compare them with the reference evaluator (`cadl norms-eval`).
`--shared-model` and `--split-norms` combine: each part gets its model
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


1. Plain monitor (no regimes, no versions): data contracts,
   implementation, factory, clones; `--shared-model`; tests against the
   reference on the random traces of the existing EVM tests; the
   measurement of the IW3IP disclosure request.
2. Regimes: the regime tables move into the model (kind 13).
3. Versions: the definitions of all versions are already one list; the
   version tables (`idh`, the ranges, the transitional rules) move into
   the model (kinds 14 and later).
4. Retire the per-instance form once the shared form covers the four
   variants (or keep it for small contracts, where it is simpler to
   deploy).
