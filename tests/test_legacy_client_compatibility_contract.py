"""Contract tests for type-aware legacy-client request compatibility.

The server is adding a compatibility layer so that old clients can keep sending
documents written against the previous business schema while the current
Schema evolves.  The compatibility chain under contract performs four steps
in order, and the tests below pin the externally visible guarantees of that
chain by driving a compact reference realization built only from graphql-core
public APIs (``parse`` / ``visit`` / ``validate`` / ``execute_sync`` /
``execute``) together with a realistic multi-object business Schema:

1. **Type-related document editing.**  Legacy field names are rewritten to
   current Schema field names using rules that are scoped to the business
   object (GraphQL object type) that owns the field.  The same legacy field
   name (for example ``name``) may therefore map to different current fields
   on ``Customer`` and on ``Product``.  Decommissioned arguments named by the
   per-field rules are removed from the edited document.

2. **Stable client-visible response names.**  When a legacy field is renamed
   without an explicit client alias, the editor adds an alias equal to the
   legacy response name (``legacyName: currentName``).  An explicit alias sent
   by the client is preserved unchanged.  Fields and branches that are not
   rewritten keep their names, arguments and business meaning.

3. **Re-validation of the edited document against the current Schema.**  The
   validation conclusion used for the execution gate must be computed for the
   *rewritten* document.  A validation result for the pre-edit document (or a
   stale conclusion carried over from an earlier stage) must never authorize
   execution of the edited document.  Any request whose rewritten form cannot
   satisfy the current interface constraints is rejected before any business
   resolver runs.

4. **Business execution of the rewritten document.**  Only the rewritten
   document reaches the executors; retained arguments are coerced according to
   the current field signature and passed to the business resolvers.  Valid
   rewrites therefore produce exactly the business response shape the legacy
   client expects (the legacy response keys), backed by the current
   resolvers/data.

The parsed original document is never mutated: every processing pass gets a
fresh editor/visitor and the original AST remains printable and reusable for
another independent processing run.

Contract clause -> tests
------------------------
* legacy fields mapped per owning business object:
  ``test_legacy_fields_are_mapped_per_owner_with_stable_response_names``,
  ``test_same_legacy_field_name_maps_to_different_current_fields_per_object``,
  ``test_fragment_fields_are_rewritten_with_their_type_condition_owner``
* decommissioned arguments removed; retained inputs follow the current
  interface: ``test_dropped_arguments_removed_and_retained_arguments_passed``
* response names / aliases and unrewritten branches stable:
  ``test_explicit_client_alias_is_preserved``,
  ``test_unrewritten_current_branch_keeps_its_own_fields_and_arguments``
* valid rewrite produces the corresponding business response:
  ``test_legacy_multi_branch_request_produces_expected_business_response``
* illegal rewritten requests rejected before execution:
  ``test_illegal_rewritten_requests_are_rejected_before_business_execution``
* no reuse of a stale pre-edit validation conclusion:
  ``test_validation_gate_runs_on_the_rewritten_document``,
  ``test_stale_pre_edit_validation_cannot_authorize_execution``
* other business branches keep their own field/argument ownership:
  the multi-branch tests plus
  ``test_compatibility_rules_do_not_leak_across_business_objects``
* original document stays usable for independent reprocessing:
  ``test_original_document_is_immutable_and_reusable``
* async business execution follows the same contract:
  ``test_async_chain_executes_rewritten_document``,
  ``test_async_chain_rejects_illegal_document_before_execution``
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import pytest

from graphql import (
    ExecutionResult,
    GraphQLError,
    GraphQLSchema,
    build_schema,
    execute,
    execute_sync,
    parse,
    print_ast,
    validate,
)
from graphql.execution import default_field_resolver
from graphql.language import Visitor, visit
from graphql.language.ast import (
    DocumentNode,
    FieldNode,
    NameNode,
    OperationType,
)
from graphql.type import GraphQLObjectType, get_named_type


# ---------------------------------------------------------------------------
# Current business Schema (the "current interface" the server now exposes).
#
# The domain is a small commerce/CRM API.  Several object types deliberately
# share legacy field names so that owner-scoped rules are exercised:
#   Customer.name  (legacy) -> Customer.fullName (current)
#   Product.name   (legacy) -> Product.title    (current)
# Decommissioned parameters (``includeCancelled``, ``currency``, ``page`` on
# the legacy Order item field) do not exist on the current signatures.
# ---------------------------------------------------------------------------

CURRENT_SCHEMA_SDL = """
scalar Money

enum OrderStatus {
  OPEN
  PAID
  SHIPPED
  CANCELLED
}

type Customer {
  id: ID!
  fullName: String!
  email: String
  orders(status: OrderStatus, first: Int): [Order!]!
}

type Order {
  id: ID!
  orderNumber: String!
  total: Money!
  items(first: Int): [OrderItem!]!
}

type OrderItem {
  sku: String!
  quantity: Int!
  price: Money!
}

type Product {
  sku: String!
  title: String!
  price: Money!
}

type Query {
  customer(customerId: ID!): Customer
  product(sku: String!): Product
  products(page: Int, first: Int): [Product!]!
  order(orderId: ID!): Order
  ping: String!
}
"""

CURRENT_SCHEMA: GraphQLSchema = build_schema(CURRENT_SCHEMA_SDL)


# ---------------------------------------------------------------------------
# Compatibility rules: data, explicitly scoped by the owning business object.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldCompatibilityRule:
    """One legacy-field compatibility rule for a specific owner type.

    ``owner_type`` is the name of the current Schema object type that owns
    the field selection (resolved through the type stack while editing).
    ``legacy_field`` is the field name used by old clients; ``current_field``
    is the canonical field in the current Schema.  ``removed_arguments`` lists
    decommissioned argument names that must be stripped from the selection.
    """

    owner_type: str
    legacy_field: str
    current_field: str
    removed_arguments: Tuple[str, ...] = ()


class CompatibilityRules:
    """Lookup table of owner-scoped compatibility rules."""

    def __init__(self, rules: List[FieldCompatibilityRule]) -> None:
        self._by_owner_and_field: Dict[Tuple[str, str], FieldCompatibilityRule] = {
            (rule.owner_type, rule.legacy_field): rule for rule in rules
        }

    def lookup(
        self, owner_type: Optional[str], legacy_field: str
    ) -> Optional[FieldCompatibilityRule]:
        if owner_type is None:
            return None
        return self._by_owner_and_field.get((owner_type, legacy_field))


COMPAT_RULES: CompatibilityRules = CompatibilityRules(
    [
        # Root business object: legacy root query fields -> current root fields.
        FieldCompatibilityRule("Query", "getCustomer", "customer"),
        FieldCompatibilityRule("Query", "getProduct", "product"),
        FieldCompatibilityRule("Query", "getOrder", "order"),
        # Customer legacy fields.
        FieldCompatibilityRule("Customer", "name", "fullName"),
        FieldCompatibilityRule("Customer", "emailAddress", "email"),
        FieldCompatibilityRule(
            "Customer",
            "purchases",
            "orders",
            removed_arguments=("includeCancelled",),
        ),
        # Order legacy fields.
        FieldCompatibilityRule("Order", "number", "orderNumber"),
        FieldCompatibilityRule(
            "Order",
            "amount",
            "total",
            removed_arguments=("currency",),
        ),
        FieldCompatibilityRule(
            "Order",
            "lineItems",
            "items",
            removed_arguments=("page",),
        ),
        # Product legacy fields.  Note the shared legacy name ``name``:
        # the Customer rule above maps it to ``fullName``; here it maps to
        # ``title`` because the owning business object is Product.
        FieldCompatibilityRule("Product", "name", "title"),
        FieldCompatibilityRule("Product", "skuCode", "sku"),
    ]
)


# ---------------------------------------------------------------------------
# Reference type-aware request editor.
#
# The traversal keeps a stack of current-Schema object types describing the
# selection set currently being visited.  Root operation types come from the
# operation kind; fragment type conditions and inline fragment conditions
# push their declared type; each field pushes the named output type of the
# effective (rewritten or current) field definition.  Because legacy field
# names are absent from the current Schema, the compatibility rule itself
# supplies the effective current field definition used to continue the type
# stack -- this is what makes the edit genuinely type-driven rather than a
# blind textual rename.
# ---------------------------------------------------------------------------


@dataclass
class RewriteResult:
    document: DocumentNode
    edits: List[Dict[str, Any]] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)


class TypeAwareCompatibilityVisitor(Visitor):
    def __init__(self, schema: GraphQLSchema, rules: CompatibilityRules) -> None:
        super().__init__()
        self.schema = schema
        self.rules = rules
        self._type_stack: List[Optional[GraphQLObjectType]] = []
        self.edits: List[Dict[str, Any]] = []
        self.problems: List[str] = []

    # -- type-stack bookkeeping -------------------------------------------

    def _root_type(self, operation: OperationType) -> Optional[GraphQLObjectType]:
        if operation is OperationType.MUTATION:
            return self.schema.mutation_type
        if operation is OperationType.SUBSCRIPTION:
            return self.schema.subscription_type
        return self.schema.query_type

    def enter_operation_definition(self, node: Any, *args: Any) -> None:
        self._type_stack.append(self._root_type(node.operation))

    def leave_operation_definition(self, node: Any, *args: Any) -> None:
        self._type_stack.pop()

    def enter_fragment_definition(self, node: Any, *args: Any) -> None:
        type_name = node.type_condition.name.value
        type_ = self.schema.get_type(type_name)
        self._type_stack.append(type_ if isinstance(type_, GraphQLObjectType) else None)

    def leave_fragment_definition(self, node: Any, *args: Any) -> None:
        self._type_stack.pop()

    def enter_inline_fragment(self, node: Any, *args: Any) -> None:
        if node.type_condition is not None:
            type_ = self.schema.get_type(node.type_condition.name.value)
            self._type_stack.append(
                type_ if isinstance(type_, GraphQLObjectType) else None
            )
        else:
            # A condition-less inline fragment selects the same object type.
            self._type_stack.append(self._type_stack[-1] if self._type_stack else None)

    def leave_inline_fragment(self, node: Any, *args: Any) -> None:
        self._type_stack.pop()

    # -- field rewriting ----------------------------------------------------

    def enter_field(self, node: FieldNode, *args: Any) -> Optional[FieldNode]:
        parent_type = self._type_stack[-1] if self._type_stack else None
        owner_name = parent_type.name if parent_type is not None else None
        legacy_name = node.name.value

        rule = self.rules.lookup(owner_name, legacy_name)
        if rule is not None:
            return self._rewrite_mapped_field(node, parent_type, rule)

        # No compatibility rule: the selection is already a current-Schema
        # field and passes through unchanged.  Push its output type so nested
        # selections keep resolving against the right business object.
        field_def = (
            parent_type.fields.get(legacy_name) if parent_type is not None else None
        )
        if field_def is None:
            self.problems.append(
                f"no compatibility rule for {owner_name}.{legacy_name} and "
                "no such field exists in the current Schema"
            )
            self._type_stack.append(parent_type)
        else:
            named_type = get_named_type(field_def.type)
            self._type_stack.append(
                named_type if isinstance(named_type, GraphQLObjectType) else None
            )
        return None

    def leave_field(self, node: FieldNode, *args: Any) -> None:
        self._type_stack.pop()

    def _rewrite_mapped_field(
        self,
        node: FieldNode,
        parent_type: Optional[GraphQLObjectType],
        rule: FieldCompatibilityRule,
    ) -> FieldNode:
        current_def = (
            parent_type.fields.get(rule.current_field)
            if parent_type is not None
            else None
        )
        if current_def is None:
            self.problems.append(
                f"compatibility rule maps {rule.owner_type}.{rule.legacy_field} "
                f"to {rule.current_field}, but the current Schema has no such field"
            )
            effective_output_type: Optional[GraphQLObjectType] = parent_type
        else:
            named_type = get_named_type(current_def.type)
            effective_output_type = (
                named_type if isinstance(named_type, GraphQLObjectType) else None
            )

        # Response-name stability: keep the client's explicit alias, otherwise
        # alias the renamed field with the legacy response name.
        response_name = (
            node.alias.value if node.alias is not None else rule.legacy_field
        )
        new_alias = (
            node.alias
            if node.alias is not None
            else NameNode(value=rule.legacy_field)
        )

        kept_arguments = [
            argument
            for argument in node.arguments
            if argument.name.value not in rule.removed_arguments
        ]
        removed = [
            argument.name.value
            for argument in node.arguments
            if argument.name.value in rule.removed_arguments
        ]

        self.edits.append(
            {
                "owner_type": rule.owner_type,
                "legacy_field": rule.legacy_field,
                "current_field": rule.current_field,
                "response_name": response_name,
                "removed_arguments": removed,
            }
        )

        # Push the *effective* current output type before visit descends into
        # the replacement node's selection set.
        self._type_stack.append(effective_output_type)

        return FieldNode(
            alias=new_alias,
            name=NameNode(value=rule.current_field),
            arguments=tuple(kept_arguments),
            directives=node.directives,
            selection_set=node.selection_set,
        )


def rewrite_for_compat(
    document: DocumentNode,
    schema: GraphQLSchema = CURRENT_SCHEMA,
    rules: CompatibilityRules = COMPAT_RULES,
) -> RewriteResult:
    """Edit ``document`` with the owner-scoped compatibility rules.

    ``visit`` applies edits immutably: the input document and its untouched
    nodes are not modified.
    """
    visitor = TypeAwareCompatibilityVisitor(schema, rules)
    rewritten = visit(document, visitor)
    return RewriteResult(
        document=rewritten,
        edits=visitor.edits,
        problems=visitor.problems,
    )


# ---------------------------------------------------------------------------
# Recording business resolvers and the end-to-end chain under test.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolverCall:
    parent_type: str
    field_name: str
    arguments: Dict[str, Any]


class RecordingResolver:
    """A field resolver spy that delegates to GraphQL's default resolver."""

    def __init__(self) -> None:
        self.calls: List[ResolverCall] = []

    def __call__(self, source: Any, info: Any, **arguments: Any) -> Any:
        self.calls.append(
            ResolverCall(
                parent_type=info.parent_type.name,
                field_name=info.field_name,
                arguments=dict(arguments),
            )
        )
        return default_field_resolver(source, info, **arguments)


class AsyncRecordingResolver(RecordingResolver):
    """Async variant used to prove the chain works with async business code."""

    async def __call__(self, source: Any, info: Any, **arguments: Any) -> Any:
        self.calls.append(
            ResolverCall(
                parent_type=info.parent_type.name,
                field_name=info.field_name,
                arguments=dict(arguments),
            )
        )
        return default_field_resolver(source, info, **arguments)


# Business backend data (the "current" implementation behind the Schema).
ROOT_DATA: Dict[str, Any] = {
    "ping": "pong",
    "customer": {
        "id": "c-1",
        "fullName": "Ada Lovelace",
        "email": "ada@example.com",
        "orders": [
            {
                "id": "o-1",
                "orderNumber": "ORD-1001",
                "total": 129900,
                "items": [
                    {"sku": "SKU-KEY-1", "quantity": 2, "price": 49900},
                    {"sku": "SKU-CBL-2", "quantity": 1, "price": 19900},
                ],
            },
            {
                "id": "o-2",
                "orderNumber": "ORD-1002",
                "total": 2500,
                "items": [
                    {"sku": "SKU-MSE-3", "quantity": 1, "price": 2500},
                ],
            },
        ],
    },
    "product": {"sku": "SKU-KEY-1", "title": "Mechanical Keyboard", "price": 49900},
    "products": [
        {"sku": "SKU-KEY-1", "title": "Mechanical Keyboard", "price": 49900},
        {"sku": "SKU-CBL-2", "title": "USB-C Cable", "price": 19900},
    ],
    "order": {
        "id": "o-1",
        "orderNumber": "ORD-1001",
        "total": 129900,
        "items": [
            {"sku": "SKU-KEY-1", "quantity": 2, "price": 49900},
        ],
    },
}


@dataclass
class ChainOutcome:
    original: DocumentNode
    rewritten: DocumentNode
    edits: List[Dict[str, Any]]
    rewrite_problems: List[str]
    validation_errors: List[GraphQLError]
    spy: RecordingResolver
    result: Optional[ExecutionResult]

    @property
    def rejected_before_execution(self) -> bool:
        """True when the request never reached a business resolver."""
        return self.result is None

    @property
    def data(self) -> Optional[Dict[str, Any]]:
        return None if self.result is None else self.result.data

    @property
    def validation_messages(self) -> List[str]:
        return [error.message for error in self.validation_errors]


def _parse(source: Any) -> DocumentNode:
    return source if isinstance(source, DocumentNode) else parse(source)


def process_legacy_request(
    source: Any,
    *,
    root_value: Any = ROOT_DATA,
    schema: GraphQLSchema = CURRENT_SCHEMA,
    rules: CompatibilityRules = COMPAT_RULES,
    validator: Any = validate,
    resolver: Optional[RecordingResolver] = None,
) -> ChainOutcome:
    """Run the full synchronous compatibility chain.

    Ordering is part of the contract: edit -> validate the edited document
    against the current Schema -> execute only when the fresh validation is
    clean.  There is deliberately no validation of the pre-edit document whose
    conclusion could be reused after editing.
    """
    original = _parse(source)
    spy = resolver if resolver is not None else RecordingResolver()

    rewrite = rewrite_for_compat(original, schema, rules)
    validation_errors = list(validator(schema, rewrite.document))

    blocked = bool(rewrite.problems) or bool(validation_errors)
    result: Optional[ExecutionResult] = None
    if not blocked:
        result = execute_sync(
            schema,
            rewrite.document,
            root_value=root_value,
            field_resolver=spy,
        )

    return ChainOutcome(
        original=original,
        rewritten=rewrite.document,
        edits=rewrite.edits,
        rewrite_problems=rewrite.problems,
        validation_errors=validation_errors,
        spy=spy,
        result=result,
    )


async def process_legacy_request_async(
    source: Any,
    *,
    root_value: Any = ROOT_DATA,
    schema: GraphQLSchema = CURRENT_SCHEMA,
    rules: CompatibilityRules = COMPAT_RULES,
    validator: Any = validate,
    resolver: Optional[RecordingResolver] = None,
) -> ChainOutcome:
    """Async counterpart of :func:`process_legacy_request`."""
    original = _parse(source)
    spy = resolver if resolver is not None else AsyncRecordingResolver()

    rewrite = rewrite_for_compat(original, schema, rules)
    validation_errors = list(validator(schema, rewrite.document))

    blocked = bool(rewrite.problems) or bool(validation_errors)
    result: Optional[ExecutionResult] = None
    if not blocked:
        result = await execute(
            schema,
            rewrite.document,
            root_value=root_value,
            field_resolver=spy,
        )

    return ChainOutcome(
        original=original,
        rewritten=rewrite.document,
        edits=rewrite.edits,
        rewrite_problems=rewrite.problems,
        validation_errors=validation_errors,
        spy=spy,
        result=result,
    )


# ---------------------------------------------------------------------------
# Shared legacy request documents.
# ---------------------------------------------------------------------------

# One old-client request touching three business branches at once:
#   * a Customer branch with renamed fields, a renamed nested list field and
#     three decommissioned arguments;
#   * a Product branch using the same legacy field name ``name`` but a
#     different mapping;
#   * an untouched current ``products`` branch whose legal ``page`` argument
#     must be retained (contrast with the dropped ``page`` on Order items);
#   * an untouched current ``ping`` leaf.
LEGACY_MULTI_BRANCH_DOCUMENT = """
query LegacyClientMultiBranch {
  getCustomer(customerId: "c-1") {
    name
    emailAddress
    purchases(status: OPEN, first: 2, includeCancelled: true) {
      number
      amount(currency: "USD")
      lineItems(first: 3, page: 1) {
        sku
        quantity
        price
      }
    }
  }
  getProduct(sku: "SKU-KEY-1") {
    name
    skuCode
  }
  products(page: 2, first: 5) {
    title
  }
  ping
}
"""

EXPECTED_MULTI_BRANCH_DATA: Dict[str, Any] = {
    "getCustomer": {
        "name": "Ada Lovelace",
        "emailAddress": "ada@example.com",
        "purchases": [
            {
                "number": "ORD-1001",
                "amount": 129900,
                "lineItems": [
                    {"sku": "SKU-KEY-1", "quantity": 2, "price": 49900},
                    {"sku": "SKU-CBL-2", "quantity": 1, "price": 19900},
                ],
            },
            {
                "number": "ORD-1002",
                "amount": 2500,
                "lineItems": [
                    {"sku": "SKU-MSE-3", "quantity": 1, "price": 2500},
                ],
            },
        ],
    },
    "getProduct": {"name": "Mechanical Keyboard", "skuCode": "SKU-KEY-1"},
    "products": [
        {"title": "Mechanical Keyboard"},
        {"title": "USB-C Cable"},
    ],
    "ping": "pong",
}


# ---------------------------------------------------------------------------
# 1. Happy path: type-driven editing + stable response names + execution.
# ---------------------------------------------------------------------------


def test_legacy_multi_branch_request_produces_expected_business_response() -> None:
    outcome = process_legacy_request(LEGACY_MULTI_BRANCH_DOCUMENT)

    assert not outcome.rejected_before_execution, outcome.validation_messages
    assert outcome.result is not None
    assert outcome.result.errors is None
    # The client-visible response uses the legacy response names everywhere,
    # with the business values produced by the current resolvers/data.
    assert outcome.data == EXPECTED_MULTI_BRANCH_DATA

    # The edited document is itself a well-formed current-Schema document:
    # printing it and parsing the printed text still validates cleanly.
    round_tripped = parse(print_ast(outcome.rewritten))
    assert validate(CURRENT_SCHEMA, round_tripped) == []


def test_legacy_fields_are_mapped_per_owner_with_stable_response_names() -> None:
    outcome = process_legacy_request(LEGACY_MULTI_BRANCH_DOCUMENT)
    rewritten_text = print_ast(outcome.rewritten)

    # Root legacy fields are renamed to the current root fields but keep the
    # legacy name as the response alias.
    assert "getCustomer: customer(customerId: \"c-1\")" in rewritten_text
    assert "getProduct: product(sku: \"SKU-KEY-1\")" in rewritten_text

    # Customer branch mappings with legacy response aliases.
    assert "name: fullName" in rewritten_text
    assert "emailAddress: email" in rewritten_text
    assert "purchases: orders(status: OPEN, first: 2)" in rewritten_text

    # Order branch mappings.
    assert "number: orderNumber" in rewritten_text
    assert "amount: total" in rewritten_text
    assert "lineItems: items(first: 3)" in rewritten_text

    # Product branch mapping: the shared legacy name ``name`` maps to title.
    assert "name: title" in rewritten_text
    assert "skuCode: sku" in rewritten_text

    # Decommissioned arguments are gone from the edited document.
    assert "includeCancelled" not in rewritten_text
    assert "currency" not in rewritten_text
    # The legacy Order-item ``page`` argument was removed ...
    assert "lineItems: items(first: 3)" in rewritten_text
    # ... while the current root ``products(page: ...)`` branch is untouched.
    assert "products(page: 2, first: 5)" in rewritten_text

    # Every edit was attributed to its owning business object.
    owners = {(edit["owner_type"], edit["legacy_field"]): edit["current_field"]
              for edit in outcome.edits}
    assert owners[("Query", "getCustomer")] == "customer"
    assert owners[("Customer", "name")] == "fullName"
    assert owners[("Customer", "purchases")] == "orders"
    assert owners[("Order", "number")] == "orderNumber"
    assert owners[("Order", "lineItems")] == "items"
    assert owners[("Product", "name")] == "title"
    assert owners[("Product", "skuCode")] == "sku"


def test_same_legacy_field_name_maps_to_different_current_fields_per_object() -> None:
    document = """
    query OwnerScopedCollision {
      customerBranch: getCustomer(customerId: "c-1") {
        name
      }
      productBranch: getProduct(sku: "SKU-KEY-1") {
        name
      }
    }
    """
    outcome = process_legacy_request(document)

    assert not outcome.rejected_before_execution, outcome.validation_messages
    # Both selections use the legacy response key ``name`` at their own path,
    # and each carries the business meaning of its owning object.
    assert outcome.data == {
        "customerBranch": {"name": "Ada Lovelace"},
        "productBranch": {"name": "Mechanical Keyboard"},
    }

    call_index = {(call.parent_type, call.field_name): call
                  for call in outcome.spy.calls}
    assert ("Customer", "fullName") in call_index
    assert ("Product", "title") in call_index
    assert ("Customer", "name") not in call_index
    assert ("Product", "name") not in call_index

    rewritten_text = print_ast(outcome.rewritten)
    assert "customerBranch: customer(customerId: \"c-1\")" in rewritten_text
    assert "productBranch: product(sku: \"SKU-KEY-1\")" in rewritten_text
    assert "name: fullName" in rewritten_text
    assert "name: title" in rewritten_text


def test_explicit_client_alias_is_preserved_without_double_aliasing() -> None:
    document = """
    query ExplicitAliases {
      clientCustomer: getCustomer(customerId: "c-1") {
        displayName: name
        contact: emailAddress
      }
    }
    """
    outcome = process_legacy_request(document)

    assert not outcome.rejected_before_execution, outcome.validation_messages
    assert outcome.data == {
        "clientCustomer": {
            "displayName": "Ada Lovelace",
            "contact": "ada@example.com",
        }
    }

    rewritten_text = print_ast(outcome.rewritten)
    # The client's own aliases are reused as the alias of the renamed field;
    # the editor must not add a second alias or rename the response key.
    assert "clientCustomer: customer(customerId: \"c-1\")" in rewritten_text
    assert "displayName: fullName" in rewritten_text
    assert "contact: email" in rewritten_text
    assert "displayName: displayName" not in rewritten_text
    assert "contact: contact" not in rewritten_text


def test_fragment_fields_are_rewritten_with_their_type_condition_owner() -> None:
    document = """
    query FragmentBranch {
      getOrder(orderId: "o-1") {
        ...LegacyOrderFields
      }
    }

    fragment LegacyOrderFields on Order {
      number
      amount(currency: "EUR")
      lineItems(first: 1, page: 0) {
        sku
        quantity
      }
    }
    """
    outcome = process_legacy_request(document)

    assert not outcome.rejected_before_execution, outcome.validation_messages
    assert outcome.data == {
        "getOrder": {
            "number": "ORD-1001",
            "amount": 129900,
            "lineItems": [
                {"sku": "SKU-KEY-1", "quantity": 2},
            ],
        }
    }

    call_index = {(call.parent_type, call.field_name): call
                  for call in outcome.spy.calls}
    assert ("Order", "orderNumber") in call_index
    assert ("Order", "total") in call_index
    order_items_call = call_index[("Order", "items")]
    # Retained argument follows the current signature; the decommissioned
    # ``page`` is removed before the resolver sees the document.
    assert order_items_call.arguments == {"first": 1}
    assert all("currency" not in call.arguments for call in outcome.spy.calls)
    assert all("page" not in call.arguments for call in outcome.spy.calls)

    rewritten_text = print_ast(outcome.rewritten)
    assert "fragment LegacyOrderFields on Order" in rewritten_text
    assert "number: orderNumber" in rewritten_text
    assert "amount: total" in rewritten_text
    assert "lineItems: items(first: 1)" in rewritten_text


# ---------------------------------------------------------------------------
# 2. Arguments: removal of decommissioned params and retention of valid ones.
# ---------------------------------------------------------------------------


def test_dropped_arguments_removed_and_retained_arguments_passed() -> None:
    outcome = process_legacy_request(LEGACY_MULTI_BRANCH_DOCUMENT)

    calls_by_field: Dict[Tuple[str, str], List[ResolverCall]] = {}
    for call in outcome.spy.calls:
        calls_by_field.setdefault((call.parent_type, call.field_name), []).append(call)

    # Mapped fields receive exactly the arguments allowed by the current
    # signature, coerced to the declared types.
    orders_calls = calls_by_field[("Customer", "orders")]
    assert len(orders_calls) == 1
    assert orders_calls[0].arguments == {"status": "OPEN", "first": 2}
    assert isinstance(orders_calls[0].arguments["first"], int)

    items_calls = calls_by_field[("Order", "items")]
    assert items_calls[0].arguments == {"first": 3}

    root_customer = calls_by_field[("Query", "customer")][0]
    assert root_customer.arguments == {"customerId": "c-1"}
    root_product = calls_by_field[("Query", "product")][0]
    assert root_product.arguments == {"sku": "SKU-KEY-1"}

    # No business resolver ever observes a removed/decommissioned parameter.
    for call in outcome.spy.calls:
        assert "includeCancelled" not in call.arguments
        assert "currency" not in call.arguments
        # ``page`` survives only on the current Query.products branch below.
        if (call.parent_type, call.field_name) != ("Query", "products"):
            assert "page" not in call.arguments


def test_unrewritten_current_branch_keeps_its_own_fields_and_arguments() -> None:
    document = """
    query CurrentBranches {
      products(page: 2, first: 5) {
        sku
        title
        price
      }
      ping
    }
    """
    outcome = process_legacy_request(document)

    assert not outcome.rejected_before_execution, outcome.validation_messages
    assert outcome.data == {
        "products": [
            {"sku": "SKU-KEY-1", "title": "Mechanical Keyboard", "price": 49900},
            {"sku": "SKU-CBL-2", "title": "USB-C Cable", "price": 19900},
        ],
        "ping": "pong",
    }

    products_call = next(
        call for call in outcome.spy.calls
        if (call.parent_type, call.field_name) == ("Query", "products")
    )
    # The same argument name ``page`` that is decommissioned on the legacy
    # Order item branch is a legal current argument here and must be passed
    # through untouched with its coerced value.
    assert products_call.arguments == {"page": 2, "first": 5}
    assert isinstance(products_call.arguments["page"], int)

    ping_call = next(
        call for call in outcome.spy.calls
        if (call.parent_type, call.field_name) == ("Query", "ping")
    )
    assert ping_call.arguments == {}


def test_compatibility_rules_do_not_leak_across_business_objects() -> None:
    # ``emailAddress`` is a legacy Customer field only.  Asking for it on a
    # Product branch must NOT be rewritten by the Customer rule; the edited
    # document then fails current-Schema validation and execution is gated.
    document = """
    query RuleOwnershipLeak {
      getProduct(sku: "SKU-KEY-1") {
        emailAddress
      }
    }
    """
    outcome = process_legacy_request(document)

    assert outcome.rejected_before_execution
    assert outcome.result is None
    assert outcome.spy.calls == []
    assert any("emailAddress" in message for message in outcome.validation_messages)
    # The Product root mapping itself was applied (its rule is owner-scoped),
    # but the unrelated Customer field rule was not.
    rewritten_text = print_ast(outcome.rewritten)
    assert "getProduct: product(sku: \"SKU-KEY-1\")" in rewritten_text
    assert "emailAddress" in rewritten_text  # left as-is, so validation rejects


# ---------------------------------------------------------------------------
# 3. The validation/execution gate: illegal rewritten requests never execute.
# ---------------------------------------------------------------------------


REJECTION_CASES = [
    (
        "missing_required_argument_after_field_mapping",
        "{ getCustomer { name } }",
        "argument 'customerId' of type 'ID!' is required",
    ),
    (
        "unmapped_unknown_field",
        '{ getCustomer(customerId: "c-1") { name neverExistedHere } }',
        "Cannot query field 'neverExistedHere' on type 'Customer'",
    ),
    (
        "retained_argument_type_violates_current_contract",
        '{ getCustomer(customerId: "c-1") { purchases(first: "two") { number } } }',
        "Int cannot represent non-integer value",
    ),
    (
        "unknown_enum_value_for_retained_argument",
        '{ getCustomer(customerId: "c-1") { purchases(status: '
        "LEGACY_STATUS) { number } } }",
        "OrderStatus",
    ),
    (
        "owner_scoped_rule_does_not_apply_to_other_object",
        '{ getProduct(sku: "SKU-KEY-1") { emailAddress } }',
        "Cannot query field 'emailAddress' on type 'Product'",
    ),
]


@pytest.mark.parametrize(
    "case_name, document, expected_message_fragment",
    REJECTION_CASES,
    ids=[case[0] for case in REJECTION_CASES],
)
def test_illegal_rewritten_requests_are_rejected_before_business_execution(
    case_name: str, document: str, expected_message_fragment: str
) -> None:
    spy = RecordingResolver()
    outcome = process_legacy_request(document, resolver=spy)

    # Rejected at the validation gate: no ExecutionResult and zero resolver
    # invocations, regardless of which constraint the rewrite violates.
    assert outcome.rejected_before_execution
    assert outcome.result is None
    assert spy.calls == []
    assert outcome.spy is spy

    all_diagnostics = outcome.validation_messages + outcome.rewrite_problems
    assert any(expected_message_fragment in message for message in all_diagnostics), (
        case_name,
        expected_message_fragment,
        all_diagnostics,
    )


def test_validation_gate_runs_on_the_rewritten_document() -> None:
    validated_documents: List[str] = []

    def recording_validator(
        schema: GraphQLSchema, document: DocumentNode
    ) -> List[GraphQLError]:
        validated_documents.append(print_ast(document))
        return validate(schema, document)

    outcome = process_legacy_request(
        LEGACY_MULTI_BRANCH_DOCUMENT, validator=recording_validator
    )

    assert not outcome.rejected_before_execution
    # Exactly one fresh validation pass, and it inspects the edited document
    # (which carries the rewrite aliases/mappings), never the raw legacy AST.
    assert len(validated_documents) == 1
    validated_text = validated_documents[0]
    assert "getCustomer: customer" in validated_text
    assert "name: fullName" in validated_text
    assert "name: title" in validated_text
    assert "includeCancelled" not in validated_text
    assert "purchases: orders" in validated_text


def test_stale_pre_edit_validation_cannot_authorize_execution() -> None:
    # Transitional current Schema that still exposes the old root field shape
    # with its old argument (``legacyFlag``) alongside the canonical field whose
    # signature no longer accepts that argument.  The raw legacy request is
    # therefore *valid against the current Schema before editing*, so a
    # pipeline that validates once up front and reuses that conclusion after
    # rewriting would see a green gate.
    transitional_schema = build_schema(
        """
        type Widget {
          id: ID
          label: String!
        }

        type Query {
          legacyWidget(legacyFlag: Boolean): Widget
          widget(mode: String): Widget
        }
        """
    )
    transitional_rules = CompatibilityRules(
        [FieldCompatibilityRule("Query", "legacyWidget", "widget")]
    )
    root_value = {
        "legacyWidget": {"id": "w-1", "label": "Widget One"},
        "widget": {"id": "w-1", "label": "Widget One"},
    }
    source = "{ legacyWidget(legacyFlag: true) { label } }"
    original = parse(source)

    # The pre-edit document genuinely satisfies the current Schema ...
    assert validate(transitional_schema, original) == []

    # ... but the compatibility rewrite routes it to the canonical field while
    # retaining the old argument, which the current interface does not declare.
    rewrite = rewrite_for_compat(original, transitional_schema, transitional_rules)
    rewritten_text = print_ast(rewrite.document)
    assert "legacyWidget: widget(legacyFlag: true)" in rewritten_text
    fresh_errors = validate(transitional_schema, rewrite.document)
    assert any(
        "Unknown argument 'legacyFlag' on field 'Query.widget'" in error.message
        for error in fresh_errors
    )

    # Negative control documenting the hazard: the forbidden stale chain
    # (trust the pre-edit validation, edit, then execute without re-validating)
    # really reaches the business resolver and returns a business response for
    # a document the current Schema rejects.  graphql-core's execute() does not
    # run validation and simply ignores undeclared arguments while coercing the
    # declared ones, so the validation gate is the compatibility chain's
    # responsibility and must sit between editing and execution.
    stale_spy = RecordingResolver()
    stale_result = execute_sync(
        transitional_schema,
        rewrite.document,
        root_value=root_value,
        field_resolver=stale_spy,
    )
    assert stale_result.errors is None
    assert [
        (call.parent_type, call.field_name) for call in stale_spy.calls
    ] == [("Query", "widget"), ("Widget", "label")]
    # The undeclared retained argument never reaches the resolver kwargs.
    assert stale_spy.calls[0].arguments == {}
    assert stale_result.data == {"legacyWidget": {"label": "Widget One"}}

    # The contracted chain recomputes validation on the edited document and
    # refuses before any resolver is invoked.
    contract_spy = RecordingResolver()
    outcome = process_legacy_request(
        source,
        schema=transitional_schema,
        rules=transitional_rules,
        root_value=root_value,
        resolver=contract_spy,
    )
    assert outcome.rejected_before_execution
    assert outcome.result is None
    assert contract_spy.calls == []
    assert any(
        "Unknown argument 'legacyFlag' on field 'Query.widget'" in message
        for message in outcome.validation_messages
    )


# ---------------------------------------------------------------------------
# 4. Original document immutability and independent reprocessing.
# ---------------------------------------------------------------------------


def test_original_document_is_immutable_and_reusable() -> None:
    original = parse(LEGACY_MULTI_BRANCH_DOCUMENT)
    original_text_before = print_ast(original)

    first_spy = RecordingResolver()
    first = process_legacy_request(original, resolver=first_spy)
    assert not first.rejected_before_execution, first.validation_messages

    # The parsed original AST was not mutated by the edit pass.
    assert print_ast(original) == original_text_before
    original_text = print_ast(original)
    for legacy_marker in (
        "getCustomer",
        "emailAddress",
        "purchases",
        "includeCancelled",
        "currency",
        'page: 1',
    ):
        assert legacy_marker in original_text

    # A second, fully independent processing pass over the same original
    # document yields the same business response and the same resolver
    # interaction count, with a fresh spy/editor state.
    second_spy = RecordingResolver()
    second = process_legacy_request(original, resolver=second_spy)
    assert not second.rejected_before_execution, second.validation_messages
    assert second.data == first.data
    assert len(second_spy.calls) == len(first_spy.calls)
    assert print_ast(second.rewritten) == print_ast(first.rewritten)

    # Processing the original source text anew (a separate request handling
    # path) is also deterministic.
    third = process_legacy_request(LEGACY_MULTI_BRANCH_DOCUMENT)
    assert not third.rejected_before_execution
    assert print_ast(third.rewritten) == print_ast(first.rewritten)
    assert third.data == EXPECTED_MULTI_BRANCH_DATA


# ---------------------------------------------------------------------------
# 5. Async business execution follows the same contract.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_chain_executes_rewritten_document() -> None:
    document = """
    query AsyncLegacy {
      getProduct(sku: "SKU-KEY-1") {
        name
        skuCode
      }
    }
    """
    spy = AsyncRecordingResolver()
    outcome = await process_legacy_request_async(document, resolver=spy)

    assert not outcome.rejected_before_execution, outcome.validation_messages
    assert outcome.result is not None
    assert outcome.result.errors is None
    assert outcome.data == {
        "getProduct": {"name": "Mechanical Keyboard", "skuCode": "SKU-KEY-1"},
    }
    assert spy.calls == [
        ResolverCall("Query", "product", {"sku": "SKU-KEY-1"}),
        ResolverCall("Product", "title", {}),
        ResolverCall("Product", "sku", {}),
    ]


@pytest.mark.asyncio
async def test_async_chain_rejects_illegal_document_before_execution() -> None:
    spy = AsyncRecordingResolver()
    outcome = await process_legacy_request_async(
        "{ getCustomer { name } }", resolver=spy
    )

    assert outcome.rejected_before_execution
    assert outcome.result is None
    assert spy.calls == []
    assert any("customerId" in message for message in outcome.validation_messages)
