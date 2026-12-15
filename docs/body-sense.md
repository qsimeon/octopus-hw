# The command check

Octopus checks whether a command produced the expected device signals. A successful tool return only says the software accepted the request. The command check reads the device after that request and returns a deterministic verdict with the readings that support it. It does not call a model.

```mermaid
flowchart LR
    A[Command] --> B[Device adapter]
    B --> C[Simulated device]
    C --> D[Time series of readback]
    B --> E[Expectation]
    E --> F[Generic judge]
    D --> F
    F --> G[Verdict with evidence]
    G --> H[Recent device health]
```

## Verdicts

An **expectation** names a device signal, target, tolerance, settling duration and deadline. An **observation** contains the readings before and after a command. A **verdict** says one of three things:

| Verdict | Meaning |
|---|---|
| `done` | The required signals matched for the settling duration, with consecutive samples. |
| `not_done` | The expected result was not confirmed by the deadline, with an observable failure or a result that did not settle. A cause names the evidence-supported explanation. |
| `cannot_tell` | The readings are missing, stale or insufficient to distinguish completion from failure. |

The JSON includes the expectation, baseline, complete post-command time series and elapsed simulated time. Someone can inspect the evidence or judge it again. The judge compares values, not simulator fault labels.

## Device adapters

The generic judge in `octopus/body_sense.py` handles matching, sampling and settling. An adapter translates a command into an expectation, supplies readings and interprets failures. The two adapters share that judge and do not share device-specific rules.

The STS3215 adapter sends an individual joint goal through the simulated SDK. It requires the goal register to equal the requested target and present position, register 56, to stay within 5 raw encoder units with the moving flag clear for 0.2 simulated seconds. It samples every 0.05 seconds by default and waits at most 2 seconds. It never enables torque, changes a torque limit or repairs a fault. The experiment supplies an already-armed simulated bus. The existing manual re-arm behavior is unchanged.

The adapter records torque enable, torque limit (register 48), load, voltage, temperature and moving flag alongside position. It reports `torque_off`, `torque_limit_zero`, `blocked` for stable stopped-short readings with high load, `no_response` for absent packets, and `wrong_joint` when the addressed goal stays unchanged while another joint moves. `no_response` describes a communication failure. It does not prove that an unobserved physical device stayed still. Missing individual registers produce `cannot_tell`, not a fabricated value.

Frozen servo readback produces `cannot_tell:unchanged_readback` when it hides a move. An unchanged encoder value alone cannot identify a frozen sensor: an unknown low-load stall could look the same. The adapter does not inspect the simulator's actual position or fault flags to decide.

The virtual-camera adapter commands a capture. It requires a newer frame timestamp and nonconstant pixels, then observes that frame for 0.1 seconds within a 0.5-second deadline. It reports black or constant frames as `not_done`, and frozen or missing frames as `cannot_tell`. The camera has four synthetic pixels and needs neither OpenCV nor NumPy.

## Health

`health_summary` uses the newest command verdict for each requested device. Every device must have a recent `done` verdict to be called healthy. Failed, uncertain, missing or expired observations make the summary degraded and name the devices. The default freshness limit is 60 seconds. This describes recent commanded behavior, not a guarantee that an idle device is working now.

The regression representing three zeroed torque limits returns **degraded**, naming `joint_2`, `joint_3` and `joint_4`, even when the server process is alive. Process liveness is deliberately separate from device completion.

## Experiment

From the repository root:

```bash
uv sync --locked --python 3.12
uv run --locked pytest -q
uv run --locked python -m octopus.experiments.e1_sim --seed 0 --trials 200
```

`--trials` means trials **per condition**: seven servo conditions and four camera conditions, for 2,200 commands. Servo commands vary the joint, starting position, direction, distance and speed. Camera commands vary the synthetic scene and capture latency. Each trial starts with a fresh simulated device and one injected fault, or none. Servo travel distances are 60–400 raw units and speeds are 300–800 raw units per second. This keeps clean commands within the two-second deadline. The experiment samples servo feedback every 0.1 seconds.

The command writes [the results table](../results/e1-sim/results.md), [the JSON summary](../results/e1-sim/summary.json) and [all trial evidence](../results/e1-sim/trials.jsonl). An optional `--output` chooses another directory. The same seed and trial count produce identical file contents. Time to verdict measures simulated time through the final required reading, not computer runtime or real transport latency.

The confusion matrix compares injected conditions with verdicts and causes. Detection means any verdict other than `done`, including `cannot_tell`. The table separates uncertainty from diagnosed failures so that a perfect detection rate cannot be mistaken for perfect cause identification. False alarms count clean commands that did not return `done`.

## Limits

This is an offline software experiment. It does not wrap the deployed MCP tools or replace the daemon's WATCH and HEAL behavior. Wiring the evidence into deployed tool responses and device-health reporting remains separate work.

The simulator implements the same fault assumptions the adapters are designed to distinguish. It does not establish performance on real servo noise, friction, inertia, real stalls, delayed or corrupt packets, camera exposure, image content, real timestamps or real cameras. The high-load threshold is a simulation assumption, not a calibrated safety threshold. Trials use isolated commands and single faults. A concurrent unrelated move can confuse the wrong-joint diagnosis. The wrong-joint simulator reroutes goal writes while keeping readback addressed by joint. A complete wiring and identity swap may be invisible without an independent sensor.

A frozen sensor already reporting the requested target can appear successful. The servo protocol here has no trustworthy sample counter or independent physical reference to prove freshness. Real-device validation needs supervised measurements and independently checked readback before making hardware claims.
