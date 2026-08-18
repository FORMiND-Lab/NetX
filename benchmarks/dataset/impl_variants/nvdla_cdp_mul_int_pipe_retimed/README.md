# NVDLA multiplier pipeline retiming variant

This implementation keeps the top-level ready/valid control identical to the
reference source. Only `nvdla_cdp_mul_int_pipe_arith` is changed.

Reference state transition:

```text
if (load) result_q <= signed(a) * signed(b);
output = result_q[7:0];
```

Retimed state transition:

```text
if (load) begin
  a_q <= a;
  b_q <= b;
end
output = (signed(a_q) * signed(b_q))[7:0];
```

Both input registers reset to zero and hold when `load` is false. Therefore
the output data also remains cycle-for-cycle equal during invalid or stalled
cycles, not only on valid transactions.
