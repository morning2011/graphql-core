from collections import defaultdict
from enum import Enum
from typing import (
    Any,
    Callable,
    Collection,
    DefaultDict,
    Dict,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Tuple,
    Union,
    cast,
)

from ..language import (
    DirectiveDefinitionNode,
    DirectiveLocation,
    DocumentNode,
    EnumTypeDefinitionNode,
    EnumTypeExtensionNode,
    EnumValueDefinitionNode,
    FieldDefinitionNode,
    InputObjectTypeDefinitionNode,
    InputObjectTypeExtensionNode,
    InputValueDefinitionNode,
    InterfaceTypeDefinitionNode,
    InterfaceTypeExtensionNode,
    ListTypeNode,
    NamedTypeNode,
    NonNullTypeNode,
    ObjectTypeDefinitionNode,
    ObjectTypeExtensionNode,
    OperationType,
    ScalarTypeDefinitionNode,
    ScalarTypeExtensionNode,
    SchemaExtensionNode,
    SchemaDefinitionNode,
    TypeDefinitionNode,
    TypeExtensionNode,
    TypeNode,
    UnionTypeDefinitionNode,
    UnionTypeExtensionNode,
)
from ..pyutils import inspect, merge_kwargs
from ..type import (
    GraphQLArgument,
    GraphQLArgumentMap,
    GraphQLDeprecatedDirective,
    GraphQLDirective,
    GraphQLEnumType,
    GraphQLEnumValue,
    GraphQLEnumValueMap,
    GraphQLField,
    GraphQLFieldMap,
    GraphQLInputField,
    GraphQLInputObjectType,
    GraphQLInputType,
    GraphQLInputFieldMap,
    GraphQLInterfaceType,
    GraphQLList,
    GraphQLNamedType,
    GraphQLNonNull,
    GraphQLNullableType,
    GraphQLObjectType,
    GraphQLOutputType,
    GraphQLScalarType,
    GraphQLSchema,
    GraphQLSchemaKwargs,
    GraphQLSpecifiedByDirective,
    GraphQLType,
    GraphQLUnionType,
    assert_schema,
    is_enum_type,
    is_input_object_type,
    is_interface_type,
    is_list_type,
    is_non_null_type,
    is_object_type,
    is_scalar_type,
    is_union_type,
    is_introspection_type,
    is_specified_scalar_type,
    introspection_types,
    specified_scalar_types,
)
from .value_from_ast import value_from_ast

__all__ = [
    "SchemaExtensionChange",
    "SchemaExtensionChangeKind",
    "SchemaExtensionChanges",
    "SchemaExtensionImpact",
    "SchemaExtensionReport",
    "analyze_schema_extension",
    "extend_schema",
    "extend_schema_and_report",
    "extend_schema_impl",
    "extend_schema_with_changes",
    "extend_schema_with_impact",
    "extend_schema_with_report",
    "extend_schema_with_diff",
    "get_schema_extension_impact",
]


def extend_schema(
    schema: GraphQLSchema,
    document_ast: DocumentNode,
    assume_valid: bool = False,
    assume_valid_sdl: bool = False,
) -> GraphQLSchema:
    """Extend the schema with extensions from a given document.

    Produces a new schema given an existing schema and a document which may contain
    GraphQL type extensions and definitions. The original schema will remain unaltered.

    Because a schema represents a graph of references, a schema cannot be extended
    without effectively making an entire copy. We do not know until it's too late if
    subgraphs remain unchanged.

    This algorithm copies the provided schema, applying extensions while producing the
    copy. The original schema remains unaltered.

    When extending a schema with a known valid extension, it might be safe to assume the
    schema is valid. Set ``assume_valid`` to ``True`` to assume the produced schema is
    valid. Set ``assume_valid_sdl`` to ``True`` to assume it is already a valid SDL
    document.
    """
    assert_schema(schema)

    if not isinstance(document_ast, DocumentNode):
        raise TypeError("Must provide valid Document AST.")

    if not (assume_valid or assume_valid_sdl):
        from ..validation.validate import assert_valid_sdl_extension

        assert_valid_sdl_extension(document_ast, schema)

    schema_kwargs = schema.to_kwargs()
    extended_kwargs = extend_schema_impl(schema_kwargs, document_ast, assume_valid)
    return (
        schema if schema_kwargs is extended_kwargs else GraphQLSchema(**extended_kwargs)
    )


def extend_schema_impl(
    schema_kwargs: GraphQLSchemaKwargs,
    document_ast: DocumentNode,
    assume_valid: bool = False,
) -> GraphQLSchemaKwargs:
    """Extend the given schema arguments with extensions from a given document.

    For internal use only.
    """
    # Note: schema_kwargs should become a TypedDict once we require Python 3.8

    # Collect the type definitions and extensions found in the document.
    type_defs: List[TypeDefinitionNode] = []
    type_extensions_map: DefaultDict[str, Any] = defaultdict(list)

    # New directives and types are separate because a directives and types can have the
    # same name. For example, a type named "skip".
    directive_defs: List[DirectiveDefinitionNode] = []

    schema_def: Optional[SchemaDefinitionNode] = None
    # Schema extensions are collected which may add additional operation types.
    schema_extensions: List[SchemaExtensionNode] = []

    for def_ in document_ast.definitions:
        if isinstance(def_, SchemaDefinitionNode):
            schema_def = def_
        elif isinstance(def_, SchemaExtensionNode):
            schema_extensions.append(def_)
        elif isinstance(def_, TypeDefinitionNode):
            type_defs.append(def_)
        elif isinstance(def_, TypeExtensionNode):
            extended_type_name = def_.name.value
            type_extensions_map[extended_type_name].append(def_)
        elif isinstance(def_, DirectiveDefinitionNode):
            directive_defs.append(def_)

    # If this document contains no new types, extensions, or directives then return the
    # same unmodified GraphQLSchema instance.
    if (
        not type_extensions_map
        and not type_defs
        and not directive_defs
        and not schema_extensions
        and not schema_def
    ):
        return schema_kwargs

    # Below are functions used for producing this schema that have closed over this
    # scope and have access to the schema, cache, and newly defined types.

    # noinspection PyTypeChecker,PyUnresolvedReferences
    def replace_type(type_: GraphQLType) -> GraphQLType:
        if is_list_type(type_):
            return GraphQLList(replace_type(type_.of_type))  # type: ignore
        if is_non_null_type(type_):
            return GraphQLNonNull(replace_type(type_.of_type))  # type: ignore
        return replace_named_type(type_)  # type: ignore

    def replace_named_type(type_: GraphQLNamedType) -> GraphQLNamedType:
        # Note: While this could make early assertions to get the correctly
        # typed values below, that would throw immediately while type system
        # validation with validate_schema() will produce more actionable results.
        return type_map[type_.name]

    # noinspection PyShadowingNames
    def replace_directive(directive: GraphQLDirective) -> GraphQLDirective:
        kwargs = directive.to_kwargs()
        return GraphQLDirective(
            **merge_kwargs(
                kwargs,
                args={name: extend_arg(arg) for name, arg in kwargs["args"].items()},
            )
        )

    def extend_named_type(type_: GraphQLNamedType) -> GraphQLNamedType:
        if is_introspection_type(type_) or is_specified_scalar_type(type_):
            # Builtin types are not extended.
            return type_
        if is_scalar_type(type_):
            type_ = cast(GraphQLScalarType, type_)
            return extend_scalar_type(type_)
        if is_object_type(type_):
            type_ = cast(GraphQLObjectType, type_)
            return extend_object_type(type_)
        if is_interface_type(type_):
            type_ = cast(GraphQLInterfaceType, type_)
            return extend_interface_type(type_)
        if is_union_type(type_):
            type_ = cast(GraphQLUnionType, type_)
            return extend_union_type(type_)
        if is_enum_type(type_):
            type_ = cast(GraphQLEnumType, type_)
            return extend_enum_type(type_)
        if is_input_object_type(type_):
            type_ = cast(GraphQLInputObjectType, type_)
            return extend_input_object_type(type_)

        # Not reachable. All possible types have been considered.
        raise TypeError(f"Unexpected type: {inspect(type_)}.")  # pragma: no cover

    # noinspection PyShadowingNames
    def extend_input_object_type(
        type_: GraphQLInputObjectType,
    ) -> GraphQLInputObjectType:
        kwargs = type_.to_kwargs()
        extensions = tuple(type_extensions_map[kwargs["name"]])

        return GraphQLInputObjectType(
            **merge_kwargs(
                kwargs,
                fields=lambda: {
                    **{
                        name: GraphQLInputField(
                            **merge_kwargs(
                                field.to_kwargs(),
                                type_=replace_type(field.type),
                            )
                        )
                        for name, field in kwargs["fields"].items()
                    },
                    **build_input_field_map(extensions),
                },
                extension_ast_nodes=kwargs["extension_ast_nodes"] + extensions,
            )
        )

    def extend_enum_type(type_: GraphQLEnumType) -> GraphQLEnumType:
        kwargs = type_.to_kwargs()
        extensions = tuple(type_extensions_map[kwargs["name"]])

        return GraphQLEnumType(
            **merge_kwargs(
                kwargs,
                values={**kwargs["values"], **build_enum_value_map(extensions)},
                extension_ast_nodes=kwargs["extension_ast_nodes"] + extensions,
            )
        )

    def extend_scalar_type(type_: GraphQLScalarType) -> GraphQLScalarType:
        kwargs = type_.to_kwargs()
        extensions = tuple(type_extensions_map[kwargs["name"]])

        specified_by_url = kwargs["specified_by_url"]
        for extension_node in extensions:
            specified_by_url = get_specified_by_url(extension_node) or specified_by_url

        return GraphQLScalarType(
            **merge_kwargs(
                kwargs,
                specified_by_url=specified_by_url,
                extension_ast_nodes=kwargs["extension_ast_nodes"] + extensions,
            )
        )

    # noinspection PyShadowingNames
    def extend_object_type(type_: GraphQLObjectType) -> GraphQLObjectType:
        kwargs = type_.to_kwargs()
        extensions = tuple(type_extensions_map[kwargs["name"]])

        return GraphQLObjectType(
            **merge_kwargs(
                kwargs,
                interfaces=lambda: [
                    cast(GraphQLInterfaceType, replace_named_type(interface))
                    for interface in kwargs["interfaces"]
                ]
                + build_interfaces(extensions),
                fields=lambda: {
                    **{
                        name: extend_field(field)
                        for name, field in kwargs["fields"].items()
                    },
                    **build_field_map(extensions),
                },
                extension_ast_nodes=kwargs["extension_ast_nodes"] + extensions,
            )
        )

    # noinspection PyShadowingNames
    def extend_interface_type(type_: GraphQLInterfaceType) -> GraphQLInterfaceType:
        kwargs = type_.to_kwargs()
        extensions = tuple(type_extensions_map[kwargs["name"]])

        return GraphQLInterfaceType(
            **merge_kwargs(
                kwargs,
                interfaces=lambda: [
                    cast(GraphQLInterfaceType, replace_named_type(interface))
                    for interface in kwargs["interfaces"]
                ]
                + build_interfaces(extensions),
                fields=lambda: {
                    **{
                        name: extend_field(field)
                        for name, field in kwargs["fields"].items()
                    },
                    **build_field_map(extensions),
                },
                extension_ast_nodes=kwargs["extension_ast_nodes"] + extensions,
            )
        )

    def extend_union_type(type_: GraphQLUnionType) -> GraphQLUnionType:
        kwargs = type_.to_kwargs()
        extensions = tuple(type_extensions_map[kwargs["name"]])

        return GraphQLUnionType(
            **merge_kwargs(
                kwargs,
                types=lambda: [
                    cast(GraphQLObjectType, replace_named_type(member_type))
                    for member_type in kwargs["types"]
                ]
                + build_union_types(extensions),
                extension_ast_nodes=kwargs["extension_ast_nodes"] + extensions,
            )
        )

    # noinspection PyShadowingNames
    def extend_field(field: GraphQLField) -> GraphQLField:
        return GraphQLField(
            **merge_kwargs(
                field.to_kwargs(),
                type_=replace_type(field.type),
                args={name: extend_arg(arg) for name, arg in field.args.items()},
            )
        )

    def extend_arg(arg: GraphQLArgument) -> GraphQLArgument:
        return GraphQLArgument(
            **merge_kwargs(
                arg.to_kwargs(),
                type_=replace_type(arg.type),
            )
        )

    # noinspection PyShadowingNames
    def get_operation_types(
        nodes: Collection[Union[SchemaDefinitionNode, SchemaExtensionNode]]
    ) -> Dict[OperationType, GraphQLNamedType]:
        # Note: While this could make early assertions to get the correctly
        # typed values below, that would throw immediately while type system
        # validation with validate_schema() will produce more actionable results.
        return {
            operation_type.operation: get_named_type(operation_type.type)
            for node in nodes
            for operation_type in node.operation_types or []
        }

    # noinspection PyShadowingNames
    def get_named_type(node: NamedTypeNode) -> GraphQLNamedType:
        name = node.name.value
        type_ = std_type_map.get(name) or type_map.get(name)

        if not type_:
            raise TypeError(f"Unknown type: '{name}'.")
        return type_

    def get_wrapped_type(node: TypeNode) -> GraphQLType:
        if isinstance(node, ListTypeNode):
            return GraphQLList(get_wrapped_type(node.type))
        if isinstance(node, NonNullTypeNode):
            return GraphQLNonNull(
                cast(GraphQLNullableType, get_wrapped_type(node.type))
            )
        return get_named_type(cast(NamedTypeNode, node))

    def build_directive(node: DirectiveDefinitionNode) -> GraphQLDirective:
        locations = [DirectiveLocation[node.value] for node in node.locations]

        return GraphQLDirective(
            name=node.name.value,
            description=node.description.value if node.description else None,
            locations=locations,
            is_repeatable=node.repeatable,
            args=build_argument_map(node.arguments),
            ast_node=node,
        )

    def build_field_map(
        nodes: Collection[
            Union[
                InterfaceTypeDefinitionNode,
                InterfaceTypeExtensionNode,
                ObjectTypeDefinitionNode,
                ObjectTypeExtensionNode,
            ]
        ],
    ) -> GraphQLFieldMap:
        field_map: GraphQLFieldMap = {}
        for node in nodes:
            for field in node.fields or []:
                # Note: While this could make assertions to get the correctly typed
                # value, that would throw immediately while type system validation
                # with validate_schema() will produce more actionable results.
                field_map[field.name.value] = GraphQLField(
                    type_=cast(GraphQLOutputType, get_wrapped_type(field.type)),
                    description=field.description.value if field.description else None,
                    args=build_argument_map(field.arguments),
                    deprecation_reason=get_deprecation_reason(field),
                    ast_node=field,
                )
        return field_map

    def build_argument_map(
        args: Optional[Collection[InputValueDefinitionNode]],
    ) -> GraphQLArgumentMap:
        arg_map: GraphQLArgumentMap = {}
        for arg in args or []:
            # Note: While this could make assertions to get the correctly typed
            # value, that would throw immediately while type system validation
            # with validate_schema() will produce more actionable results.
            type_ = cast(GraphQLInputType, get_wrapped_type(arg.type))
            arg_map[arg.name.value] = GraphQLArgument(
                type_=type_,
                description=arg.description.value if arg.description else None,
                default_value=value_from_ast(arg.default_value, type_),
                deprecation_reason=get_deprecation_reason(arg),
                ast_node=arg,
            )
        return arg_map

    def build_input_field_map(
        nodes: Collection[
            Union[InputObjectTypeDefinitionNode, InputObjectTypeExtensionNode]
        ],
    ) -> GraphQLInputFieldMap:
        input_field_map: GraphQLInputFieldMap = {}
        for node in nodes:
            for field in node.fields or []:
                # Note: While this could make assertions to get the correctly typed
                # value, that would throw immediately while type system validation
                # with validate_schema() will produce more actionable results.
                type_ = cast(GraphQLInputType, get_wrapped_type(field.type))
                input_field_map[field.name.value] = GraphQLInputField(
                    type_=type_,
                    description=field.description.value if field.description else None,
                    default_value=value_from_ast(field.default_value, type_),
                    deprecation_reason=get_deprecation_reason(field),
                    ast_node=field,
                )
        return input_field_map

    def build_enum_value_map(
        nodes: Collection[Union[EnumTypeDefinitionNode, EnumTypeExtensionNode]]
    ) -> GraphQLEnumValueMap:
        enum_value_map: GraphQLEnumValueMap = {}
        for node in nodes:
            for value in node.values or []:
                # Note: While this could make assertions to get the correctly typed
                # value, that would throw immediately while type system validation
                # with validate_schema() will produce more actionable results.
                value_name = value.name.value
                enum_value_map[value_name] = GraphQLEnumValue(
                    value=value_name,
                    description=value.description.value if value.description else None,
                    deprecation_reason=get_deprecation_reason(value),
                    ast_node=value,
                )
        return enum_value_map

    def build_interfaces(
        nodes: Collection[
            Union[
                InterfaceTypeDefinitionNode,
                InterfaceTypeExtensionNode,
                ObjectTypeDefinitionNode,
                ObjectTypeExtensionNode,
            ]
        ],
    ) -> List[GraphQLInterfaceType]:
        interfaces: List[GraphQLInterfaceType] = []
        for node in nodes:
            for type_ in node.interfaces or []:
                # Note: While this could make assertions to get the correctly typed
                # value, that would throw immediately while type system validation
                # with validate_schema() will produce more actionable results.
                interfaces.append(cast(GraphQLInterfaceType, get_named_type(type_)))
        return interfaces

    def build_union_types(
        nodes: Collection[Union[UnionTypeDefinitionNode, UnionTypeExtensionNode]],
    ) -> List[GraphQLObjectType]:
        types: List[GraphQLObjectType] = []
        for node in nodes:
            for type_ in node.types or []:
                # Note: While this could make assertions to get the correctly typed
                # value, that would throw immediately while type system validation
                # with validate_schema() will produce more actionable results.
                types.append(cast(GraphQLObjectType, get_named_type(type_)))
        return types

    def build_object_type(ast_node: ObjectTypeDefinitionNode) -> GraphQLObjectType:
        extension_nodes = type_extensions_map[ast_node.name.value]
        all_nodes: List[Union[ObjectTypeDefinitionNode, ObjectTypeExtensionNode]] = [
            ast_node,
            *extension_nodes,
        ]
        return GraphQLObjectType(
            name=ast_node.name.value,
            description=ast_node.description.value if ast_node.description else None,
            interfaces=lambda: build_interfaces(all_nodes),
            fields=lambda: build_field_map(all_nodes),
            ast_node=ast_node,
            extension_ast_nodes=extension_nodes,
        )

    def build_interface_type(
        ast_node: InterfaceTypeDefinitionNode,
    ) -> GraphQLInterfaceType:
        extension_nodes = type_extensions_map[ast_node.name.value]
        all_nodes: List[
            Union[InterfaceTypeDefinitionNode, InterfaceTypeExtensionNode]
        ] = [ast_node, *extension_nodes]
        return GraphQLInterfaceType(
            name=ast_node.name.value,
            description=ast_node.description.value if ast_node.description else None,
            interfaces=lambda: build_interfaces(all_nodes),
            fields=lambda: build_field_map(all_nodes),
            ast_node=ast_node,
            extension_ast_nodes=extension_nodes,
        )

    def build_enum_type(ast_node: EnumTypeDefinitionNode) -> GraphQLEnumType:
        extension_nodes = type_extensions_map[ast_node.name.value]
        all_nodes: List[Union[EnumTypeDefinitionNode, EnumTypeExtensionNode]] = [
            ast_node,
            *extension_nodes,
        ]
        return GraphQLEnumType(
            name=ast_node.name.value,
            description=ast_node.description.value if ast_node.description else None,
            values=build_enum_value_map(all_nodes),
            ast_node=ast_node,
            extension_ast_nodes=extension_nodes,
        )

    def build_union_type(ast_node: UnionTypeDefinitionNode) -> GraphQLUnionType:
        extension_nodes = type_extensions_map[ast_node.name.value]
        all_nodes: List[Union[UnionTypeDefinitionNode, UnionTypeExtensionNode]] = [
            ast_node,
            *extension_nodes,
        ]
        return GraphQLUnionType(
            name=ast_node.name.value,
            description=ast_node.description.value if ast_node.description else None,
            types=lambda: build_union_types(all_nodes),
            ast_node=ast_node,
            extension_ast_nodes=extension_nodes,
        )

    def build_scalar_type(ast_node: ScalarTypeDefinitionNode) -> GraphQLScalarType:
        extension_nodes = type_extensions_map[ast_node.name.value]
        return GraphQLScalarType(
            name=ast_node.name.value,
            description=ast_node.description.value if ast_node.description else None,
            specified_by_url=get_specified_by_url(ast_node),
            ast_node=ast_node,
            extension_ast_nodes=extension_nodes,
        )

    def build_input_object_type(
        ast_node: InputObjectTypeDefinitionNode,
    ) -> GraphQLInputObjectType:
        extension_nodes = type_extensions_map[ast_node.name.value]
        all_nodes: List[
            Union[InputObjectTypeDefinitionNode, InputObjectTypeExtensionNode]
        ] = [ast_node, *extension_nodes]
        return GraphQLInputObjectType(
            name=ast_node.name.value,
            description=ast_node.description.value if ast_node.description else None,
            fields=lambda: build_input_field_map(all_nodes),
            ast_node=ast_node,
            extension_ast_nodes=extension_nodes,
        )

    build_type_for_kind = cast(
        Dict[str, Callable[[TypeDefinitionNode], GraphQLNamedType]],
        {
            "object_type_definition": build_object_type,
            "interface_type_definition": build_interface_type,
            "enum_type_definition": build_enum_type,
            "union_type_definition": build_union_type,
            "scalar_type_definition": build_scalar_type,
            "input_object_type_definition": build_input_object_type,
        },
    )

    def build_type(ast_node: TypeDefinitionNode) -> GraphQLNamedType:
        try:
            # object_type_definition_node is built with _build_object_type etc.
            build_function = build_type_for_kind[ast_node.kind]
        except KeyError:  # pragma: no cover
            # Not reachable. All possible type definition nodes have been considered.
            raise TypeError(  # pragma: no cover
                f"Unexpected type definition node: {inspect(ast_node)}."
            )
        else:
            return build_function(ast_node)

    type_map: Dict[str, GraphQLNamedType] = {}
    for existing_type in schema_kwargs["types"] or ():
        type_map[existing_type.name] = extend_named_type(existing_type)
    for type_node in type_defs:
        name = type_node.name.value
        type_map[name] = std_type_map.get(name) or build_type(type_node)

    # Get the extended root operation types.
    operation_types: Dict[OperationType, GraphQLNamedType] = {}
    for operation_type in OperationType:
        original_type = schema_kwargs[operation_type.value]
        if original_type:
            operation_types[operation_type] = replace_named_type(original_type)
    # Then, incorporate schema definition and all schema extensions.
    if schema_def:
        operation_types.update(get_operation_types([schema_def]))
    if schema_extensions:
        operation_types.update(get_operation_types(schema_extensions))

    # Then produce and return the kwargs for a Schema with these types.
    get_operation = operation_types.get
    return GraphQLSchemaKwargs(
        query=get_operation(OperationType.QUERY),  # type: ignore
        mutation=get_operation(OperationType.MUTATION),  # type: ignore
        subscription=get_operation(OperationType.SUBSCRIPTION),  # type: ignore
        types=tuple(type_map.values()),
        directives=tuple(
            replace_directive(directive) for directive in schema_kwargs["directives"]
        )
        + tuple(build_directive(directive) for directive in directive_defs),
        description=(
            schema_def.description.value
            if schema_def and schema_def.description
            else None
        ),
        extensions={},
        ast_node=schema_def or schema_kwargs["ast_node"],
        extension_ast_nodes=schema_kwargs["extension_ast_nodes"]
        + tuple(schema_extensions),
        assume_valid=assume_valid,
    )


std_type_map: Mapping[str, Union[GraphQLNamedType, GraphQLObjectType]] = {
    **specified_scalar_types,
    **introspection_types,
}


def get_deprecation_reason(
    node: Union[EnumValueDefinitionNode, FieldDefinitionNode, InputValueDefinitionNode]
) -> Optional[str]:
    """Given a field or enum value node, get deprecation reason as string."""
    from ..execution import get_directive_values

    deprecated = get_directive_values(GraphQLDeprecatedDirective, node)
    return deprecated["reason"] if deprecated else None


def get_specified_by_url(
    node: Union[ScalarTypeDefinitionNode, ScalarTypeExtensionNode]
) -> Optional[str]:
    """Given a scalar node, return the string value for the specifiedByURL."""
    from ..execution import get_directive_values

    specified_by_url = get_directive_values(GraphQLSpecifiedByDirective, node)
    return specified_by_url["url"] if specified_by_url else None


# ---------------------------------------------------------------------------
# Extension impact reporting
# ---------------------------------------------------------------------------
#
# ``extend_schema`` always builds an isolated copy of the schema: the original
# schema and every object reachable from it are never mutated, while the
# extended schema contains freshly built objects for all affected (and, due to
# the graph of references, all user-defined) types and directives.  The code
# below reads that build result and reports which elements the extension
# newly introduced and which existing elements were rebuilt as copies.


class SchemaExtensionChangeKind(str, Enum):
    """Kind of a single element affected by a schema extension.

    The enum members are string-valued, so they compare equal to their string
    value (for example ``kind == "field_added"``).
    """

    TYPE_ADDED = "type_added"
    DIRECTIVE_ADDED = "directive_added"
    FIELD_ADDED = "field_added"
    INPUT_FIELD_ADDED = "input_field_added"
    ENUM_VALUE_ADDED = "enum_value_added"
    INTERFACE_ADDED = "interface_added"
    UNION_MEMBER_ADDED = "union_member_added"
    SCHEMA_OPERATION_ADDED = "schema_operation_added"
    TYPE_REBUILT = "type_rebuilt"
    DIRECTIVE_REBUILT = "directive_rebuilt"
    SCHEMA_REBUILT = "schema_rebuilt"


_ADDED_CHANGE_KINDS = frozenset(
    {
        SchemaExtensionChangeKind.TYPE_ADDED,
        SchemaExtensionChangeKind.DIRECTIVE_ADDED,
        SchemaExtensionChangeKind.FIELD_ADDED,
        SchemaExtensionChangeKind.INPUT_FIELD_ADDED,
        SchemaExtensionChangeKind.ENUM_VALUE_ADDED,
        SchemaExtensionChangeKind.INTERFACE_ADDED,
        SchemaExtensionChangeKind.UNION_MEMBER_ADDED,
        SchemaExtensionChangeKind.SCHEMA_OPERATION_ADDED,
    }
)

_MEMBER_CHANGE_KINDS = frozenset(
    {
        SchemaExtensionChangeKind.FIELD_ADDED,
        SchemaExtensionChangeKind.INPUT_FIELD_ADDED,
        SchemaExtensionChangeKind.ENUM_VALUE_ADDED,
        SchemaExtensionChangeKind.INTERFACE_ADDED,
        SchemaExtensionChangeKind.UNION_MEMBER_ADDED,
    }
)

_REBUILT_CHANGE_KINDS = frozenset(
    {
        SchemaExtensionChangeKind.TYPE_REBUILT,
        SchemaExtensionChangeKind.DIRECTIVE_REBUILT,
        SchemaExtensionChangeKind.SCHEMA_REBUILT,
    }
)


class SchemaExtensionChange(NamedTuple):
    """One element that an extension adds or rebuilds.

    Attributes:
        kind: The kind of change, as a
            :class:`SchemaExtensionChangeKind` member.
        name: The name of the affected element.  For member changes this is
            the field/value/interface/member name; for type and directive
            changes it is the type or directive name; for schema changes it
            is the operation name (``"query"``, ``"mutation"``, ...) or
            ``"schema"``.
        parent: The name of the owning type for member changes, otherwise
            ``None``.
        element: The corresponding GraphQL object found in the extended
            schema (a :class:`GraphQLNamedType`, :class:`GraphQLDirective`,
            :class:`GraphQLField`, ... or the extended schema itself).
    """

    kind: SchemaExtensionChangeKind
    name: str
    parent: Optional[str]
    element: Any


class SchemaExtensionImpact:
    """The impact of extending a schema, ready for callers to read.

    Returned by :func:`extend_schema_with_impact` and
    :func:`extend_schema_and_report`.  The extended, isolated schema is
    available as :attr:`schema`; :attr:`added` lists the results newly
    introduced by the extension document and :attr:`rebuilt` lists the
    existing results that were reconstructed as fresh objects in the extended
    schema.

    The original schema passed to the extension is never modified, so callers
    can keep using it while working with the reported extended schema.
    """

    __slots__ = ("schema", "changes")

    schema: GraphQLSchema
    changes: Tuple[SchemaExtensionChange, ...]

    def __init__(
        self,
        schema: GraphQLSchema,
        changes: Collection[SchemaExtensionChange],
    ) -> None:
        self.schema = schema
        self.changes = tuple(changes)

    @property
    def added(self) -> Tuple[SchemaExtensionChange, ...]:
        """All change records describing results newly added by the extension."""
        return tuple(
            change for change in self.changes if change.kind in _ADDED_CHANGE_KINDS
        )

    @property
    def rebuilt(self) -> Tuple[SchemaExtensionChange, ...]:
        """All change records describing existing results rebuilt as copies."""
        return tuple(
            change for change in self.changes if change.kind in _REBUILT_CHANGE_KINDS
        )

    @property
    def added_types(self) -> Tuple[GraphQLNamedType, ...]:
        """The newly defined named types, in document order."""
        return tuple(
            cast(GraphQLNamedType, change.element)
            for change in self.added
            if change.kind is SchemaExtensionChangeKind.TYPE_ADDED
        )

    @property
    def added_directives(self) -> Tuple[GraphQLDirective, ...]:
        """The newly defined directives, in document order."""
        return tuple(
            cast(GraphQLDirective, change.element)
            for change in self.added
            if change.kind is SchemaExtensionChangeKind.DIRECTIVE_ADDED
        )

    @property
    def added_members(self) -> Tuple[SchemaExtensionChange, ...]:
        """Records for newly added fields, input fields, enum values,
        implemented interfaces and union members."""
        return tuple(
            change for change in self.added if change.kind in _MEMBER_CHANGE_KINDS
        )

    @property
    def rebuilt_types(self) -> Tuple[GraphQLNamedType, ...]:
        """The original user-defined types that have fresh copies in the
        extended schema (including types the extension directly targets and
        types whose references had to be remapped)."""
        return tuple(
            cast(GraphQLNamedType, change.element)
            for change in self.rebuilt
            if change.kind is SchemaExtensionChangeKind.TYPE_REBUILT
        )

    @property
    def rebuilt_directives(self) -> Tuple[GraphQLDirective, ...]:
        """The original directives that have fresh copies in the extended
        schema."""
        return tuple(
            cast(GraphQLDirective, change.element)
            for change in self.rebuilt
            if change.kind is SchemaExtensionChangeKind.DIRECTIVE_REBUILT
        )

    @property
    def rebuilt_schema(self) -> bool:
        """Whether the schema-level definition/operation mapping was rebuilt."""
        return any(
            change.kind is SchemaExtensionChangeKind.SCHEMA_REBUILT
            for change in self.rebuilt
        )

    @property
    def added_type_names(self) -> Tuple[str, ...]:
        """Names of :attr:`added_types`."""
        return tuple(type_.name for type_ in self.added_types)

    @property
    def rebuilt_type_names(self) -> Tuple[str, ...]:
        """Names of :attr:`rebuilt_types`."""
        return tuple(type_.name for type_ in self.rebuilt_types)

    # Readable aliases matching the "new results / rebuilt results" wording.
    @property
    def new_results(self) -> Tuple[SchemaExtensionChange, ...]:
        """Alias for :attr:`added`."""
        return self.added

    @property
    def rebuilt_results(self) -> Tuple[SchemaExtensionChange, ...]:
        """Alias for :attr:`rebuilt`."""
        return self.rebuilt

    @property
    def additions(self) -> Tuple[SchemaExtensionChange, ...]:
        """Alias for :attr:`added`."""
        return self.added

    @property
    def rebuilds(self) -> Tuple[SchemaExtensionChange, ...]:
        """Alias for :attr:`rebuilt`."""
        return self.rebuilt

    def changes_of_kind(
        self, kind: SchemaExtensionChangeKind
    ) -> Tuple[SchemaExtensionChange, ...]:
        """Return all change records of the given kind."""
        return tuple(change for change in self.changes if change.kind is kind)

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-friendly description of the extension impact.

        The GraphQL objects themselves are not JSON serializable, so only the
        kind, name and parent of each change are included.
        """

        def change_dict(change: SchemaExtensionChange) -> Dict[str, Optional[str]]:
            return {
                "kind": change.kind.value,
                "name": change.name,
                "parent": change.parent,
            }

        return {
            "added": [change_dict(change) for change in self.added],
            "rebuilt": [change_dict(change) for change in self.rebuilt],
        }

    def __getitem__(self, key: str) -> Any:
        """Allow mapping-style access to ``schema``, ``changes``, ``added``
        and ``rebuilt``."""
        if key == "schema":
            return self.schema
        if key == "changes":
            return self.changes
        if key == "added":
            return self.added
        if key == "rebuilt":
            return self.rebuilt
        raise KeyError(key)

    def __iter__(self) -> Iterator[Any]:
        """Allow ``schema, added, rebuilt = impact`` unpacking."""
        yield self.schema
        yield self.added
        yield self.rebuilt

    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}(added={len(self.added)}, "
            f"rebuilt={len(self.rebuilt)}, schema={self.schema!r})"
        )


def _append_member_changes(
    changes: List[SchemaExtensionChange],
    parent_name: str,
    new_type: GraphQLNamedType,
    old_type: Optional[GraphQLNamedType] = None,
) -> None:
    """Append records for the members that ``new_type`` adds over ``old_type``.

    When ``old_type`` is ``None``, every member of the newly built type is
    reported as added.
    """
    if is_object_type(new_type) or is_interface_type(new_type):
        new_composite = cast(
            Union[GraphQLObjectType, GraphQLInterfaceType], new_type
        )
        old_composite = (
            cast(Union[GraphQLObjectType, GraphQLInterfaceType], old_type)
            if old_type is not None
            else None
        )
        old_fields = old_composite.fields if old_composite is not None else {}
        for field_name, field in new_composite.fields.items():
            if field_name not in old_fields:
                changes.append(
                    SchemaExtensionChange(
                        SchemaExtensionChangeKind.FIELD_ADDED,
                        field_name,
                        parent_name,
                        field,
                    )
                )
        old_interfaces = (
            {interface.name for interface in old_composite.interfaces}
            if old_composite is not None
            else set()
        )
        for interface in new_composite.interfaces:
            if interface.name not in old_interfaces:
                changes.append(
                    SchemaExtensionChange(
                        SchemaExtensionChangeKind.INTERFACE_ADDED,
                        interface.name,
                        parent_name,
                        interface,
                    )
                )
    elif is_enum_type(new_type):
        new_enum = cast(GraphQLEnumType, new_type)
        old_enum = cast(GraphQLEnumType, old_type) if old_type is not None else None
        old_values = old_enum.values if old_enum is not None else {}
        for value_name, value in new_enum.values.items():
            if value_name not in old_values:
                changes.append(
                    SchemaExtensionChange(
                        SchemaExtensionChangeKind.ENUM_VALUE_ADDED,
                        value_name,
                        parent_name,
                        value,
                    )
                )
    elif is_input_object_type(new_type):
        new_input = cast(GraphQLInputObjectType, new_type)
        old_input = (
            cast(GraphQLInputObjectType, old_type) if old_type is not None else None
        )
        old_fields = old_input.fields if old_input is not None else {}
        for field_name, field in new_input.fields.items():
            if field_name not in old_fields:
                changes.append(
                    SchemaExtensionChange(
                        SchemaExtensionChangeKind.INPUT_FIELD_ADDED,
                        field_name,
                        parent_name,
                        field,
                    )
                )
    elif is_union_type(new_type):
        new_union = cast(GraphQLUnionType, new_type)
        old_union = cast(GraphQLUnionType, old_type) if old_type is not None else None
        old_members = (
            {member.name for member in old_union.types}
            if old_union is not None
            else set()
        )
        for member in new_union.types:
            if member.name not in old_members:
                changes.append(
                    SchemaExtensionChange(
                        SchemaExtensionChangeKind.UNION_MEMBER_ADDED,
                        member.name,
                        parent_name,
                        member,
                    )
                )


def analyze_schema_extension(
    schema: GraphQLSchema,
    document_ast: DocumentNode,
    extended_schema: GraphQLSchema,
) -> SchemaExtensionImpact:
    """Analyze an extension that was already performed and report its impact.

    This is the analysis backing :func:`extend_schema_with_impact`; it can
    also be used with a schema produced by plain :func:`extend_schema` when
    callers want the impact report after the fact.

    The report compares the original ``schema`` with the ``extended_schema``
    produced from ``document_ast`` and classifies every result as either
    newly added or rebuilt.  Neither schema is modified.
    """
    type_def_nodes: List[TypeDefinitionNode] = []
    type_extensions_map: DefaultDict[str, List[TypeExtensionNode]] = defaultdict(list)
    directive_def_nodes: List[DirectiveDefinitionNode] = []
    schema_def_node: Optional[SchemaDefinitionNode] = None
    schema_extension_nodes: List[SchemaExtensionNode] = []

    for definition in document_ast.definitions:
        if isinstance(definition, SchemaDefinitionNode):
            schema_def_node = definition
        elif isinstance(definition, SchemaExtensionNode):
            schema_extension_nodes.append(definition)
        elif isinstance(definition, TypeDefinitionNode):
            type_def_nodes.append(definition)
        elif isinstance(definition, TypeExtensionNode):
            type_extensions_map[definition.name.value].append(definition)
        elif isinstance(definition, DirectiveDefinitionNode):
            directive_def_nodes.append(definition)

    changes: List[SchemaExtensionChange] = []
    original_type_map = schema.type_map
    extended_type_map = extended_schema.type_map

    # Schema-level operation type mappings.  A schema definition/extension in
    # the document or a changed root operation mapping is a schema rebuild.
    schema_level_changed = (
        schema_def_node is not None or bool(schema_extension_nodes)
    )
    for operation in OperationType:
        old_root = schema.get_root_type(operation)
        new_root = extended_schema.get_root_type(operation)
        if old_root is None and new_root is not None:
            changes.append(
                SchemaExtensionChange(
                    SchemaExtensionChangeKind.SCHEMA_OPERATION_ADDED,
                    operation.value,
                    None,
                    new_root,
                )
            )
            schema_level_changed = True
        elif (
            old_root is not None
            and new_root is not None
            and old_root.name != new_root.name
        ):
            changes.append(
                SchemaExtensionChange(
                    SchemaExtensionChangeKind.SCHEMA_REBUILT,
                    operation.value,
                    None,
                    new_root,
                )
            )
            schema_level_changed = True
    if schema_level_changed:
        changes.append(
            SchemaExtensionChange(
                SchemaExtensionChangeKind.SCHEMA_REBUILT,
                "schema",
                None,
                extended_schema,
            )
        )

    # Types introduced by type definitions: these are the new results.
    for type_node in type_def_nodes:
        name = type_node.name.value
        new_type = extended_type_map.get(name)
        if new_type is None:
            continue
        old_type = original_type_map.get(name)
        if old_type is not None and new_type is not old_type:
            # A definition re-declaring an existing type (only reachable with
            # assume_valid); the extension build replaced the old type.
            changes.append(
                SchemaExtensionChange(
                    SchemaExtensionChangeKind.TYPE_REBUILT, name, None, new_type
                )
            )
            _append_member_changes(changes, name, new_type, old_type)
        else:
            changes.append(
                SchemaExtensionChange(
                    SchemaExtensionChangeKind.TYPE_ADDED, name, None, new_type
                )
            )
            _append_member_changes(changes, name, new_type)

    # Existing types targeted by type extensions: rebuilt copies plus the
    # members genuinely added by the extension nodes.
    for name in type_extensions_map:
        old_type = original_type_map.get(name)
        if old_type is None:
            # The extension targets a type defined in the same document; it
            # was already reported as part of the new type above.
            continue
        new_type = extended_type_map.get(name)
        if new_type is None or new_type is old_type:
            # Built-in types (introspection / specified scalars) are carried
            # over unchanged and are not extended.
            continue
        changes.append(
            SchemaExtensionChange(
                SchemaExtensionChangeKind.TYPE_REBUILT, name, None, new_type
            )
        )
        _append_member_changes(changes, name, new_type, old_type)

    # Directives introduced by directive definitions.
    original_directive_names = {directive.name for directive in schema.directives}
    for directive_node in directive_def_nodes:
        name = directive_node.name.value
        if name in original_directive_names:
            continue
        directive = extended_schema.get_directive(name)
        if directive is not None:
            changes.append(
                SchemaExtensionChange(
                    SchemaExtensionChangeKind.DIRECTIVE_ADDED,
                    name,
                    None,
                    directive,
                )
            )

    # Existing directives are copied (and their argument types remapped) by
    # the extension build, so each has a rebuilt counterpart.
    for original_directive in schema.directives:
        new_directive = extended_schema.get_directive(original_directive.name)
        if new_directive is None or new_directive is original_directive:
            continue
        changes.append(
            SchemaExtensionChange(
                SchemaExtensionChangeKind.DIRECTIVE_REBUILT,
                original_directive.name,
                None,
                new_directive,
            )
        )

    return SchemaExtensionImpact(extended_schema, changes)


def extend_schema_with_impact(
    schema: GraphQLSchema,
    document_ast: DocumentNode,
    assume_valid: bool = False,
    assume_valid_sdl: bool = False,
) -> SchemaExtensionImpact:
    """Extend a schema and read the impact of the extension.

    This is :func:`extend_schema` with an impact report attached.  It
    produces an isolated extended schema exactly like :func:`extend_schema`
    (the original schema remains unaltered and repeated independent
    extensions never interfere with each other), and returns a
    :class:`SchemaExtensionImpact` whose ``schema`` attribute is the
    extended schema and whose ``added`` and ``rebuilt`` lists enumerate the
    new results and the rebuilt results of the extension.

    Example::

        impact = extend_schema_with_impact(schema, parse(extension_sdl))
        extended_schema = impact.schema
        impact.added_types      # new types defined by the document
        impact.rebuilt_types    # original types copied into the new schema
        for change in impact.added:
            print(change.kind, change.parent, change.name)

    Set ``assume_valid`` to ``True`` to assume the produced schema is valid
    and ``assume_valid_sdl`` to ``True`` to assume the document is already a
    valid SDL document; both are forwarded to :func:`extend_schema`.
    """
    extended_schema = extend_schema(
        schema,
        document_ast,
        assume_valid=assume_valid,
        assume_valid_sdl=assume_valid_sdl,
    )
    return analyze_schema_extension(schema, document_ast, extended_schema)


def extend_schema_and_report(
    schema: GraphQLSchema,
    document_ast: DocumentNode,
    assume_valid: bool = False,
    assume_valid_sdl: bool = False,
) -> Tuple[GraphQLSchema, SchemaExtensionImpact]:
    """Extend a schema and return ``(extended_schema, impact)``.

    See :func:`extend_schema_with_impact` for the full contract.  This
    variant is convenient for callers that prefer tuple unpacking::

        extended_schema, impact = extend_schema_and_report(schema, document)
    """
    impact = extend_schema_with_impact(
        schema,
        document_ast,
        assume_valid=assume_valid,
        assume_valid_sdl=assume_valid_sdl,
    )
    return impact.schema, impact


# Descriptive aliases for callers that prefer a "changes" / "report" naming.
extend_schema_with_changes = extend_schema_with_impact
extend_schema_with_report = extend_schema_with_impact
extend_schema_with_diff = extend_schema_with_impact
get_schema_extension_impact = extend_schema_with_impact

# Aliases for the report type itself.
SchemaExtensionChanges = SchemaExtensionImpact
SchemaExtensionReport = SchemaExtensionImpact
