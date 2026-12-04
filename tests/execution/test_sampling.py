import asyncio
from time import perf_counter
from typing import List

from pytest import mark, raises

from graphql.execution import (
    FieldTimingSample,
    FieldTimingSampler,
    execute,
    execute_sync,
    on_field_timing,
)
from graphql.language import parse
from graphql.type import (
    GraphQLField,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
)


def describe_field_timing_sampling():
    def records_one_sample_per_resolved_field_with_response_path():
        samples: List[FieldTimingSample] = []
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {
                    "foo": GraphQLField(GraphQLString, resolve=lambda *_: "foo-value"),
                    "bar": GraphQLField(GraphQLString, resolve=lambda *_: "bar-value"),
                },
            )
        )

        result = execute_sync(
            schema,
            parse("{ foo bar }"),
            timing_sampler=on_field_timing(samples.append),
        )

        assert result == ({"foo": "foo-value", "bar": "bar-value"}, None)
        assert len(samples) == 2
        paths = [sample.path for sample in samples]
        assert paths == [["foo"], ["bar"]]
        for sample in samples:
            assert isinstance(sample, FieldTimingSample)
            assert sample.parent_type == "Query"
            assert sample.error is None
            assert sample.end >= sample.start
            assert sample.duration == sample.end - sample.start

    def keeps_distinct_paths_when_same_resolver_uses_aliases():
        samples: List[FieldTimingSample] = []

        def shared(_source, info):
            return f"value-{info.path.key}"

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"shared": GraphQLField(GraphQLString, resolve=shared)},
            )
        )

        result = execute_sync(
            schema,
            parse("{ a: shared b: shared }"),
            timing_sampler=on_field_timing(samples.append),
        )

        assert result == ({"a": "value-a", "b": "value-b"}, None)
        assert len(samples) == 2
        # The samples are bound to the response path, not to the Python function.
        assert [sample.path for sample in samples] == [["a"], ["b"]]
        # The schema field name is still recorded for both samples.
        assert [sample.field_name for sample in samples] == ["shared", "shared"]

    def records_exception_raised_by_sync_resolver_on_its_path():
        samples: List[FieldTimingSample] = []

        def fail(*_):
            raise RuntimeError("sync-boom")

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"foo": GraphQLField(GraphQLString, resolve=fail)},
            )
        )

        result = execute_sync(
            schema,
            parse("{ foo }"),
            timing_sampler=on_field_timing(samples.append),
        )

        assert result.data == {"foo": None}
        assert result.errors and result.errors[0].path == ["foo"]
        assert len(samples) == 1
        sample = samples[0]
        assert sample.path == ["foo"]
        assert isinstance(sample.error, RuntimeError)
        assert str(sample.error) == "sync-boom"
        assert sample.duration >= 0

    def samples_nested_fields_with_their_full_response_paths():
        samples: List[FieldTimingSample] = []
        child = GraphQLObjectType(
            "Child",
            {"name": GraphQLField(GraphQLString, resolve=lambda *_: "c1")},
        )
        source = type("Source", (), {"name": "c1"})()
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"child": GraphQLField(child, resolve=lambda *_: source)},
            )
        )

        result = execute_sync(
            schema,
            parse("{ x: child { n: name } y: child { name } }"),
            timing_sampler=on_field_timing(samples.append),
        )

        assert result.errors is None
        paths = sorted(tuple(sample.path) for sample in samples)
        assert paths == [
            ("x",),
            ("x", "n"),
            ("y",),
            ("y", "name"),
        ]
        name_paths = sorted(
            tuple(sample.path) for sample in samples if sample.field_name == "name"
        )
        assert name_paths == [("x", "n"), ("y", "name")]

    def does_not_attribute_nested_nonnull_failures_to_parent_resolver():
        samples: List[FieldTimingSample] = []

        def fail(*_):
            raise ValueError("nonnull-boom")

        child = GraphQLObjectType(
            "Child",
            {
                "name": GraphQLField(GraphQLString, resolve=lambda *_: "c1"),
                "bad": GraphQLField(GraphQLNonNull(GraphQLString), resolve=fail),
            },
        )
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"child": GraphQLField(child, resolve=lambda *_: object())},
            )
        )

        result = execute_sync(
            schema,
            parse("{ child { name bad } }"),
            timing_sampler=on_field_timing(samples.append),
        )

        # The non-null failure nulls the whole parent object.
        assert result.data == {"child": None}
        by_path = {tuple(sample.path): sample for sample in samples}
        assert by_path[("child",)].error is None
        assert isinstance(by_path[("child", "bad")].error, ValueError)
        assert by_path[("child", "name")].error is None

    def rejects_sampler_with_unsupported_type():
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"foo": GraphQLField(GraphQLString, resolve=lambda *_: "x")},
            )
        )
        with raises(TypeError, match="timing_sampler"):
            execute_sync(schema, parse("{ foo }"), timing_sampler=123)

    def accepts_sampler_object_implementing_protocol():
        class Recorder:
            def __init__(self):
                self.started = []
                self.ended = []

            def on_field_start(self, path, field_name, parent_type):
                self.started.append((path.as_list(), field_name, parent_type))

            def on_field_end(self, path, field_name, parent_type, start, end, error):
                self.ended.append((path.as_list(), field_name, parent_type, error))

        recorder = Recorder()
        assert isinstance(recorder, FieldTimingSampler)
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"foo": GraphQLField(GraphQLString, resolve=lambda *_: "x")},
            )
        )

        result = execute_sync(schema, parse("{ foo }"), timing_sampler=recorder)

        assert result.data == {"foo": "x"}
        assert recorder.started == [(["foo"], "foo", "Query")]
        assert recorder.ended[0][:3] == (["foo"], "foo", "Query")
        assert recorder.ended[0][3] is None

    def works_without_sampler_just_as_before():
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"foo": GraphQLField(GraphQLString, resolve=lambda *_: "x")},
            )
        )
        assert execute_sync(schema, parse("{ foo }")) == (
            {"foo": "x"},
            None,
        )
        assert execute_sync(schema, parse("{ foo }"), timing_sampler=None) == (
            {"foo": "x"},
            None,
        )

    @mark.asyncio
    async def measures_awaitable_resolver_until_it_resolves():
        samples: List[FieldTimingSample] = []

        async def slow(_source, _info):
            await asyncio.sleep(0.01)
            return "slow-value"

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"slow": GraphQLField(GraphQLString, resolve=slow)},
            )
        )

        result = await execute(
            schema,
            parse("{ slow }"),
            timing_sampler=on_field_timing(samples.append),
        )

        assert result == ({"slow": "slow-value"}, None)
        assert len(samples) == 1
        sample = samples[0]
        assert sample.path == ["slow"]
        assert sample.error is None
        assert sample.duration >= 0.009

    @mark.asyncio
    async def records_exception_raised_by_async_resolver_on_its_path():
        samples: List[FieldTimingSample] = []

        async def fail(*_):
            await asyncio.sleep(0.01)
            raise RuntimeError("async-boom")

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"foo": GraphQLField(GraphQLString, resolve=fail)},
            )
        )

        result = await execute(
            schema,
            parse("{ foo }"),
            timing_sampler=on_field_timing(samples.append),
        )

        assert result.data == {"foo": None}
        assert result.errors and result.errors[0].path == ["foo"]
        assert len(samples) == 1
        sample = samples[0]
        assert sample.path == ["foo"]
        assert isinstance(sample.error, RuntimeError)
        assert str(sample.error) == "async-boom"
        assert sample.duration >= 0.009

    @mark.asyncio
    async def gives_aliased_async_calls_their_own_path_samples():
        samples: List[FieldTimingSample] = []

        async def shared(_source, info):
            await asyncio.sleep(0.005)
            return f"value-{info.path.key}"

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"shared": GraphQLField(GraphQLString, resolve=shared)},
            )
        )

        result = await execute(
            schema,
            parse("{ a: shared b: shared }"),
            timing_sampler=on_field_timing(samples.append),
        )

        assert result == (
            {"a": "value-a", "b": "value-b"},
            None,
        )
        assert sorted(
            (tuple(sample.path), sample.field_name, sample.error) for sample in samples
        ) == [
            (("a",), "shared", None),
            (("b",), "shared", None),
        ]
        assert all(sample.duration >= 0.004 for sample in samples)

    @mark.asyncio
    async def samples_awaitable_fields_inside_object_lists_by_index():
        samples: List[FieldTimingSample] = []

        async def label(source, info):
            await asyncio.sleep(0.002)
            return f"label-{info.path.prev.key}"

        widget = GraphQLObjectType(
            "Widget",
            {"label": GraphQLField(GraphQLString, resolve=label)},
        )
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {
                    "items": GraphQLField(
                        GraphQLList(widget),
                        resolve=lambda *_: [object(), object()],
                    )
                },
            )
        )

        result = await execute(
            schema,
            parse("{ items { label } }"),
            timing_sampler=on_field_timing(samples.append),
        )

        assert result.errors is None
        paths = [tuple(sample.path) for sample in samples]
        assert ("items",) in paths
        assert ("items", 0, "label") in paths
        assert ("items", 1, "label") in paths
        label_samples = [sample for sample in samples if sample.field_name == "label"]
        assert all(sample.duration >= 0.0015 for sample in label_samples)

    def timing_values_are_monotonic_perf_counter_readings():
        before = perf_counter()
        samples: List[FieldTimingSample] = []
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"foo": GraphQLField(GraphQLString, resolve=lambda *_: "x")},
            )
        )
        execute_sync(
            schema,
            parse("{ foo }"),
            timing_sampler=on_field_timing(samples.append),
        )
        after = perf_counter()
        sample = samples[0]
        assert before <= sample.start <= sample.end <= after
