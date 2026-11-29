"""Regenerate every research result from the data in the repository, in dependency order.

In plain words: one command that re-runs all the experiments and rewrites research/output/, so
anyone can check every number in docs/RESEARCH.md.

    python -m research.run_all
"""
from __future__ import annotations

from . import relval, study_events, study_factors, study_micro, study_portfolio, study_robustness


def main() -> None:
    study_events.main()        # writes the event tables the factor study reads
    relval.main()
    study_micro.main()
    study_factors.main()
    study_portfolio.main()
    study_robustness.main()


if __name__ == "__main__":
    main()
