# Two-stage NVDLA integer multiplier

This variant adds a second elastic pipeline stage. Stage 0 stores operands and
stage 1 stores the low eight product bits. The formal recipe inserts a matching
one-entry elastic output buffer after the one-stage specification, allowing
cycle-accurate comparison under arbitrary downstream backpressure.
