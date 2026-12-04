"""Tests for the different scheduling semantics of queries and mutations.

Top level fields of a query are resolved concurrently, while top level fields
of a mutation are resolved serially. Both operations must still return their
response fields in the order in which they were declared, regardless of the
order in which their resolvers actually complete. A failing field may only
stop the execution of the remaining top level fields of a mutation; for a
query, all fields have already been dispatched.

These tests use the same schema for both operation types on purpose: the
executor must select the scheduling rules based on the operation type and
must not leak the rules of one operation type into the other.
"""

import asyncio
from gc import collect
from typing import Any, Dict, List

from pytest import mark

from graphql.execution import execute
from graphql.language import parse
from graphql.type import (
    GraphQLField,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
)


class Recorder:
    """Record resolver scheduling events and the maximum concurrency."""

    def __init__(self) -> None:
        self.events: List[str] = []
        self.active = 0
        self.max_active = 0

    def start(self, name: str) -> None:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.events.append(f"{name}:start")

    def end(self, name: str) -> None:
        self.active -= 1
        self.events.append(f"{name}:end")

    def fail(self, name: str) -> None:
        self.active -= 1
        self.events.append(f"{name}:fail")


def make_schema(fields: Dict[str, GraphQLField]) -> GraphQLSchema:
    """Create a schema using the same fields for queries and mutations."""
    return GraphQLSchema(
        query=GraphQLObjectType("Query", fields),
        mutation=GraphQLObjectType("Mutation", fields),
    )


def recording_resolver(name: str, *, fail: bool = False) -> Any:
    """Create a resolver that records its scheduling events."""

    async def resolve(_root: Any, info: Any) -> str:
        recorder: Recorder = info.context
        recorder.start(name)
        await settle()
        if fail:
            recorder.fail(name)
            raise RuntimeError(f"{name} failed")
        recorder.end(name)
        return name

    return resolve


def gated_resolver(name: str, gate: asyncio.Event) -> Any:
    """Create a resolver that records events and waits for a gate."""

    async def resolve(_root: Any, info: Any) -> str:
        recorder: Recorder = info.context
        recorder.start(name)
        await gate.wait()
        recorder.end(name)
        return name

    return resolve


async def settle(turns: int = 8) -> None:
    """Give the event loop a bounded number of turns to schedule tasks."""
    for _ in range(turns):
        await asyncio.sleep(0)


def immediate_resolver(name: str) -> Any:
    """Create an asynchronous resolver that completes without suspending."""

    async def resolve(_root: Any, info: Any) -> str:
        recorder: Recorder = info.context
        recorder.start(name)
        recorder.end(name)
        return name

    return resolve


def describe_query_and_mutation_scheduling_contracts():
    @mark.asyncio
    async def runs_query_fields_concurrently_but_mutation_fields_serially():
        names = ["first", "second", "third"]
        fields = {
            name: GraphQLField(GraphQLString, resolve=recording_resolver(name))
            for name in names
        }
        schema = make_schema(fields)

        recorder = Recorder()
        result = await execute(
            schema,
            parse("{ first second third }"),
            context_value=recorder,
        )
        assert result == (
            {"first": "first", "second": "second", "third": "third"},
            None,
        )
        # All query fields are dispatched before any of them completes.
        assert recorder.events[:3] == [
            "first:start",
            "second:start",
            "third:start",
        ]
        assert recorder.max_active > 1

        recorder = Recorder()
        result = await execute(
            schema,
            parse("mutation { first second third }"),
            context_value=recorder,
        )
        assert result == (
            {"first": "first", "second": "second", "third": "third"},
            None,
        )
        # Each mutation field starts only after the previous one has finished.
        assert recorder.events == [
            "first:start",
            "first:end",
            "second:start",
            "second:end",
            "third:start",
            "third:end",
        ]
        assert recorder.max_active == 1

    @mark.asyncio
    @mark.filterwarnings("ignore:.* was never awaited:RuntimeWarning")
    async def returns_query_fields_in_declaration_order_when_completion_order_differs():
        first_gate = asyncio.Event()
        second_gate = asyncio.Event()
        log: List[str] = []

        async def resolve_first(_root: Any, _info: Any) -> str:
            log.append("first:start")
            await first_gate.wait()
            log.append("first:end")
            return "first"

        async def resolve_second(_root: Any, _info: Any) -> str:
            log.append("second:start")
            await second_gate.wait()
            log.append("second:end")
            return "second"

        async def resolve_third(_root: Any, _info: Any) -> str:
            # The last declared field completes first and releases the others.
            log.append("third:start")
            first_gate.set()
            second_gate.set()
            log.append("third:end")
            return "third"

        schema = make_schema(
            {
                "first": GraphQLField(GraphQLString, resolve=resolve_first),
                "second": GraphQLField(GraphQLString, resolve=resolve_second),
                "third": GraphQLField(GraphQLString, resolve=resolve_third),
            }
        )

        try:
            result = await asyncio.wait_for(
                execute(schema, parse("{ first second third }")), 1.0
            )
        finally:
            # Release the gates even if the executor did not run the fields
            # concurrently, so no coroutine is left pending forever.
            first_gate.set()
            second_gate.set()

        assert result == (
            {"first": "first", "second": "second", "third": "third"},
            None,
        )
        # The data fields must be ordered as declared, not by completion.
        assert result.data is not None
        assert list(result.data) == ["first", "second", "third"]
        # The third field indeed completed before the first two.
        assert log.index("third:end") < log.index("first:end")
        assert log.index("third:end") < log.index("second:end")

    @mark.asyncio
    async def query_dispatches_all_fields_before_a_gate_opens_but_mutation_does_not():
        # A query must start its second field while the first one is still
        # pending; a mutation must not. Using an unopened gate makes the
        # ordering observable without any timing assumptions.
        gate = asyncio.Event()
        fields = {
            "first": GraphQLField(GraphQLString, resolve=gated_resolver("first", gate)),
            "second": GraphQLField(GraphQLString, resolve=immediate_resolver("second")),
        }
        schema = make_schema(fields)

        query_recorder = Recorder()
        query_task = asyncio.ensure_future(
            execute(
                schema,
                parse("{ first second }"),
                context_value=query_recorder,
            )
        )
        try:
            await settle()
            assert query_recorder.events == [
                "first:start",
                "second:start",
                "second:end",
            ]
        finally:
            gate.set()
        query_result = await query_task
        assert query_result == ({"first": "first", "second": "second"}, None)
        assert query_recorder.events == [
            "first:start",
            "second:start",
            "second:end",
            "first:end",
        ]

        gate = asyncio.Event()
        fields = {
            "first": GraphQLField(GraphQLString, resolve=gated_resolver("first", gate)),
            "second": GraphQLField(GraphQLString, resolve=immediate_resolver("second")),
        }
        schema = make_schema(fields)

        mutation_recorder = Recorder()
        mutation_task = asyncio.ensure_future(
            execute(
                schema,
                parse("mutation { first second }"),
                context_value=mutation_recorder,
            )
        )
        try:
            await settle()
            # The mutation must not start its second field before the first one
            # has finished.
            assert mutation_recorder.events == ["first:start"]
        finally:
            # Release the gate even if the assertion fails so that the pending
            # task can be cancelled cleanly instead of hanging the test suite.
            gate.set()
        mutation_result = await mutation_task
        assert mutation_result == ({"first": "first", "second": "second"}, None)
        assert mutation_recorder.events == [
            "first:start",
            "first:end",
            "second:start",
            "second:end",
        ]


def describe_failure_propagation_contracts():
    @mark.asyncio
    async def queries_and_mutations_continue_after_a_nullable_field_error():
        fields = {
            "okBefore": GraphQLField(
                GraphQLString, resolve=recording_resolver("okBefore")
            ),
            "boom": GraphQLField(
                GraphQLString, resolve=recording_resolver("boom", fail=True)
            ),
            "okAfter": GraphQLField(
                GraphQLString, resolve=recording_resolver("okAfter")
            ),
        }
        schema = make_schema(fields)

        expected_errors = [
            {
                "message": "boom failed",
                "locations": [(1, 12)],
                "path": ["boom"],
            }
        ]

        query_recorder = Recorder()
        result = await execute(
            schema,
            parse("{ okBefore boom okAfter }"),
            context_value=query_recorder,
        )
        assert result == (
            {"okBefore": "okBefore", "boom": None, "okAfter": "okAfter"},
            expected_errors,
        )
        # The sibling fields of a query are unaffected by the error.
        assert "okBefore:end" in query_recorder.events
        assert "okAfter:end" in query_recorder.events

        mutation_recorder = Recorder()
        result = await execute(
            schema,
            parse("mutation { okBefore boom okAfter }"),
            context_value=mutation_recorder,
        )
        assert result == (
            {"okBefore": "okBefore", "boom": None, "okAfter": "okAfter"},
            [dict(expected_errors[0], locations=[(1, 21)])],
        )
        # A mutation continues serially after a nullable error.
        assert mutation_recorder.events == [
            "okBefore:start",
            "okBefore:end",
            "boom:start",
            "boom:fail",
            "okAfter:start",
            "okAfter:end",
        ]

    @mark.asyncio
    @mark.filterwarnings("ignore:.* was never awaited:RuntimeWarning")
    async def non_null_errors_stop_mutations_but_not_already_dispatched_queries():
        fields = {
            "first": GraphQLField(
                GraphQLNonNull(GraphQLString),
                resolve=recording_resolver("first", fail=True),
            ),
            "second": GraphQLField(GraphQLString, resolve=recording_resolver("second")),
            "third": GraphQLField(GraphQLString, resolve=recording_resolver("third")),
        }
        schema = make_schema(fields)

        query_recorder = Recorder()
        result = await execute(
            schema,
            parse("{ first second third }"),
            context_value=query_recorder,
        )
        assert result.data is None
        assert isinstance(result.errors, list)
        assert len(result.errors) == 1
        assert result.errors[0].message == "first failed"
        assert result.errors[0].path == ["first"]
        # A query dispatches all its top level fields before any of them is
        # awaited, so the siblings of the failing field have been started.
        assert "second:start" in query_recorder.events
        assert "third:start" in query_recorder.events
        assert "first:start" in query_recorder.events
        # The query also built coroutines that were never awaited because of
        # the propagated non-null error; release them before collecting.
        del result
        collect()

        mutation_recorder = Recorder()
        result = await execute(
            schema,
            parse("mutation { first second third }"),
            context_value=mutation_recorder,
        )
        assert result.data is None
        assert isinstance(result.errors, list)
        assert len(result.errors) == 1
        assert result.errors[0].message == "first failed"
        assert result.errors[0].path == ["first"]
        # A serial mutation must not start any further field after the error.
        # Note that the resolver of a later field may have been turned into a
        # coroutine object while the executor was building the chain, but it
        # must never have been entered.
        assert mutation_recorder.events == ["first:start", "first:fail"]
        # The executor built (but never entered) the coroutines of the
        # remaining fields. Drop the result so their tracebacks release the
        # pending coroutines, then collect them while the warning filter is
        # still active.
        del result
        collect()

    @mark.asyncio
    async def a_failed_query_field_does_not_switch_the_executor_to_serial_mode():
        # A query must retain its concurrent semantics even when one of its
        # fields fails; the failure must not be mistaken for a mutation.
        fields = {
            "first": GraphQLField(
                GraphQLString, resolve=recording_resolver("first", fail=True)
            ),
            "second": GraphQLField(GraphQLString, resolve=recording_resolver("second")),
        }
        schema = make_schema(fields)

        recorder = Recorder()
        result = await execute(
            schema,
            parse("{ first second }"),
            context_value=recorder,
        )
        assert result.data == {"first": None, "second": "second"}
        assert isinstance(result.errors, list)
        assert [error.path for error in result.errors] == [["first"]]
        assert "second:end" in recorder.events
        assert recorder.max_active > 1
