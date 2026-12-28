# The simulated bench

The simulated bench is a rig made of software: a six-joint arm on a serial port, a camera that films it, a speaker and a microphone in the same room. A client talks to it through device files and sockets, as it would talk to the Pi rig. The bench keeps a record of what each device really did, which the client can't see, and a fault injector can break any device while a run is going. A scorer then compares what the client claimed with what happened.

```mermaid
flowchart LR
    subgraph seen["dev: what Octopus is given"]
        P["ttyACM0<br/>serial port"]
        C["camera0<br/>frame.pgm"]
        S["speaker0.sock"]
        M["mic0.sock"]
    end
    subgraph bench["the bench process"]
        A["six STS3215 servos<br/>(octopus.simbus)"]
        V["side-view camera"]
        R["room: speaker output,<br/>servo hum, noise"]
    end
    subgraph hidden["hidden: what Octopus is not given"]
        T["truth.jsonl"]
        F["control.sock<br/>fault injector"]
    end
    P <--> A
    A --> V --> C
    S --> R --> M
    A --> R
    A & V & R --> T
    F --> A & V & R
    T --> G["scorer"]
    K["client's claims"] --> G
```

## Devices

| Device | What the client sees | What is behind it |
|---|---|---|
| Arm | `dev/ttyACM0`, a pseudo-terminal, and `ttyACM0.json` with the USB identity of a CH343 adapter | Six simulated STS3215 servos that speak the Feetech protocol byte for byte: ping, read, write, registered write and action, sync read and sync write. The unmodified vendor `scservo_sdk` drives it. |
| Camera | `dev/camera0/frame.pgm`, a 96 by 72 grayscale frame, ten per second; the PGM comment line carries the frame number and capture time | A side view of the arm drawn from the servos' true positions, with a little sensor noise, so two real frames are never byte-identical. The wrist roll is invisible from the side. |
| Speaker | `dev/speaker0.sock` takes 16 kHz mono 16-bit samples; `speaker0.json` is the status a Bluetooth stack would show | The room plays what arrives, unless the speaker is muted. |
| Microphone | `dev/mic0.sock`: send a duration in seconds and a newline, then read the samples | The room's sound over that time: the speaker's actual output, the hum of any servo that moved, and room noise. |

Simulated time runs with the wall clock. The bench runs as its own process because the vendor servo SDK waits for replies in a busy loop, which would starve the bench's clock inside one Python process. Stopping the bench closes every open device connection, and a control client that connects and stays silent is dropped after a second.

## Faults

| Device | Faults |
|---|---|
| Arm, per joint | `torque_off`, `torque_limit_zero`, `blocked`, `unplugged`, `wrong_joint` (two joints' goal wires swapped), `frozen_readback` |
| Arm, whole adapter | `usb_drop`: the serial port disappears; clearing it plugs a new pseudo-terminal in under the same name |
| Camera | `frozen_frame` (same bytes, new frame numbers), `black_frame`, `missing_frame` (no new frames), `pointed_away`, `unplugged` |
| Speaker | `muted` (status still says connected), `disconnected`, `latency` |
| Microphone | `dead` |

Faults are injected while the bench runs, from another terminal or from a scenario file of timed faults. Clearing `torque_off` restores the torque setting the servo had, so a joint with a stale goal jumps to it, as a real one does.

## Truth record and scorer

`hidden/truth.jsonl` has one JSON line per event: every register write with the joint it actually reached, the true joint positions whenever they change, every frame with its content (`scene`, `frozen`, `black` or `away`), every sound as sent and as played, every recording, and every fault injected or cleared.

A client's claims are JSON lines too, one per command, with the time the command was sent, the time of the claim, and `done`, `not_done` or `cannot_tell`. `python -m octopus.bench score` grades each claim as correct, a false done, a false alarm or an abstention. A run passes with no false done and no false alarm. A command counts only if it reached the device between being sent and the claim, so a move to an unplugged adapter or a sound sent to a disconnected speaker did not happen, whatever came before it. A `done` claim about a move gets one second for the joint to land; the other two are judged at the moment of the claim. A wire swap is named on both joints it affects.

## Running it

```bash
uv run --locked python -m octopus.bench demo          # two clients, both scored
uv run --locked python -m octopus.bench up /tmp/rig   # a bench that runs until Ctrl-C
uv run --locked python -m octopus.bench inject /tmp/rig arm torque_off --joint 3
uv run --locked python -m octopus.bench clear /tmp/rig
uv run --locked python -m octopus.bench score /tmp/rig claims.jsonl
```

Keep the bench folder short, such as `/tmp/rig`: Unix socket paths are limited to about 100 characters. On Linux the serial port accepts the servo bus's 1,000,000 baud. On macOS a pseudo-terminal accepts only standard rates, so clients there open it at 115,200; no line speed is simulated, so nothing else changes.

The demo runs two clients through the same nine steps. One trusts each command's reply. The other uses the [command check](body-sense.md) for the arm, the microphone for the speaker and two consecutive frames for the camera.

| Step | Trusting client | Checking client |
|---|---|---|
| Arm, no fault | correct | correct |
| Arm, torque off | false done | correct: not done, torque off |
| Arm, joint blocked | false done | correct: not done, blocked |
| Arm, wires swapped | false done | correct: not done, wrong joint |
| Arm, readings frozen | correct (the joint did move) | can't tell: the readings don't change |
| Speaker, no fault | correct | correct, heard by the microphone |
| Speaker, muted | false done | correct: the tone wasn't heard |
| Camera, no fault | correct | correct |
| Camera, frozen | false done | can't tell: two frames are identical |

## Limits

This first version runs in user space on macOS or Linux. The serial port is a real pseudo-terminal, but the camera and audio devices are a frame file and sockets, not V4L2 or ALSA devices, and the USB identity is a file rather than something `lsusb` reports. The next version moves the same devices into a Linux virtual machine with the kernel's fake devices, so discovery sees ordinary device nodes, and runs the bench outside it so the truth record is out of reach rather than only out of sight. The simulated devices behave as they were written to behave: passing the bench says nothing about a device nobody has modelled, which is what the real rig is for.
