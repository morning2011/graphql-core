Extending a Schema
------------------

.. currentmodule:: graphql.utilities

With GraphQL-core 3 you can also extend a given schema using type extensions. For
example, we might want to add a ``lastName`` property to our ``Human`` data type to
retrieve only the last name of the person.

This can be achieved with the :func:`extend_schema` function as follows::

    from graphql import extend_schema, parse

    schema = extend_schema(schema, parse("""
        extend type Human {
         lastName: String
        }
        """))

Note that this function expects the extensions as an AST, which we can get using the
:func:`~graphql.language.parse` function. Also note that the :func:`extend_schema`
function does not alter the original schema, but returns a new schema object.

We also need to attach a resolver function to the new field::

    def get_last_name(human, info):
        return human['name'].rsplit(None, 1)[-1]

    schema.get_type('Human').fields['lastName'].resolve = get_last_name

Now we can query only the last name of a human::

    from graphql import graphql_sync

    result = graphql_sync(schema, """
        {
          human(id: "1000") {
            lastName
            homePlanet
          }
        }
        """)
    print(result)

This query will give the following result::

    ExecutionResult(
        data={'human': {'lastName': 'Skywalker', 'homePlanet': 'Tatooine'}},
        errors=None)

Reading the impact of an extension
----------------------------------

:func:`extend_schema` builds an isolated copy of the schema: the original
schema and all objects reachable from it remain unchanged, while the extended
schema contains fresh objects for the types and directives that carry the
extension (and, because a schema is a graph of references, for all
user-defined types).  You can safely keep using the original schema while
working with the extended one, and several independent extensions of the same
original schema never interfere with each other.

If a caller needs to know *what* an extension changed, use
:func:`extend_schema_with_impact` instead.  It returns a
:class:`~graphql.utilities.SchemaExtensionImpact` whose ``schema`` attribute
is the extended schema and whose two lists ``added`` and ``rebuilt`` enumerate
the new results introduced by the document and the existing results that
were rebuilt as copies::

    from graphql import extend_schema_with_impact, parse

    impact = extend_schema_with_impact(schema, parse("""
        extend type Human {
          lastName: String
        }
        type NewType {
          name: String
        }
        """))

    extended_schema = impact.schema

    # Newly defined types and directives:
    impact.added_types        # (GraphQLObjectType('NewType'),)
    impact.added_directives   # ()

    # Every newly added member, with its parent type:
    for change in impact.added_members:
        print(change.kind, change.parent, change.name)
        # field_added Human lastName
        # field_added NewType name

    # Existing types that have fresh copies in the extended schema:
    impact.rebuilt_type_names  # ('Human', ...)

Each entry in ``added`` and ``rebuilt`` is a
:class:`~graphql.utilities.SchemaExtensionChange` record with ``kind``
(a :class:`~graphql.utilities.SchemaExtensionChangeKind`), ``name``,
``parent`` and ``element`` (the corresponding GraphQL object in the extended
schema).  The same report can be obtained for a schema produced by plain
:func:`extend_schema` via :func:`analyze_schema_extension`, or together with
the schema as a tuple via :func:`extend_schema_and_report`::

    extended_schema, impact = extend_schema_and_report(schema, extension_ast)

