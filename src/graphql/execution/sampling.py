"""Field timing sampling for GraphQL execution.

This module provides the machinery to measure how long the resolution of each
field takes.  In contrast to wrapping resolver functions (e.g. via middleware),
the sampling is driven by the execution engine itself and therefore bound to
the actual :class:`~graphql.pyutils.Path` of the field in the response.  This
has two important consequences:

- Synchronous results, awaitable results and exceptions all produce a sample
  through the same code path, so their records have the same shape.
- When the same resolver is invoked through two different aliases, the two
  invocations are sampled separately because each alias gets its own response
  path.
"""

from time import perf_counter
from typing import Callable, List, NamedTuple, Optional, Union

try:  # Python >= 3.8
    from typing import Protocol, runtime_checkable
except ImportError:  # Python 3.6/3.7
    from typing_extensions import Protocol, runtime_checkable  # type: ignore

from ..pyutils import Path, inspect

__all__ = [
    "FieldTimingSample",
    "FieldTimingSampler",
    "TimingSampler",
    "on_field_timing",
]


class FieldTimingSample(NamedTuple):
    """A single timing sample for one resolved field.

    Each time the execution engine resolves a field, it creates one sample --
    regardless of whether the resolver returned a plain value, an awaitable,
    or raised an exception.

    Attributes:
        path: The response path of the field (as returned by
            :meth:`Path.as_list <graphql.pyutils.Path.as_list>`).  Two aliases
            of the same field therefore produce samples with different paths.
        field_name: The name of the field in the schema (not the response key,
            which may differ when an alias is used).
        parent_type: The name of the type that owns the field.
        start: The value of :func:`time.perf_counter` immediately before the
            resolver was called.
        end: The value of :func:`time.perf_counter` once the resolver call was
            finished, i.e. after an awaitable result or an exception was fully
            observed.
        duration: ``end - start``, in fractional seconds.
        error: The exception raised by the resolver while producing its value,
            if any, otherwise ``None``. Errors raised later while completing
            the value (e.g. by nested fields) are recorded on their own field's
            sample instead.
    """

    path: List[Union[str, int]]
    field_name: str
    parent_type: str
    start: float
    end: float
    duration: float
    error: Optional[BaseException]


@runtime_checkable
class FieldTimingSampler(Protocol):
    """Protocol for objects that collect field timing samples.

    A sampler is started right before the resolver function of a field is
    invoked and finished once the outcome of the invocation -- a plain value,
    an awaited value or an exception -- is known.
    """

    def on_field_start(self, path: Path, field_name: str, parent_type: str) -> None:
        """Called immediately before a field resolver is invoked."""

    def on_field_end(
        self,
        path: Path,
        field_name: str,
        parent_type: str,
        start: float,
        end: float,
        error: Optional[BaseException],
    ) -> None:
        """Called after a field resolver finished, with its timing and error."""


# A timing sampler is either an object implementing the sampler protocol, or a
# simple callback that receives each completed :class:`FieldTimingSample`.
TimingSampler = Union[FieldTimingSampler, Callable[[FieldTimingSample], None]]


class _CallbackSampler:
    """Adapter that turns a sample callback into a :class:`FieldTimingSampler`."""

    __slots__ = "callback"

    def __init__(self, callback: Callable[[FieldTimingSample], None]):
        self.callback = callback

    def on_field_start(self, path: Path, field_name: str, parent_type: str) -> None:
        pass

    def on_field_end(
        self,
        path: Path,
        field_name: str,
        parent_type: str,
        start: float,
        end: float,
        error: Optional[BaseException],
    ) -> None:
        self.callback(
            FieldTimingSample(
                path=path.as_list(),
                field_name=field_name,
                parent_type=parent_type,
                start=start,
                end=end,
                duration=end - start,
                error=error,
            )
        )


def on_field_timing(
    callback: Callable[[FieldTimingSample], None],
) -> FieldTimingSampler:
    """Create a timing sampler that forwards each sample to ``callback``.

    The callback is invoked once per resolved field with a fully populated
    :class:`FieldTimingSample`, including the response path and the exception
    (if any) that was raised.
    """
    return _CallbackSampler(callback)


def coerce_timing_sampler(
    sampler: Optional[TimingSampler],
) -> Optional[FieldTimingSampler]:
    """Normalize a user-provided timing sampler.

    Callables are wrapped using :func:`on_field_timing`; objects implementing
    the sampler protocol are returned unchanged.
    """
    if sampler is None:
        return None
    if hasattr(sampler, "on_field_start") and hasattr(sampler, "on_field_end"):
        return sampler
    if callable(sampler):
        return _CallbackSampler(sampler)
    raise TypeError(
        "timing_sampler must be a callable or provide 'on_field_start'"
        f" and 'on_field_end' methods, got {inspect(sampler)}."
    )
