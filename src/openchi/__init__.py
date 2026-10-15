"""Native Python driver for CH Instruments 1000-series multi-channel potentiostats.

Talks to the instrument directly over its USB serial port. No vendor software,
no Windows. Unofficial and not affiliated with CH Instruments, Inc.
"""
from .calibration import Calibration
from .instrument import Identity, Potentiostat, ProtocolError, UnverifiedWarning, plan_run
from .result import Result
from .techniques import CA, CC, CV, DPV, IT, LSV, NPV, OCP, SWV, AmperometricIT
from .transport import SimulatedInstrument

__version__ = "0.1.2"

__all__ = ["CA", "CC", "CV", "DPV", "IT", "LSV", "NPV", "OCP", "SWV", "AmperometricIT", "Calibration", "Identity",
           "Potentiostat", "ProtocolError", "Result", "SimulatedInstrument", "UnverifiedWarning", "plan_run"]
