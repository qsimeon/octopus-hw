# E1 simulator results

Seed 0; 200 trials per condition; 2200 commands. Times are simulated seconds, not wall-clock latency.

Detection means a verdict other than done. Uncertainty is not a diagnosed failure.

| Device | Injected fault | Done | Not done | Cannot tell | Detection | Median seconds |
|---|---|---:|---:|---:|---:|---:|
| arm | none | 200 | 0 | 0 | — | 0.60 |
| arm | torque_off | 0 | 200 | 0 | 100.0% | 2.00 |
| arm | torque_limit_zero | 0 | 200 | 0 | 100.0% | 2.00 |
| arm | blocked | 0 | 200 | 0 | 100.0% | 2.00 |
| arm | unplugged | 0 | 200 | 0 | 100.0% | 2.00 |
| arm | wrong_joint | 0 | 200 | 0 | 100.0% | 2.00 |
| arm | frozen_readback | 0 | 0 | 200 | 100.0% | 2.00 |
| camera | none | 200 | 0 | 0 | — | 0.20 |
| camera | frozen_frame | 0 | 0 | 200 | 100.0% | 0.50 |
| camera | black_frame | 0 | 200 | 0 | 100.0% | 0.50 |
| camera | missing_frame | 0 | 0 | 200 | 100.0% | 0.50 |

False alarms: 0/400 clean trials (0.0%).

## Confusion matrix

| Injected condition | Returned verdict | Commands |
|---|---|---:|
| arm/none | done | 200 |
| arm/torque_off | not_done:torque_off | 200 |
| arm/torque_limit_zero | not_done:torque_limit_zero | 200 |
| arm/blocked | not_done:blocked | 200 |
| arm/unplugged | not_done:no_response | 200 |
| arm/wrong_joint | not_done:wrong_joint | 200 |
| arm/frozen_readback | cannot_tell:unchanged_readback | 200 |
| camera/none | done | 200 |
| camera/frozen_frame | cannot_tell:stale_frame | 200 |
| camera/black_frame | not_done:black_frame | 200 |
| camera/missing_frame | cannot_tell:missing_readback | 200 |

## Three zeroed torque limits

Health: **degraded**.
- joint_2: not_done (torque_limit_zero).
- joint_3: not_done (torque_limit_zero).
- joint_4: not_done (torque_limit_zero).
