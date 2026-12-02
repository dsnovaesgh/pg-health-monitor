"""Findings, thresholds and the report."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import IntEnum


class Severity(IntEnum):
    INFO = 0
    WARNING = 1
    CRITICAL = 2


@dataclass
class Finding:
    check: str
    severity: Severity
    target: str  # table, index, query or session
    summary: str  # one line a non-DBA can read
    detail: dict = field(default_factory=dict)
    fix: str = ""  # SQL or setting, ready to review (never run automatically)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["severity"] = self.severity.name.lower()
        return d


@dataclass(frozen=True)
class Thresholds:
    unused_index_min_bytes: int = 10 * 1024**2
    redundant_index_critical_bytes: int = 1024**3
    seq_scan_min_rows: int = 100_000
    seq_scan_min_scans: int = 50
    io_query_share: float = 0.25  # one query doing >= 25% of all disk reads
    temp_query_min_bytes: int = 100 * 1024**2
    bloat_ratio: float = 0.20
    bloat_min_dead: int = 10_000
    connections_warning: float = 0.60
    connections_critical: float = 0.80
    idle_in_tx_seconds: int = 300
    long_running_seconds: int = 60
    cache_hit_warning: float = 0.99
    cache_hit_critical: float = 0.95
    stats_min_age_days: float = 7.0  # younger stats make "unused" claims weak


def human_bytes(n: float) -> str:
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"
