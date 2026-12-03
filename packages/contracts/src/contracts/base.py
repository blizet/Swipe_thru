"""Shared error types for versioned contract DTOs.

Dependency-free on purpose: contracts are imported by the control plane, the
event dispatcher, the sandbox runtime, and Unified MCP, so nothing here may
import a peer package or anything under the control plane.
"""


class ContractsError(ValueError):
    """Base for every validation failure raised by a contract DTO."""


class ContractsVersionError(ContractsError):
    """A payload carries a contract version this runtime does not know."""


class ContractsValidationError(ContractsError):
    """A DTO was built from a payload that breaks a required field."""
