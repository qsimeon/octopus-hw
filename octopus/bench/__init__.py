"""A simulated bench for testing Octopus without hardware.

See ``docs/bench.md``. ``python -m octopus.bench --help`` lists the commands.
"""

from octopus.bench.bench import FAULTS, Bench, BenchProcess, send_control

__all__ = ["Bench", "BenchProcess", "FAULTS", "send_control"]
