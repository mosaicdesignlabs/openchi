"""Where the driver must refuse, and what it may never send."""
from __future__ import annotations

import glob
import itertools
import json
import os
import warnings

import pytest

from openchi import CA, CC, CV, DPV, IT, LSV, NPV, OCP, SWV
from openchi.encoding import timer
from openchi.instrument import plan_run
from openchi.techniques.amperometric import interval

HERE = os.path.dirname(__file__)


def recorded_commands() -> set[int]:
    cmds = set()
    for p in glob.glob(os.path.join(HERE, "fixtures", "*.json")):
        fx = json.load(open(p))
        cmds.update(c for c, _ in fx.get("frames", []))
    return cmds


@pytest.mark.parametrize("tech, chans", [
    (IT(0.0, 0.05, 2.0), [1]),
    (CA(0.0, 0.2, 0.0, 2, 0.25, 0.005), [1]),
    (CC(0.0, 0.2, 2, 0.25, 0.005), [1]),
])
def test_uncharacterised_readout_is_refused(tech, chans):
    with pytest.raises(NotImplementedError):
        plan_run(tech, chans, 1e-6)


def test_five_byte_multichannel_readout_is_refused():
    with pytest.raises(NotImplementedError):
        plan_run(IT(0.0, 2.0, 20.0), [1, 2], 1e-6)


def test_half_millisecond_timer_matches_vendor_rounding():
    assert timer(interval(0.0005)) == (15537, 0, 0)
    assert timer(interval(0.001)) == (57203, 1, 0)


def test_channel_one_is_required():
    with pytest.raises(ValueError):
        plan_run(SWV(-0.15, -0.45), [2, 3], 1e-6)


def test_potential_window_is_enforced():
    with pytest.raises(ValueError):
        CV(0.0, 3.5, -0.4)


SWEEP = [
    *(SWV(-0.15, -0.45, 0.001, a, f) for a, f in itertools.product((0.025, 0.05), (10, 100, 400))),
    *(CV(0.0, 0.4, -0.4, v, 2, si) for v, si in itertools.product((0.02, 0.1, 1.0), (0.001, 0.002))),
    LSV(0.0, 0.3), LSV(0.3, 0.0, 0.05),
    DPV(0.0, 0.3), DPV(0.3, 0.0, amplitude=0.025), NPV(0.0, 0.3),
    *(IT(0.1, si, 2.0) for si in (0.0005, 0.001, 0.01, 0.1)),
    *(CA(0.0, 0.2, 0.0, 2, 0.25, si) for si in (0.0005, 0.001, 0.01)),
    CC(0.0, 0.2, 2, 0.25, 0.001),
    OCP(0.1, 2.0),
]


@pytest.mark.parametrize("tech", SWEEP, ids=lambda t: f"{t.name}")
@pytest.mark.parametrize("chans", [[1], [1, 2], [1, 2, 3]], ids=lambda c: f"{len(c)}ch")
def test_only_recorded_commands_are_sent(tech, chans):
    if tech.name == "OCP" and chans != [1]:
        pytest.skip("OCP is channel 1 only")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            pl = plan_run(tech, chans, 1e-6)
        except NotImplementedError:
            return
    sent = {c for c, _ in pl.prerun + pl.postrun} | {pl.block_cmd}
    assert sent <= recorded_commands(), f"unrecorded command(s): {sorted(map(hex, sent - recorded_commands()))}"
