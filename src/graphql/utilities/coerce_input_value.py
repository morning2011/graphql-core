from typing import Any, Callable, Dict, List, NamedTuple, Optional, Union, cast


from ..error import GraphQLError
from ..pyutils import (
    Path,
    did_you_mean,
    inspect,
    is_iterable,
    print_path_list,
    suggestion_list,
    Undefined,
)
from ..type import (
    GraphQLInputObjectType,
    GraphQLInputType,
    GraphQLList,
    GraphQLScalarType,
    is_leaf_type,
    is_input_object_type,
    is_list_type,
    is_non_null_type,
    GraphQLNonNull,
)

__all__ = [
    "InputCoercionDiagnostic",
    "InputCoercionResult",
    "coerce_input_value",
    "coerce_input_value_with_diagnostics",
    "INVALID_VALUE",
    "MISSING_REQUIRED_FIELD",
    "NON_NULL_VIOLATION",
    "NOT_A_MAPPING",
    "UNKNOWN_FIELD",
]


OnErrorCB = Callable[[List[Union[str, int]], Any, GraphQLError], None]

# Machine-readable codes classifying the per-leaf input coercion diagnostics.
NON_NULL_VIOLATION = "NON_NULL_VIOLATION"
"""A non-nullable type was coerced with None or Undefined."""
MISSING_REQUIRED_FIELD = "MISSING_REQUIRED_FIELD"
"""A required field of an input object type was not provided."""
UNKNOWN_FIELD = "UNKNOWN_FIELD"
"""A provided field is not defined by the input object type."""
NOT_A_MAPPING = "NOT_A_MAPPING"
"""An input object type was coerced with a non-mapping value."""
INVALID_VALUE = "INVALID_VALUE"
"""A leaf (scalar or enum) value could not be parsed."""


class InputCoercionDiagnostic(NamedTuple):
    """A serializable diagnostic for a single leaf input coercion problem.

    Each diagnostic corresponds to exactly one leaf problem, so multiple
    problems within the same input value never overwrite each other. The
    ``path`` preserves the nested position, using string keys for input
    object fields and integer indices for list positions, while ``value``
    holds the original (invalid) value as provided by the client.
    """

    code: str
    """Machine-readable classification of the problem."""
    path: List[Union[str, int]]
    """Nested path to the offending value (fields and list indices)."""
    value: Any
    """The original value that caused the problem."""
    message: str
    """Human-readable description of the problem."""

    def to_dict(self) -> Dict[str, Any]:
        """Return a serializable dict representation of the diagnostic.

        The result is JSON-serializable as long as the original value is.
        """
        return {
            "code": self.code,
            "path": list(self.path),
            "value": self.value,
            "message": self.message,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "InputCoercionDiagnostic":
        """Recreate a diagnostic from its dict representation."""
        return cls(
            code=data["code"],
            path=list(data["path"]),
            value=data.get("value"),
            message=data["message"],
        )

    def __str__(self) -> str:
        prefix = "Invalid value"
        if self.path:
            prefix += f" at 'value{print_path_list(self.path)}'"
        return f"{prefix}: {self.message}"


class InputCoercionResult(NamedTuple):
    """The outcome of coercing an input value while collecting diagnostics."""

    value: Any
    """The coerced value (with invalid leaves replaced by Undefined)."""
    diagnostics: List[InputCoercionDiagnostic]
    """One diagnostic per leaf problem, in order of occurrence."""

    @property
    def is_valid(self) -> bool:
        """Whether the input value was coerced without any problems."""
        return not self.diagnostics

    def to_dict(self) -> Dict[str, Any]:
        """Return a serializable dict representation of the result."""
        return {
            "value": self.value,
            "diagnostics": [diagnostic.to_dict() for diagnostic in self.diagnostics],
        }


# Internal error callback that also receives a machine-readable code.
OnErrorWithCodeCB = Callable[[List[Union[str, int]], Any, GraphQLError, str], None]


def default_on_error(
    path: List[Union[str, int]], invalid_value: Any, error: GraphQLError
) -> None:
    error_prefix = "Invalid value " + inspect(invalid_value)
    if path:
        error_prefix += f" at 'value{print_path_list(path)}'"
    error.message = error_prefix + ": " + error.message
    raise error


def coerce_input_value(
    input_value: Any,
    type_: GraphQLInputType,
    on_error: OnErrorCB = default_on_error,
    path: Optional[Path] = None,
) -> Any:
    """Coerce a Python value given a GraphQL Input Type."""

    def forward_error(
        path_: List[Union[str, int]],
        invalid_value: Any,
        error: GraphQLError,
        _code: str,
    ) -> None:
        on_error(path_, invalid_value, error)

    return _coerce_input_value(input_value, type_, forward_error, path)


def coerce_input_value_with_diagnostics(
    input_value: Any, type_: GraphQLInputType
) -> InputCoercionResult:
    """Coerce a Python value, collecting a diagnostic for every leaf problem.

    In contrast to :func:`coerce_input_value` with the default error callback,
    this function never raises for invalid input. Instead, it collects one
    serializable :class:`InputCoercionDiagnostic` per leaf problem, preserving
    the nested path (including list positions), the kind of problem (unknown
    field, missing required field, invalid leaf value, ...) and the original
    value, so that multiple leaf errors never overwrite each other.
    """
    diagnostics: List[InputCoercionDiagnostic] = []
    append_diagnostic = diagnostics.append

    def on_error(
        path: List[Union[str, int]],
        invalid_value: Any,
        error: GraphQLError,
        code: str,
    ) -> None:
        append_diagnostic(
            InputCoercionDiagnostic(
                code=code,
                path=list(path),
                value=invalid_value,
                message=error.message,
            )
        )

    value = _coerce_input_value(input_value, type_, on_error, None)
    return InputCoercionResult(value=value, diagnostics=diagnostics)


def _coerce_input_value(
    input_value: Any,
    type_: GraphQLInputType,
    on_error: OnErrorWithCodeCB,
    path: Optional[Path] = None,
) -> Any:
    """Coerce a Python value, reporting a code with every error."""
    if is_non_null_type(type_):
        if input_value is not None and input_value is not Undefined:
            type_ = cast(GraphQLNonNull, type_)
            return _coerce_input_value(input_value, type_.of_type, on_error, path)
        on_error(
            path.as_list() if path else [],
            input_value,
            GraphQLError(
                f"Expected non-nullable type '{inspect(type_)}' not to be None."
            ),
            NON_NULL_VIOLATION,
        )
        return Undefined

    if input_value is None or input_value is Undefined:
        # Explicitly return the value null.
        return None

    if is_list_type(type_):
        type_ = cast(GraphQLList, type_)
        item_type = type_.of_type
        if is_iterable(input_value):
            coerced_list: List[Any] = []
            append_item = coerced_list.append
            for index, item_value in enumerate(input_value):
                append_item(
                    _coerce_input_value(
                        item_value, item_type, on_error, Path(path, index, None)
                    )
                )
            return coerced_list
        # Lists accept a non-list value as a list of one.
        return [_coerce_input_value(input_value, item_type, on_error, path)]

    if is_input_object_type(type_):
        type_ = cast(GraphQLInputObjectType, type_)
        if not isinstance(input_value, dict):
            on_error(
                path.as_list() if path else [],
                input_value,
                GraphQLError(f"Expected type '{type_.name}' to be a mapping."),
                NOT_A_MAPPING,
            )
            return Undefined

        coerced_dict: Dict[str, Any] = {}
        fields = type_.fields

        for field_name, field in fields.items():
            field_value = input_value.get(field_name, Undefined)

            if field_value is Undefined:
                if field.default_value is not Undefined:
                    # Use out name as name if it exists (extension of GraphQL.js).
                    coerced_dict[field.out_name or field_name] = field.default_value
                elif is_non_null_type(field.type):  # pragma: no cover else
                    type_str = inspect(field.type)
                    on_error(
                        path.as_list() if path else [],
                        input_value,
                        GraphQLError(
                            f"Field '{field_name}' of required type '{type_str}'"
                            " was not provided."
                        ),
                        MISSING_REQUIRED_FIELD,
                    )
                continue

            coerced_dict[field.out_name or field_name] = _coerce_input_value(
                field_value, field.type, on_error, Path(path, field_name, type_.name)
            )

        # Ensure every provided field is defined.
        for field_name in input_value:
            if field_name not in fields:
                suggestions = suggestion_list(field_name, fields)
                on_error(
                    path.as_list() if path else [],
                    input_value,
                    GraphQLError(
                        f"Field '{field_name}' is not defined by type '{type_.name}'."
                        + did_you_mean(suggestions)
                    ),
                    UNKNOWN_FIELD,
                )
        return type_.out_type(coerced_dict)

    if is_leaf_type(type_):
        # Scalars determine if a value is valid via `parse_value()`, which can throw to
        # indicate failure. If it throws, maintain a reference to the original error.
        type_ = cast(GraphQLScalarType, type_)
        try:
            parse_result = type_.parse_value(input_value)
        except GraphQLError as error:
            on_error(path.as_list() if path else [], input_value, error, INVALID_VALUE)
            return Undefined
        except Exception as error:
            on_error(
                path.as_list() if path else [],
                input_value,
                GraphQLError(
                    f"Expected type '{type_.name}'. {error}", original_error=error
                ),
                INVALID_VALUE,
            )
            return Undefined
        if parse_result is Undefined:
            on_error(
                path.as_list() if path else [],
                input_value,
                GraphQLError(f"Expected type '{type_.name}'."),
                INVALID_VALUE,
            )
        return parse_result

    # Not reachable. All possible input types have been considered.
    raise TypeError(f"Unexpected input type: {inspect(type_)}.")
