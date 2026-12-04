"""Fault catalog, injection engine, scenarios and evaluation. All of it is ground truth:
nothing here may reach what the agent sees."""

# The catalog first, then the held-out types, which add themselves to its FAULTS. Here, so
# that whatever module of this package is imported first, FAULTS is whole (held_out builds
# on the catalog's classes, so the catalog cannot import it itself).
from ocpp_ops.faults import catalog, held_out  # noqa: F401
