"""CtxPack — deterministic session memory for long-running agents, plus a
zero-dependency domain-knowledge packer with progressive hydration.

"Compaction is a commit, not a loss event."
"""

__version__ = "1.3.0"

__all__ = ["__version__", "brief", "step_brief"]


def brief(*args, **kwargs):
    """Budgeted ledger briefing. See :func:`ctxpack.agent.brief.brief`."""
    from .agent.brief import brief as _brief
    return _brief(*args, **kwargs)


def verify(*args, **kwargs):
    """Deterministic PR/ledger check. See ``ctxpack.agent.verify.verify``."""
    from .agent.verify import verify as _verify
    return _verify(*args, **kwargs)


def step_brief(*args, **kwargs):
    """Hand back facts tagged for a step or path."""
    from .agent.step_brief import step_brief as _step_brief
    return _step_brief(*args, **kwargs)
