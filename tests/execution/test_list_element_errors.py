"""Regression tests for list-element failure pruning and nullability.

When resolving a list field, a failure of one element (a throwing resolver or
a ``null`` produced for a ``String!``/object ``!`` field) must be completed
according to the GraphQL nullability rules:

* a failure confined to a nullable element/field turns only that position into
  ``null``; sibling elements and sibling fields keep their completed values;
* a failure crossing a ``NonNull`` element/list/parent boundary nulls the
  nearest nullable enclosing field (or the whole ``data`` boundary when the
  root field itself is non-null);
* the reported error path always keeps the deepest failing position, including
  the list index and nested field names, instead of being truncated to the
  list or parent field.

The tests below pin the caller-visible ``ExecutionResult`` (``data`` shape and
error messages/paths) for the three distinct failure levels:

1. an individual list element fails (``element failure``);
2. the list field as a whole fails, or propagation nulls the whole list
   (``list failure``);
3. the enclosing parent object field fails or is nulled by propagation
   (``parent object failure``).

Both the synchronous API (``execute_sync``) and the asynchronous API
(``execute`` with asynchronous resolvers) are covered, since the list
completion code has separate sync and awaitable item paths.
"""

import json
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, cast

from pytest import mark

from graphql.error import GraphQLError
from graphql.execution import ExecutionResult, execute, execute_sync
from graphql.language import parse
from graphql.utilities import build_schema

# ---------------------------------------------------------------------------
# Schema: one list field for every combination of list/element nullability,
# plus nested object fields with nullable and non-nullable boundaries.
# ---------------------------------------------------------------------------

SCHEMA = build_schema(
    """
    type Leaf {
      value: String!
      note: String
    }

    type Element {
      id: String!
      name: String
      child: Leaf
      childNonNull: Leaf!
    }

    type Container {
      title: String!
      elements: [Element]
      nonNullElements: [Element!]
      requiredNonNullElements: [Element!]!
    }

    type Query {
      sibling: String
      otherSibling: String

      elements: [Element]
      nonNullElements: [Element!]
      requiredList: [Element]!
      requiredAll: [Element!]!

      container: Container
      requiredContainer: Container!

      brokenList: [Element]
      requiredBrokenList: [Element]!
    }
    """
)


# ---------------------------------------------------------------------------
# Test data and failure injection helpers.
#
# A callable placed as a field value is invoked by the default field resolver
# (for both mappings and objects), so ``raising`` simulates a resolver that
# throws while the surrounding data stays otherwise healthy.  ``async_raising``
# does the same with an async resolver to exercise the awaitable execution
# paths.  Plain ``None`` values simulate a non-null field completing to null.
# ---------------------------------------------------------------------------


def raising(message: str) -> Callable[[Any], Any]:
    """Return a synchronous resolver that always raises ``RuntimeError``."""

    def resolve(_info: Any) -> Any:
        raise RuntimeError(message)

    resolve.__name__ = "raising_resolver"
    return resolve


def async_raising(message: str) -> Callable[[Any], Awaitable[Any]]:
    """Return an asynchronous resolver that always raises ``RuntimeError``."""

    async def resolve(_info: Any) -> Any:
        raise RuntimeError(message)

    resolve.__name__ = "async_raising_resolver"
    return resolve


def leaf(value: Any = "leaf-value", note: str = "leaf-note") -> Dict[str, Any]:
    return {"value": value, "note": note}


def element(index: int, **overrides: Any) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "id": f"element-{index}-id",
        "name": f"element-{index}-name",
        "child": leaf(f"child-{index}", f"child-note-{index}"),
        "childNonNull": leaf(f"child-non-null-{index}", f"child-non-null-note-{index}"),
    }
    data.update(overrides)
    return data


def healthy_container() -> Dict[str, Any]:
    return {
        "title": "container-title",
        "elements": [element(0), element(1), element(2)],
        "nonNullElements": [element(0), element(1), element(2)],
        "requiredNonNullElements": [element(0), element(1), element(2)],
    }


def base_root() -> Dict[str, Any]:
    """A root value with all fields healthy except what a test overrides."""
    return {
        "sibling": "sibling-value",
        "otherSibling": "other-sibling-value",
        "elements": [element(0), element(1), element(2)],
        "nonNullElements": [element(0), element(1), element(2)],
        "requiredList": [element(0), element(1), element(2)],
        "requiredAll": [element(0), element(1), element(2)],
        "container": healthy_container(),
        "requiredContainer": healthy_container(),
        "brokenList": [element(0), element(1), element(2)],
        "requiredBrokenList": [element(0), element(1), element(2)],
    }


def assert_execution_result(
    result: ExecutionResult,
    expected_data: Any,
    expected_errors: Optional[List[Tuple[str, List[Any]]]] = None,
) -> None:
    """Assert the data boundary and the ordered (message, path) error list."""
    assert isinstance(result, ExecutionResult)
    assert result.data == expected_data
    if expected_errors is None:
        assert result.errors is None
        return
    assert result.errors is not None
    actual_errors = [(error.message, list(error.path or [])) for error in result.errors]
    assert actual_errors == expected_errors
    for error in result.errors:
        assert isinstance(error, GraphQLError)
        # Every reported error must carry a path; the executor always locates
        # field errors (including list item errors) with a path.
        assert error.path


def run_sync(query: str, root: Any) -> ExecutionResult:
    return execute_sync(SCHEMA, parse(query), root)


async def run_async(query: str, root: Any) -> ExecutionResult:
    result = execute(SCHEMA, parse(query), root)
    return await cast(Awaitable[ExecutionResult], result)


# ---------------------------------------------------------------------------
# 1. Element-level failures: the failure stays inside one list element and the
#    nearest nullable boundary turns only that position (or a nested field of
#    it) into null.  Sibling elements and root sibling fields are retained.
# ---------------------------------------------------------------------------


def describe_element_failures_are_pruned_within_the_list():
    def nulls_the_failing_nullable_element_but_keeps_siblings():
        query = """
            {
              sibling
              otherSibling
              elements {
                id
                name
              }
            }
        """
        root = base_root()
        root["elements"][1]["id"] = raising("element id failure at index 1")

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {
                "sibling": "sibling-value",
                "otherSibling": "other-sibling-value",
                "elements": [
                    {"id": "element-0-id", "name": "element-0-name"},
                    None,
                    {"id": "element-2-id", "name": "element-2-name"},
                ],
            },
            [("element id failure at index 1", ["elements", 1, "id"])],
        )

    def treats_a_null_from_a_non_null_element_field_as_an_element_failure():
        query = """
            {
              elements {
                id
                name
              }
            }
        """
        root = base_root()
        root["elements"][1]["id"] = None

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {
                "elements": [
                    {"id": "element-0-id", "name": "element-0-name"},
                    None,
                    {"id": "element-2-id", "name": "element-2-name"},
                ]
            },
            [
                (
                    "Cannot return null for non-nullable field Element.id.",
                    ["elements", 1, "id"],
                )
            ],
        )

    def prunes_only_the_nullable_nested_object_that_contains_a_failing_leaf():
        # ``Element.child`` is nullable while ``Leaf.value`` is non-null: the
        # non-null violation propagates only to ``child``, which becomes null
        # inside the otherwise retained element.
        query = """
            {
              sibling
              elements {
                id
                name
                child {
                  value
                  note
                }
              }
            }
        """
        root = base_root()
        root["elements"][1]["child"]["value"] = raising("nested leaf value failure")

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {
                "sibling": "sibling-value",
                "elements": [
                    {
                        "id": "element-0-id",
                        "name": "element-0-name",
                        "child": {
                            "value": "child-0",
                            "note": "child-note-0",
                        },
                    },
                    {
                        "id": "element-1-id",
                        "name": "element-1-name",
                        "child": None,
                    },
                    {
                        "id": "element-2-id",
                        "name": "element-2-name",
                        "child": {
                            "value": "child-2",
                            "note": "child-note-2",
                        },
                    },
                ],
            },
            [("nested leaf value failure", ["elements", 1, "child", "value"])],
        )

    def propagates_through_a_non_null_nested_object_to_the_nullable_element():
        # ``Element.childNonNull`` is ``Leaf!``; a failure in its non-null
        # ``value`` field crosses that boundary and nulls the whole element
        # because the list element type ``Element`` is nullable.
        query = """
            {
              elements {
                id
                childNonNull {
                  value
                }
              }
            }
        """
        root = base_root()
        root["elements"][1]["childNonNull"]["value"] = raising(
            "non-null nested leaf failure"
        )

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {
                "elements": [
                    {
                        "id": "element-0-id",
                        "childNonNull": {"value": "child-non-null-0"},
                    },
                    None,
                    {
                        "id": "element-2-id",
                        "childNonNull": {"value": "child-non-null-2"},
                    },
                ]
            },
            [
                (
                    "non-null nested leaf failure",
                    ["elements", 1, "childNonNull", "value"],
                )
            ],
        )

    def applies_element_pruning_when_the_list_itself_is_non_null():
        # ``requiredList: [Element]!`` has a non-null list but nullable
        # elements; the list boundary is never crossed by an element failure.
        query = """
            {
              sibling
              requiredList {
                id
                name
              }
            }
        """
        root = base_root()
        root["requiredList"][1]["id"] = raising("required list element failure")

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {
                "sibling": "sibling-value",
                "requiredList": [
                    {"id": "element-0-id", "name": "element-0-name"},
                    None,
                    {"id": "element-2-id", "name": "element-2-name"},
                ],
            },
            [
                (
                    "required list element failure",
                    ["requiredList", 1, "id"],
                )
            ],
        )

    def reports_every_failing_element_with_its_index_and_keeps_good_elements():
        query = """
            {
              elements {
                id
              }
            }
        """
        # Five elements with failures at indices 1 and 3, each surrounded by
        # retainable elements.
        root = base_root()
        root["elements"] = [element(0), element(1), element(2), element(3), element(4)]
        root["elements"][1]["id"] = raising("failure at index one")
        root["elements"][3]["id"] = raising("failure at index three")

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {
                "elements": [
                    {"id": "element-0-id"},
                    None,
                    {"id": "element-2-id"},
                    None,
                    {"id": "element-4-id"},
                ]
            },
            [
                ("failure at index one", ["elements", 1, "id"]),
                ("failure at index three", ["elements", 3, "id"]),
            ],
        )


# ---------------------------------------------------------------------------
# 2. List-level failures: either the list resolver/value itself is invalid,
#    or a failure crosses a ``NonNull`` element/list boundary so that the whole
#    list position (and possibly the whole ``data`` boundary) is nulled.
# ---------------------------------------------------------------------------


def describe_list_failures_null_the_whole_list_position():
    def non_nullable_elements_make_one_failure_null_the_entire_list():
        # ``nonNullElements: [Element!]``: the failing element itself is
        # non-nullable, so propagation crosses the element boundary and the
        # nullable list field completes to ``null``.  Root sibling fields are
        # retained and the error path keeps the deep index/field position.
        query = """
            {
              sibling
              nonNullElements {
                id
                name
              }
              otherSibling
            }
        """
        root = base_root()
        root["nonNullElements"][1]["id"] = raising("non-null element failure")

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {
                "sibling": "sibling-value",
                "nonNullElements": None,
                "otherSibling": "other-sibling-value",
            },
            [("non-null element failure", ["nonNullElements", 1, "id"])],
        )

    def deep_nested_failure_through_non_null_element_still_nulls_list():
        # The failure is several levels deep, but the ``Element!`` boundary
        # propagates it to the list field; the path must not be shortened to
        # ``["nonNullElements"]``.
        query = """
            {
              nonNullElements {
                id
                childNonNull {
                  value
                }
              }
            }
        """
        root = base_root()
        root["nonNullElements"][1]["childNonNull"]["value"] = raising(
            "deep failure behind non-null element"
        )

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {"nonNullElements": None},
            [
                (
                    "deep failure behind non-null element",
                    ["nonNullElements", 1, "childNonNull", "value"],
                )
            ],
        )

    def non_null_list_of_non_null_elements_nulls_the_entire_data_boundary():
        # ``requiredAll: [Element!]!`` is a non-null root field.  A propagated
        # element failure reaches the top level: ``data`` itself is ``None``
        # (there is no retainable root object), while the deep error path is
        # preserved.
        query = """
            {
              sibling
              requiredAll {
                id
              }
            }
        """
        root = base_root()
        root["requiredAll"][1]["id"] = raising("fatal non-null list failure")

        result = run_sync(query, root)

        assert_execution_result(
            result,
            None,
            [
                (
                    "fatal non-null list failure",
                    ["requiredAll", 1, "id"],
                )
            ],
        )

    def list_resolver_error_is_reported_at_the_list_path_and_nulls_only_list():
        # The list field resolver itself throws: this is a list-level failure
        # located at the list field path, not at an element index.
        query = """
            {
              sibling
              brokenList {
                id
              }
              otherSibling
            }
        """
        root = base_root()
        root["brokenList"] = raising("list resolver blew up")

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {
                "sibling": "sibling-value",
                "brokenList": None,
                "otherSibling": "other-sibling-value",
            },
            [("list resolver blew up", ["brokenList"])],
        )

    def non_iterable_list_value_is_reported_at_the_list_path():
        query = """
            {
              brokenList {
                id
              }
            }
        """
        root = base_root()
        root["brokenList"] = 42

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {"brokenList": None},
            [
                (
                    "Expected Iterable, but did not find one for field"
                    " 'Query.brokenList'.",
                    ["brokenList"],
                )
            ],
        )

    def resolver_error_of_a_non_null_list_nulls_the_entire_data():
        # ``requiredBrokenList: [Element]!`` is non-null even though its
        # elements are nullable; a resolver failure at the field itself cannot
        # be contained and nulls the whole response data boundary.
        query = """
            {
              sibling
              requiredBrokenList {
                id
              }
            }
        """
        root = base_root()
        root["requiredBrokenList"] = raising("non-null list resolver blew up")

        result = run_sync(query, root)

        assert_execution_result(
            result,
            None,
            [("non-null list resolver blew up", ["requiredBrokenList"])],
        )


# ---------------------------------------------------------------------------
# 3. Whole parent object failures: the enclosing object field fails (resolver
#    throw or propagated non-null violation) and is nulled at its own
#    nullability boundary, while fields at the enclosing level survive.
# ---------------------------------------------------------------------------


def describe_parent_object_failures_are_contained_at_parent_boundary():
    def nullable_parent_resolver_failure_nulls_only_the_parent():
        query = """
            {
              sibling
              container {
                title
              }
              otherSibling
            }
        """
        root = base_root()
        root["container"] = raising("container resolver blew up")

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {
                "sibling": "sibling-value",
                "container": None,
                "otherSibling": "other-sibling-value",
            },
            [("container resolver blew up", ["container"])],
        )

    def non_null_parent_resolver_failure_nulls_the_entire_data():
        query = """
            {
              sibling
              requiredContainer {
                title
              }
            }
        """
        root = base_root()
        root["requiredContainer"] = raising("required container blew up")

        result = run_sync(query, root)

        assert_execution_result(
            result,
            None,
            [("required container blew up", ["requiredContainer"])],
        )

    def element_failure_inside_a_parent_list_prunes_element_but_keeps_parent():
        # The failure is nested inside ``container.elements``; the nullable
        # element boundary absorbs it, so the parent object and its own
        # ``title`` sibling field remain intact.
        query = """
            {
              sibling
              container {
                title
                elements {
                  id
                  name
                  child {
                    value
                  }
                }
              }
              otherSibling
            }
        """
        root = base_root()
        root["container"]["elements"][1]["id"] = raising("parent list element failure")

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {
                "sibling": "sibling-value",
                "container": {
                    "title": "container-title",
                    "elements": [
                        {
                            "id": "element-0-id",
                            "name": "element-0-name",
                            "child": {"value": "child-0"},
                        },
                        None,
                        {
                            "id": "element-2-id",
                            "name": "element-2-name",
                            "child": {"value": "child-2"},
                        },
                    ],
                },
                "otherSibling": "other-sibling-value",
            },
            [
                (
                    "parent list element failure",
                    ["container", "elements", 1, "id"],
                )
            ],
        )

    def non_null_list_inside_parent_propagates_and_nulls_the_parent():
        # ``Container.requiredNonNullElements: [Element!]!`` crosses both the
        # non-null element and non-null list boundaries; the error propagates
        # out of the parent object completion and is contained by the nullable
        # ``container: Container`` root field, which becomes ``null``.
        query = """
            {
              sibling
              container {
                title
                requiredNonNullElements {
                  id
                }
              }
              otherSibling
            }
        """
        root = base_root()
        root["container"]["requiredNonNullElements"][1]["id"] = raising(
            "parent non-null list propagation failure"
        )

        result = run_sync(query, root)

        assert_execution_result(
            result,
            {
                "sibling": "sibling-value",
                "container": None,
                "otherSibling": "other-sibling-value",
            },
            [
                (
                    "parent non-null list propagation failure",
                    [
                        "container",
                        "requiredNonNullElements",
                        1,
                        "id",
                    ],
                )
            ],
        )


# ---------------------------------------------------------------------------
# 4. Caller contract: the formatted wire response and async parity.
# ---------------------------------------------------------------------------


def describe_caller_visible_response_contract():
    def formatted_error_carries_data_boundary_path_and_locations():
        query = """
            {
              sibling
              nonNullElements {
                id
              }
            }
        """
        root = base_root()
        root["nonNullElements"][1]["id"] = raising("wire contract failure")

        result = run_sync(query, root)

        assert result.data == {
            "sibling": "sibling-value",
            "nonNullElements": None,
        }
        assert result.errors is not None
        assert len(result.errors) == 1
        error = result.errors[0]
        assert error.message == "wire contract failure"
        assert error.path == ["nonNullElements", 1, "id"]
        # The location points at the selected ``id`` field node inside the
        # list selection, not at the enclosing ``nonNullElements`` field.
        assert error.locations == [(5, 17)]

        formatted = result.formatted
        assert formatted["data"] == result.data
        assert formatted["errors"] == [
            {
                "message": "wire contract failure",
                "locations": [{"line": 5, "column": 17}],
                "path": ["nonNullElements", 1, "id"],
            }
        ]
        # The formatted result must be directly JSON-serializable, as the
        # executor result handed to an HTTP/WebSocket caller would be.
        json.dumps(formatted)

    @mark.asyncio
    async def async_execution_matches_sync_pruning_and_error_paths():
        # Run the representative failure shapes through the asynchronous API
        # with asynchronous resolvers and assert the same caller-visible
        # boundaries and paths as the synchronous tests.
        async_root = base_root()
        async_root["elements"][1]["id"] = async_raising("async element failure")
        result = await run_async(
            """
            {
              sibling
              elements { id name }
            }
            """,
            async_root,
        )
        assert_execution_result(
            result,
            {
                "sibling": "sibling-value",
                "elements": [
                    {"id": "element-0-id", "name": "element-0-name"},
                    None,
                    {"id": "element-2-id", "name": "element-2-name"},
                ],
            },
            [("async element failure", ["elements", 1, "id"])],
        )

        async_root = base_root()
        async_root["elements"][1]["child"]["value"] = async_raising(
            "async nested leaf failure"
        )
        result = await run_async(
            """
            {
              elements { id child { value } }
            }
            """,
            async_root,
        )
        assert_execution_result(
            result,
            {
                "elements": [
                    {"id": "element-0-id", "child": {"value": "child-0"}},
                    {"id": "element-1-id", "child": None},
                    {"id": "element-2-id", "child": {"value": "child-2"}},
                ]
            },
            [
                (
                    "async nested leaf failure",
                    ["elements", 1, "child", "value"],
                )
            ],
        )

        async_root = base_root()
        async_root["nonNullElements"][1]["id"] = async_raising(
            "async non-null element failure"
        )
        result = await run_async(
            """
            {
              sibling
              nonNullElements { id }
              otherSibling
            }
            """,
            async_root,
        )
        assert_execution_result(
            result,
            {
                "sibling": "sibling-value",
                "nonNullElements": None,
                "otherSibling": "other-sibling-value",
            },
            [
                (
                    "async non-null element failure",
                    ["nonNullElements", 1, "id"],
                )
            ],
        )

        async_root = base_root()
        async_root["requiredAll"][1]["id"] = async_raising("async fatal list failure")
        result = await run_async(
            """
            {
              sibling
              requiredAll { id }
            }
            """,
            async_root,
        )
        assert_execution_result(
            result,
            None,
            [("async fatal list failure", ["requiredAll", 1, "id"])],
        )

        async_root = base_root()
        async_root["container"]["requiredNonNullElements"][1]["id"] = async_raising(
            "async parent propagation failure"
        )
        result = await run_async(
            """
            {
              sibling
              container { title requiredNonNullElements { id } }
              otherSibling
            }
            """,
            async_root,
        )
        assert_execution_result(
            result,
            {
                "sibling": "sibling-value",
                "container": None,
                "otherSibling": "other-sibling-value",
            },
            [
                (
                    "async parent propagation failure",
                    [
                        "container",
                        "requiredNonNullElements",
                        1,
                        "id",
                    ],
                )
            ],
        )
