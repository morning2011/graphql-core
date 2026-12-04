from typing import Any, Dict, List, Optional

from graphql.execution import execute_sync
from graphql.execution.collect_fields import collect_fields, collect_sub_fields
from graphql.language import parse
from graphql.language.ast import (
    DocumentNode,
    FieldNode,
    FragmentDefinitionNode,
    OperationDefinitionNode,
)
from graphql.type import (
    GraphQLBoolean,
    GraphQLField,
    GraphQLInterfaceType,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
)

Pet = GraphQLInterfaceType(
    "Pet",
    {
        "name": GraphQLField(GraphQLString),
    },
)

Dog = GraphQLObjectType(
    "Dog",
    {
        "name": GraphQLField(GraphQLString),
        "barks": GraphQLField(GraphQLBoolean),
    },
    interfaces=[Pet],
)

Cat = GraphQLObjectType(
    "Cat",
    {
        "name": GraphQLField(GraphQLString),
        "meows": GraphQLField(GraphQLBoolean),
    },
    interfaces=[Pet],
)

Query = GraphQLObjectType(
    "Query",
    {
        "pet": GraphQLField(Pet),
    },
)

schema = GraphQLSchema(query=Query, types=[Dog, Cat])


def get_operation_and_fragments(document: DocumentNode):
    operation: Optional[OperationDefinitionNode] = None
    fragments: Dict[str, FragmentDefinitionNode] = {}
    for definition in document.definitions:
        if isinstance(definition, OperationDefinitionNode):
            operation = definition
        elif isinstance(definition, FragmentDefinitionNode):
            fragments[definition.name.value] = definition
    assert operation is not None
    return operation, fragments


def collect(
    query: str,
    runtime_type: GraphQLObjectType = Dog,
    variable_values: Optional[Dict[str, Any]] = None,
) -> Dict[str, List[FieldNode]]:
    """Collect the fields of the query's operation for the given runtime type."""
    operation, fragments = get_operation_and_fragments(parse(query))
    return collect_fields(
        schema,
        fragments,
        variable_values or {},
        runtime_type,
        operation.selection_set,
    )


def describe_collect_fields():
    def merges_fields_from_named_and_inline_fragments_under_one_response_key():
        fields = collect(
            """
            {
              ...DogFragment
              ... on Dog { name }
            }
            fragment DogFragment on Dog {
              name
            }
            """
        )
        assert list(fields) == ["name"]
        assert len(fields["name"]) == 2

    def preserves_field_order_and_output_key_order_across_fragments():
        fields = collect(
            """
            {
              ... on Dog { barks }
              name
              ...DogFragment
            }
            fragment DogFragment on Dog {
              name
              barks
            }
            """
        )
        # keys appear in order of first occurrence in the document
        assert list(fields) == ["barks", "name"]
        # field nodes of a merged key appear in document order
        assert [node.name.value for node in fields["barks"]] == ["barks", "barks"]
        assert [node.name.value for node in fields["name"]] == ["name", "name"]

    def collects_each_spread_fragment_only_once():
        fields = collect(
            """
            {
              ...DogFragment
              ...DogFragment
              ... on Dog { ...DogFragment }
            }
            fragment DogFragment on Dog {
              name
            }
            """
        )
        assert list(fields) == ["name"]
        assert len(fields["name"]) == 1

    def skips_fields_and_fragments_with_skip_and_include_directives():
        query = """
            query ($skip: Boolean!, $include: Boolean!) {
              a: name @skip(if: $skip)
              ...DogFragment @include(if: $include)
              ... on Dog @skip(if: $skip) { barks }
            }
            fragment DogFragment on Dog {
              name
            }
            """
        fields = collect(query, variable_values={"skip": True, "include": False})
        assert fields == {}

        fields = collect(query, variable_values={"skip": False, "include": True})
        assert list(fields) == ["a", "name", "barks"]
        assert len(fields["a"]) == 1
        assert len(fields["name"]) == 1
        assert len(fields["barks"]) == 1

    def skip_takes_precedence_over_include_on_the_same_node():
        fields = collect(
            """
            query ($flag: Boolean!) {
              name @skip(if: $flag) @include(if: $flag)
            }
            """,
            variable_values={"flag": True},
        )
        assert fields == {}

    def prunes_fragments_whose_type_condition_does_not_match_the_runtime_type():
        query = """
            {
              name
              ...DogFragment
              ...CatFragment
              ... on Dog { barks }
              ... on Cat { meows }
              ... on Pet { name }
            }
            fragment DogFragment on Dog {
              barks
            }
            fragment CatFragment on Cat {
              meows
            }
            """
        dog_fields = collect(query, runtime_type=Dog)
        assert list(dog_fields) == ["name", "barks"]
        # "name" from the operation and from the fragment on the Pet interface
        assert len(dog_fields["name"]) == 2
        assert len(dog_fields["barks"]) == 2

        cat_fields = collect(query, runtime_type=Cat)
        assert list(cat_fields) == ["name", "meows"]
        assert len(cat_fields["name"]) == 2
        assert len(cat_fields["meows"]) == 2

    def combines_skip_include_pruning_with_runtime_type_conditions():
        query = """
            query ($withBarks: Boolean!, $withMeows: Boolean!) {
              ...DogFragment @include(if: $withBarks)
              ...CatFragment @include(if: $withMeows)
            }
            fragment DogFragment on Dog {
              barks
            }
            fragment CatFragment on Cat {
              meows
            }
            """
        # directives include both fragments, but the runtime type prunes one
        fields = collect(
            query,
            runtime_type=Dog,
            variable_values={"withBarks": True, "withMeows": True},
        )
        assert list(fields) == ["barks"]

        fields = collect(
            query,
            runtime_type=Cat,
            variable_values={"withBarks": True, "withMeows": True},
        )
        assert list(fields) == ["meows"]

        # directives prune both fragments regardless of the runtime type
        for runtime_type in (Dog, Cat):
            fields = collect(
                query,
                runtime_type=runtime_type,
                variable_values={"withBarks": False, "withMeows": False},
            )
            assert fields == {}

    def collects_aliased_fields_under_the_alias_as_response_key():
        fields = collect(
            """
            {
              first: name
              ... on Dog { second: name }
              ...DogFragment
            }
            fragment DogFragment on Dog {
              first: name
            }
            """
        )
        # the same field with different aliases lands in different entries,
        # while the same alias from a named and an inline fragment is merged
        assert list(fields) == ["first", "second"]
        assert len(fields["first"]) == 2
        assert len(fields["second"]) == 1
        assert all(node.alias for nodes in fields.values() for node in nodes)

    def describe_collect_sub_fields():
        def merges_sub_fields_of_fields_collected_from_several_fragments():
            operation, fragments = get_operation_and_fragments(
                parse(
                    """
                    {
                      ... on Dog { pet { name } }
                      ...DogFragment
                    }
                    fragment DogFragment on Dog {
                      pet { barks }
                    }
                    """
                )
            )
            field_nodes = collect_fields(
                schema, fragments, {}, Dog, operation.selection_set
            )["pet"]
            sub_fields = collect_sub_fields(schema, fragments, {}, Dog, field_nodes)
            assert list(sub_fields) == ["name", "barks"]
            assert len(sub_fields["name"]) == 1
            assert len(sub_fields["barks"]) == 1


class CallCounter:
    """Records how often each field resolver has been called."""

    def __init__(self) -> None:
        self.calls: Dict[str, int] = {}

    def resolver(self, field_name: str, value: Any = None):
        def resolve(_root, _info):
            self.calls[field_name] = self.calls.get(field_name, 0) + 1
            return field_name if value is None else value

        return resolve


def build_counting_schema(counter: CallCounter) -> GraphQLSchema:
    dog = GraphQLObjectType(
        "Dog",
        {
            "name": GraphQLField(GraphQLString, resolve=counter.resolver("name")),
            "barks": GraphQLField(
                GraphQLBoolean, resolve=counter.resolver("barks", True)
            ),
        },
    )
    query = GraphQLObjectType(
        "Query", {"dog": GraphQLField(dog, resolve=lambda *_: object())}
    )
    return GraphQLSchema(query=query)


def execute_counting(
    test_schema: GraphQLSchema, query: str, variable_values: Dict[str, Any] = None
):
    return execute_sync(test_schema, parse(query), variable_values=variable_values)


def describe_execute_merges_fields_from_fragments():
    def resolves_a_field_only_once_when_spread_and_inline_fragments_merge():
        counter = CallCounter()
        test_schema = build_counting_schema(counter)
        result = execute_counting(
            test_schema,
            """
            {
              dog {
                ...DogFragment
                ... on Dog { name }
              }
            }
            fragment DogFragment on Dog {
              name
            }
            """,
        )
        assert result == ({"dog": {"name": "name"}}, None)
        # the merged field must be resolved exactly once
        assert counter.calls == {"name": 1}

    def resolves_each_alias_once_and_does_not_let_duplicates_overwrite():
        counter = CallCounter()
        test_schema = build_counting_schema(counter)
        result = execute_counting(
            test_schema,
            """
            {
              dog {
                first: name
                ... on Dog { second: name }
                ...DogFragment
              }
            }
            fragment DogFragment on Dog {
              first: name
            }
            """,
        )
        assert result == ({"dog": {"first": "name", "second": "name"}}, None)
        # each response key is resolved exactly once, no alias is overwritten
        assert counter.calls == {"name": 2}
        assert list(result.data["dog"]) == ["first", "second"]

    def keeps_output_key_order_when_directives_prune_fields():
        counter = CallCounter()
        test_schema = build_counting_schema(counter)
        query = """
            query ($skipName: Boolean!) {
              dog {
                ... on Dog @skip(if: $skipName) { name }
                barks
                ...DogFragment
              }
            }
            fragment DogFragment on Dog {
              name
            }
            """
        result = execute_counting(test_schema, query, {"skipName": True})
        assert result == ({"dog": {"barks": True, "name": "name"}}, None)
        assert list(result.data["dog"]) == ["barks", "name"]
        assert counter.calls == {"barks": 1, "name": 1}

        counter = CallCounter()
        test_schema = build_counting_schema(counter)
        result = execute_counting(test_schema, query, {"skipName": False})
        assert result == ({"dog": {"name": "name", "barks": True}}, None)
        assert list(result.data["dog"]) == ["name", "barks"]
        assert counter.calls == {"name": 1, "barks": 1}
