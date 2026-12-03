"""Tiny sample package. The version marker is baked in at build time."""

__version__ = "1.0.0"


def hello() -> str:
    return f"hello from demo-pkg {__version__}"
