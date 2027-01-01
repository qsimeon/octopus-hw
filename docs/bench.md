# The simulated bench

The simulated bench is a rig made of software: a six-joint arm on a serial port, a camera that films it, a speaker and a microphone in the same room. A client talks to it through device files and sockets, as it would talk to the Pi rig, or, with the bench's [Linux virtual machine](#in-a-linux-virtual-machine), through the ordinary kernel devices of a Linux system. The bench keeps a record of what each device really did, which the client can't see, and a fault injector can break any device while a run is going. A scorer then compares what the client claimed with what happened.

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
| Arm, whole adapter | `usb_drop`: the serial port disappears; clearing it plugs a new pseudo-terminal in under the same name (in the VM, a new USB device that the kernel names afresh) |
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

## In a Linux virtual machine

The same bench can put its devices inside a Linux virtual machine on the Mac, as the kernel devices a Pi would show, and keep everything else outside it. A client in the VM finds the arm with `lsusb` and `/dev/serial/by-id`, opens the camera with V4L2 and plays and records sound with ALSA. The simulation, the fault injector and the truth record stay in the bench process on the Mac, and the VM mounts no Mac folder, so nothing in the VM can read the record.

```mermaid
flowchart LR
    subgraph vmbox["Linux VM: what Octopus is given"]
        direction TB
        K["client<br/>(Octopus)"]
        D["/dev/ttyACM0 &nbsp; /dev/video0<br/>ALSA card Loopback"]
        B["bridge (root)<br/>the devices' far ends"]
        K <--> D <--> B
    end
    subgraph mac["the Mac: what Octopus is not given"]
        direction TB
        S["the bench process<br/>servos, camera, room"]
        T["truth.jsonl"]
        F["fault injector"]
        S --> T
        F --> S
    end
    B <-- "one TCP connection,<br/>opened with a token" --> S
```

| Device | What a client in the VM sees | Kernel piece |
|---|---|---|
| Arm | `/dev/ttyACM0` and `/dev/serial/by-id/usb-QinHeng_Electronics_USB_Single_Serial_5A7B004821-if00`. `lsusb` lists `1a86:55d3 QinHeng Electronics USB Single Serial`, the CH343 adapter on the SO-101 driver board | a USB gadget with one serial function, bound to USB/IP's virtual device controller and attached to the VM's own virtual host controller, where the usual `cdc_acm` driver takes it |
| Camera | `/dev/video0` named "USB 2.0 Camera", YUYV at 96 by 72, ten frames a second | `v4l2loopback` |
| Speaker | ALSA card `Loopback`, device 0, subdevice 0, with its status in `/run/octopus-bench/speaker0.json` | `snd-aloop` |
| Microphone | ALSA card `Loopback`, device 0, subdevice 1 | `snd-aloop` |

The bridge, a standard-library Python program the bench copies into the VM and runs as root, holds each device's far end: the gadget's `/dev/ttyGS0`, the camera's output side and the sound card's other half. It carries them over one TCP connection to the bench, and proves itself with a token the bench hands it on stdin. Clients run as the VM's `octopus` user, as Octopus would on a Pi: it belongs to the device groups and has no sudo, so it can't read the bridge's token or pose as a device. It can open each device but can't answer for one: the gadget's serial port is root's alone, the camera refuses a second writer, and the bridge holds the sound card's streams that feed the microphone and take the speaker's sound. The scorer grades a client's claims against what the bench recorded on the Mac, so a reading a client forged in the VM could mislead only that client. The bench measures the VM's clock against its own every two seconds and records it, and the scorer moves each claim from the VM onto the bench's clock by the nearest measurement: the VM's clock drifts by a few milliseconds a minute between Lima's corrections. A camera claim from the VM names its frame by the digest of its pixels, which the truth record also keeps. When the bench stops, or fails partway through starting, the bridge removes the devices it made and detaches only the arm it attached; anything it can't remove goes in its log, which the bench keeps with the truth record.

Set-up, once, with [Lima](https://lima-vm.io):

```bash
brew install lima
limactl create --name=octobench octopus/bench/octobench.yaml   # Ubuntu 26.04, no Mac folder mounted
limactl start octobench                                        # adds the kernel's fake devices and the octopus user
```

Then:

```bash
uv run --locked python -m octopus.bench demo --vm octobench           # both clients run in the VM
uv run --locked python -m octopus.bench up /tmp/rig --vm octobench    # inject, clear, status and score as above
OCTOPUS_BENCH_VM=octobench uv run --locked pytest tests/test_bench_vm.py
```

The demo in the VM gives the grades of the table above, step for step. What the VM adds is behaviour a pseudo-terminal can't show. When the arm's USB adapter drops while a program still holds its port open, the adapter comes back as `/dev/ttyACM1`: the old handle fails with an input/output error and the kernel won't reuse the name until it is closed. Only the `/dev/serial/by-id` name stays the same. A tool that remembers `/dev/ttyACM0` loses the arm after a replug, which is the case Octopus's `reprobe` step exists for and which this bench can now produce on demand.

## Limits

The user-space bench runs on macOS or Linux. Its serial port is a real pseudo-terminal, but its camera and sound devices are a frame file and sockets, and its USB identity is a file.

The VM bench shows ordinary device nodes, but it doesn't hide what they are. `lsmod` lists `usbip_vudc`, `vhci_hcd`, `v4l2loopback` and `snd_aloop`, the sound card is named `Loopback`, and the arm sits on a virtual host controller. A client that digs will find the fakes, so the bench tests whether a client checks its work, not whether it can tell a real rig from a simulated one. The speaker's status is a file standing in for a Bluetooth stack, and a disconnected speaker keeps its ALSA device, where a real Bluetooth speaker would vanish. Lima's own user in the VM has passwordless sudo, as in every Lima VM. The bench uses it only to start the bridge and install the client, which then runs as `octopus`. Lima's networking maps one VM address to the Mac's loopback, which is how the bridge reaches the bench, and it would let anything in the VM reach every other service there too. The VM's firewall closes that access for every user in the VM, and it loads at every boot before the VM's network comes up. It lets root (the bridge) reach the bench's one port while the bench runs, and lets anyone ask Lima's address for DNS and DHCP. Every other TCP or UDP connection to the Mac is dropped: to its loopback, to the network addresses the bench reports for it at each start (kept for the next boot), and to any address in the private ranges a local network uses. IPv6 TCP and UDP are dropped except to multicast addresses. DNS and the internet over IPv4 stay open, so the client can install its packages.

Either way, the simulated devices behave as they were written to behave: passing the bench says nothing about a device nobody has modelled, which is what the real rig is for.
