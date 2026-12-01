"""Hermes CLI adapter (not installed) per plan §14.7."""

from mesh.adapters.base import StubAdapter


class HermesAdapter(StubAdapter):
    """Adapter for Hermes (not installed)."""

    id = "hermes"
    binary_names = ["hermes"]
