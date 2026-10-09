"""Developer aid: show where the driver's frames differ from a fixture's.

    PYTHONPATH=src python tests/diff_fixture.py c10_ch1 i04_si5
"""
import json
import os
import sys
import warnings

sys.path.insert(0, os.path.dirname(__file__))
from test_captures import cal_fixture, sensitivities, simulate, technique  # noqa: E402

from openchi import Potentiostat  # noqa: E402

for name in sys.argv[1:]:
    fx = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", name + ".json")))
    table, trims = cal_fixture()
    sim = simulate(fx, table, trims)
    m = fx["macro"]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        pot = Potentiostat(sim)
        pot.read_calibration()
        sim.frames.clear()
        try:
            pot.run(technique(m), channels=m["chans"] if m["tech"] != "ocpt" else [1],
                    sensitivity=sensitivities(m), quiet_time=0)
        except Exception as e:  # noqa: BLE001
            print(name, "run error:", e)
    sent = [(c, w) for c, w in sim.frames if c not in (0x70, 0x3E, 0x07)]
    want = [(c, w) for c, w in fx["frames"]]
    print(f"== {name} {m}")
    if [c for c, _ in sent] != [c for c, _ in want]:
        print("  cmds sent", [hex(c) for c, _ in sent])
        print("  cmds want", [hex(c) for c, _ in want])
    for (c1, w1), (c2, w2) in zip(sent, want):
        if (c1, w1) != (c2, w2):
            diffs = [(i, a, b) for i, (a, b) in enumerate(zip(w1, w2)) if a != b]
            print(f"  cmd {c1:#04x}/{c2:#04x} len {len(w1)}/{len(w2)} (word, ours, vendor): {diffs}")
