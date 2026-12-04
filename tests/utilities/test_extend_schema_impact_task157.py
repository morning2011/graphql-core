"""Tests for the schema extension impact reporting feature.

The extension API must keep the original schema and the extended schema
isolated, expose the newly added and rebuilt results of an extension, and
allow several independent extensions of the same original schema without
changing the original schema's execution results.
"""

from typing import Any, Dict, List

from graphql import build_schema, graphql_sync, print_schema
from graphql.language import parse, print_ast
from graphql.type import (
    GraphQLArgument,
    GraphQLField,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    validate_schema,
)
from graphql.utilities import (
    SchemaExtensionChangeKind,
    SchemaExtensionImpact,
    extend_schema,
    extend_schema_and_report,
    extend_schema_with_impact,
)
from graphql.utilities.extend_schema import (
    SchemaExtensionChanges,
    SchemaExtensionReport,
    extend_schema_with_changes,
    extend_schema_with_diff,
    extend_schema_with_report,
    get_schema_extension_impact,
)

from ..utils import dedent

SIMPLE_SCHEMA_SDL = dedent(
    """
    type Query {
      oldField: String
    }
    """
)


def test_impact_reports_new_types_and_directives() -> None:
    base = build_schema(SIMPLE_SCHEMA_SDL)
    document = parse(
        dedent(
            """
            type NewType {
              value: Int
            }

            directive @newDirective on OBJECT

            extend type Query {
              addedField: NewType
            }
            """
        )
    )

    impact = extend_schema_with_impact(base, document)

    assert isinstance(impact, SchemaExtensionImpact)
    assert impact.schema is not base
    assert validate_schema(impact.schema) == []

    assert impact.added_type_names == ("NewType",)
    assert [directive.name for directive in impact.added_directives] == [
        "newDirective"
    ]

    added_names = [(change.kind, change.name, change.parent) for change in impact.added]
    assert (SchemaExtensionChangeKind.TYPE_ADDED, "NewType", None) in added_names
    assert (
        SchemaExtensionChangeKind.DIRECTIVE_ADDED,
        "newDirective",
        None,
    ) in added_names
    assert (
        SchemaExtensionChangeKind.FIELD_ADDED,
        "addedField",
        "Query",
    ) in added_names
    assert (SchemaExtensionChangeKind.FIELD_ADDED, "value", "NewType") in added_names

    # Every reported added element is the object living in the extended schema.
    new_type = impact.schema.get_type("NewType")
    assert impact.added_types[0] is new_type
    assert impact.added_directives[0] is impact.schema.get_directive("newDirective")
    added_field = impact.schema.get_type("Query").fields["addedField"]
    field_change = next(
        change
        for change in impact.added
        if change.kind is SchemaExtensionChangeKind.FIELD_ADDED
        and change.name == "addedField"
    )
    assert field_change.element is added_field


def test_impact_reports_rebuilt_existing_type() -> None:
    base = build_schema(SIMPLE_SCHEMA_SDL)
    document = parse("extend type Query { newField: String }")

    impact = extend_schema_with_impact(base, document)

    assert "Query" in impact.rebuilt_type_names
    query_change = next(
        change
        for change in impact.rebuilt
        if change.kind is SchemaExtensionChangeKind.TYPE_REBUILT
        and change.name == "Query"
    )
    extended_query = impact.schema.get_type("Query")
    assert query_change.element is extended_query
    # The rebuilt Query is a fresh object, never the original.
    assert extended_query is not base.get_type("Query")
    # The original Query is untouched and does not know the new field.
    original_query = base.get_type("Query")
    assert original_query is not None
    assert "newField" not in original_query.fields
    assert set(original_query.fields) == {"oldField"}


def test_impact_lists_every_member_kind() -> None:
    base = build_schema(
        dedent(
            """
            type Query {
              thing: Thing
            }

            type Thing implements Named {
              name: String
            }

            interface Named {
              name: String
            }

            enum Color {
              RED
            }

            input Filter {
              q: String
            }

            union Search = Thing
            """
        )
    )
    document = parse(
        dedent(
            """
            extend type Thing implements AddedInterface {
              extra: Int
              age: Int
              addedName: String
            }

            interface AddedInterface {
              addedName: String
            }

            extend interface Named {
              age: Int
            }

            extend enum Color {
              BLUE
            }

            extend input Filter {
              limit: Int
            }

            extend union Search = AddedObject

            type AddedObject {
              id: ID
            }
            """
        )
    )

    impact = extend_schema_with_impact(base, document)
    kinds = {change.kind for change in impact.added}

    assert SchemaExtensionChangeKind.FIELD_ADDED in kinds
    assert SchemaExtensionChangeKind.ENUM_VALUE_ADDED in kinds
    assert SchemaExtensionChangeKind.INPUT_FIELD_ADDED in kinds
    assert SchemaExtensionChangeKind.INTERFACE_ADDED in kinds
    assert SchemaExtensionChangeKind.UNION_MEMBER_ADDED in kinds

    by_parent: Dict[str, List[str]] = {}
    for change in impact.added_members:
        by_parent.setdefault(change.parent or "", []).append(change.name)

    assert "extra" in by_parent["Thing"]
    assert "addedName" in by_parent["AddedInterface"]
    assert "age" in by_parent["Named"]
    assert "BLUE" in by_parent["Color"]
    assert "limit" in by_parent["Filter"]
    assert "AddedObject" in by_parent["Search"]
    assert "AddedInterface" in [
        change.name
        for change in impact.added_members
        if change.kind is SchemaExtensionChangeKind.INTERFACE_ADDED
    ]

    assert validate_schema(impact.schema) == []


def test_empty_extension_document_reports_nothing_and_keeps_schema() -> None:
    base = build_schema(SIMPLE_SCHEMA_SDL)
    # An executable document without any type system definitions is a no-op.
    document = parse("{ oldField }")

    impact = extend_schema_with_impact(base, document)

    assert impact.schema is base
    assert impact.changes == ()
    assert impact.added == ()
    assert impact.rebuilt == ()
    assert impact.added_types == ()
    assert impact.rebuilt_types == ()
    assert impact.to_dict() == {"added": [], "rebuilt": []}


def test_impact_schema_matches_plain_extend_schema() -> None:
    base = build_schema(SIMPLE_SCHEMA_SDL)
    document = parse("extend type Query { newField: String }")

    plain_extended = extend_schema(base, document)
    impact = extend_schema_with_impact(base, document)

    assert print_schema(impact.schema) == print_schema(plain_extended)
    assert validate_schema(impact.schema) == []


def test_extend_schema_and_report_returns_schema_and_impact() -> None:
    base = build_schema(SIMPLE_SCHEMA_SDL)
    document = parse("extend type Query { newField: String }")

    extended_schema, impact = extend_schema_and_report(base, document)

    assert isinstance(impact, SchemaExtensionImpact)
    assert extended_schema is impact.schema
    assert "newField" in extended_schema.get_type("Query").fields  # type: ignore


def test_report_aliases_are_the_same_feature() -> None:
    assert extend_schema_with_changes is extend_schema_with_impact
    assert extend_schema_with_report is extend_schema_with_impact
    assert extend_schema_with_diff is extend_schema_with_impact
    assert get_schema_extension_impact is extend_schema_with_impact
    assert SchemaExtensionChanges is SchemaExtensionImpact
    assert SchemaExtensionReport is SchemaExtensionImpact

    base = build_schema(SIMPLE_SCHEMA_SDL)
    document = parse("extend type Query { newField: String }")

    impact_via_changes = extend_schema_with_changes(base, document)
    impact_via_report = extend_schema_with_report(base, document)
    assert isinstance(impact_via_changes, SchemaExtensionChanges)
    assert isinstance(impact_via_report, SchemaExtensionReport)
    assert impact_via_changes.added_type_names == ()
    assert "Query" in impact_via_changes.rebuilt_type_names

    # The report supports unpacking into (schema, added, rebuilt).
    schema_part, added_part, rebuilt_part = impact_via_changes
    assert schema_part is impact_via_changes.schema
    assert added_part == impact_via_changes.added
    assert rebuilt_part == impact_via_changes.rebuilt


def test_change_kind_is_string_comparable() -> None:
    assert SchemaExtensionChangeKind.FIELD_ADDED == "field_added"
    assert SchemaExtensionChangeKind.TYPE_REBUILT.value == "type_rebuilt"


def test_mapping_access_and_dict_view() -> None:
    base = build_schema(SIMPLE_SCHEMA_SDL)
    document = parse("extend type Query { newField: String }")
    impact = extend_schema_with_impact(base, document)

    assert impact["schema"] is impact.schema
    assert impact["added"] == impact.added
    assert impact["rebuilt"] == impact.rebuilt
    assert impact["changes"] == impact.changes

    report = impact.to_dict()
    assert set(report) == {"added", "rebuilt"}
    assert any(
        entry["kind"] == "type_rebuilt"
        and entry["name"] == "Query"
        and entry["parent"] is None
        for entry in report["rebuilt"]
    )
    try:
        impact["unknown"]
    except KeyError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected KeyError for unknown report key")


def test_original_schema_remains_usable_after_extensions() -> None:
    resolver_calls: List[str] = []

    def echo_resolver(_obj: Any, _info: Any, msg: str = "") -> str:
        resolver_calls.append(msg)
        return f"echo:{msg}"

    base = GraphQLSchema(
        query=GraphQLObjectType(
            "Query",
            {
                "echo": GraphQLField(
                    GraphQLString,
                    args={"msg": GraphQLArgument(GraphQLString)},
                    resolve=echo_resolver,
                ),
            },
        )
    )
    query = '{ echo(msg: "hello") }'

    before = graphql_sync(base, query)
    assert before == ({"echo": "echo:hello"}, None)
    calls_before = len(resolver_calls)

    extension_a = parse("extend type Query { fieldA: String }")
    extension_b = parse("extend type Query { fieldB: Int }")

    extended_a = extend_schema(base, extension_a)
    extended_b = extend_schema(base, extension_b)

    # The original schema keeps producing the same result and its resolver
    # behaves exactly as before the extensions.
    assert graphql_sync(base, query) == before
    assert graphql_sync(base, query) == before
    assert resolver_calls[calls_before:] == ["hello", "hello"]

    # Neither extension leaked into the original type map.
    assert "fieldA" not in base.get_type("Query").fields  # type: ignore
    assert "fieldB" not in base.get_type("Query").fields  # type: ignore
    assert base.get_type("FieldA") is None
    assert base.get_type("FieldB") is None

    # The two independent extensions are isolated from each other.
    assert "fieldA" in extended_a.get_type("Query").fields  # type: ignore
    assert "fieldB" not in extended_a.get_type("Query").fields  # type: ignore
    assert "fieldB" in extended_b.get_type("Query").fields  # type: ignore
    assert "fieldA" not in extended_b.get_type("Query").fields  # type: ignore

    # Each extended schema executes its own addition with its root value.
    result_a = graphql_sync(
        extended_a, "{ fieldA }", root_value={"fieldA": "A-value"}
    )
    assert result_a == ({"fieldA": "A-value"}, None)
    result_b = graphql_sync(
        extended_b, "{ fieldB }", root_value={"fieldB": 42}
    )
    assert result_b == ({"fieldB": 42}, None)

    # The original still works after all of the above.
    assert graphql_sync(base, query) == before


def test_repeated_impact_extensions_from_same_base_stay_independent() -> None:
    base = build_schema(SIMPLE_SCHEMA_SDL)

    doc_a = parse("extend type Query { onlyA: String }")
    doc_b = parse("extend type Query { onlyB: String }")
    doc_c = parse("extend type Query { onlyC: String }")

    impact_a = extend_schema_with_impact(base, doc_a)
    impact_b = extend_schema_with_impact(base, doc_b)
    impact_c = extend_schema_with_impact(base, doc_c)

    for impact, own, foreign in (
        (impact_a, "onlyA", ("onlyB", "onlyC")),
        (impact_b, "onlyB", ("onlyA", "onlyC")),
        (impact_c, "onlyC", ("onlyA", "onlyB")),
    ):
        query_type = impact.schema.get_type("Query")
        assert query_type is not None
        assert own in query_type.fields
        for other in foreign:
            assert other not in query_type.fields
        # The base schema never gains any of the extension fields.
        assert own not in base.get_type("Query").fields  # type: ignore
        assert other not in base.get_type("Query").fields  # type: ignore

    # Reports are independent snapshots of their own extension.
    a_field_names = {
        change.name
        for change in impact_a.added
        if change.kind is SchemaExtensionChangeKind.FIELD_ADDED
    }
    assert a_field_names == {"onlyA"}
    assert {
        change.name
        for change in impact_b.added
        if change.kind is SchemaExtensionChangeKind.FIELD_ADDED
    } == {"onlyB"}

    # Execution of the original schema is unaffected by the repeated calls.
    result = graphql_sync(base, "{ oldField }")
    assert result.errors is None
    assert result.data == {"oldField": None}


def test_impact_report_does_not_mutate_document_or_schema() -> None:
    base = build_schema(SIMPLE_SCHEMA_SDL)
    document = parse("extend type Query { newField: String }")
    printed_before = print_ast(document)
    schema_printed_before = print_schema(base)

    extend_schema_with_impact(base, document)
    extend_schema_with_impact(base, document)

    assert print_ast(document) == printed_before
    assert print_schema(base) == schema_printed_before
    assert "newField" not in base.get_type("Query").fields  # type: ignore


def test_chained_extension_of_extended_schema_also_isolated() -> None:
    base = build_schema(SIMPLE_SCHEMA_SDL)
    first = extend_schema(base, parse("extend type Query { first: String }"))
    second = extend_schema(first, parse("extend type Query { second: String }"))

    # The first extended schema is not modified by the second extension.
    assert "first" in first.get_type("Query").fields  # type: ignore
    assert "second" not in first.get_type("Query").fields  # type: ignore
    assert "first" in second.get_type("Query").fields  # type: ignore
    assert "second" in second.get_type("Query").fields  # type: ignore

    impact = extend_schema_with_impact(
        first, parse("extend type Query { third: String }")
    )
    assert "third" in impact.schema.get_type("Query").fields  # type: ignore
    assert "third" not in first.get_type("Query").fields  # type: ignore
    assert "Query" in impact.rebuilt_type_names


def test_original_schema_execution_result_is_stable_across_extensions() -> None:
    """Snapshot full execution results of the original schema.

    Multiple independent extensions (and impact reads) must not change the
    result of executing any query against the original schema.
    """
    base = build_schema(
        dedent(
            """
            type Query {
              greeting(name: String): String
              count: Int
            }
            """
        )
    )
    # build_schema gives default resolvers returning None; attach deterministic
    # resolvers by rebuilding the Query type is unnecessary: exercise the
    # default-resolver path with root values instead.
    root_value = {"greeting": "hello-root", "count": 7}
    query = "{ greeting(name: \"x\") count }"

    expected = graphql_sync(base, query, root_value=root_value)
    assert expected.errors is None

    for index in range(3):
        document = parse(
            f"extend type Query {{ extra{index}: String }}"
        )
        impact = extend_schema_with_impact(base, document)
        assert impact.schema is not base
        assert graphql_sync(base, query, root_value=root_value) == expected

    assert graphql_sync(base, query, root_value=root_value) == expected
