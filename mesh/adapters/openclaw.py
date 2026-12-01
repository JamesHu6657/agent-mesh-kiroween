"""OpenClaw CLI adapter (not installed) per plan §14.8."""

from mesh.adapters.base import StubAdapter


class OpenclawAdapter(StubAdapter):
    """Adapter for OpenClaw (not installed)."""

    id = "openclaw"
    binary_names = ["openclaw"]
