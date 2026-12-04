Sampling field timings
----------------------

.. currentmodule:: graphql

Sometimes you want to know how long the resolution of the individual fields
takes, e.g. for monitoring or tracing. GraphQL-core supports this with a
*timing sampler* that you can pass to the :func:`execute`,
:func:`execute_sync`, :func:`graphql` and :func:`graphql_sync` functions.

A timing sampler is either a simple callback function or an object that
implements the :class:`~graphql.execution.FieldTimingSampler` protocol. The
easiest way to create a sampler from a callback is
:func:`~graphql.execution.on_field_timing`::

    from graphql import graphql_sync
    from graphql.execution import on_field_timing

    samples = []
    result = graphql_sync(
        schema, query, timing_sampler=on_field_timing(samples.append)
    )
    for sample in samples:
        print(sample.path, sample.field_name, sample.duration, sample.error)

Each resolved field produces exactly one
:class:`~graphql.execution.FieldTimingSample`. It contains the response
``path`` of the field, the schema ``field_name``, the name of the
``parent_type``, the ``start`` and ``end`` timestamps (measured with
:func:`time.perf_counter`), the resulting ``duration`` in seconds, and the
``error`` raised by the resolver if there was one.

Sampling is driven by the execution engine rather than by wrapping resolver
functions, so it is bound to the actual response path. This has two useful
properties:

- Synchronous results, awaitable results and exceptions all create a sample
  with the same shape. For awaitable resolvers, the timer keeps running until
  the awaited value is available; exceptions are captured in the ``error``
  field of the sample.
- When the same resolver is requested through two aliases, the two
  invocations are sampled separately because each alias has its own response
  path::

      result = graphql_sync(
          schema,
          "{ a: slow b: slow }",
          timing_sampler=on_field_timing(samples.append),
      )
      # samples contains one entry for the path ['a'] and another one for
      # the path ['b'], even though both use the same 'slow' resolver.

If you need more control, you can pass any object with ``on_field_start``
and ``on_field_end`` methods instead of a callback. Passing a sampler is
optional; without one, execution behaves exactly as before and takes no
timing measurements.
