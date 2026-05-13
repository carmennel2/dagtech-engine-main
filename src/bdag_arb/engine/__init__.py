"""Engine package.

Submodules are intentionally NOT eagerly re-exported here — that would force
heavy dependencies (ccxt) to load whenever anything in the engine package is
imported. Import submodules directly, e.g.:

    from bdag_arb.engine.opportunity import OpportunityScanner
    from bdag_arb.engine.phase2 import run_phase2
"""
