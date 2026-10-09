"""Measurement results: named columns plus the context needed to reproduce them."""
from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field
from typing import Any, Iterator


@dataclass
class Result:
    """One run. ``columns`` maps a column name to one value per point.

    Column names follow a small convention: ``E`` (V) or ``t`` (s) for the
    x-axis, then per channel ``i1``, ``i1_fwd``, ``i1_rev``, ``i1_diff`` (A),
    ``q1`` (C) or ``E1`` (V) depending on the technique.
    """

    technique: str
    params: dict[str, Any]
    channels: list[int]
    sensitivity: dict[int, float]
    columns: dict[str, list[float]] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(next(iter(self.columns.values()), []))

    def __getitem__(self, name: str) -> list[float]:
        return self.columns[name]

    def rows(self) -> Iterator[dict[str, float]]:
        names = list(self.columns)
        for vals in zip(*self.columns.values()):
            yield dict(zip(names, vals))

    def to_csv(self, path: str | None = None) -> str:
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(self.columns)
        for vals in zip(*self.columns.values()):
            w.writerow(f"{v:.6g}" for v in vals)
        text = buf.getvalue()
        if path:
            with open(path, "w", newline="") as f:
                f.write(text)
        return text

    def to_dataframe(self):
        import pandas as pd

        df = pd.DataFrame(self.columns)
        df.attrs.update({"technique": self.technique, "params": self.params, **self.meta})
        return df

    def to_json(self) -> str:
        return json.dumps({"technique": self.technique, "params": self.params, "channels": self.channels,
                           "sensitivity": self.sensitivity, "meta": self.meta, "columns": self.columns})
