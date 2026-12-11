"""Building blocks for the tracer workload explorer.

The comparison oracle (oracle.py) decides whether a candidate build is slower or faster than a
baseline from a pair of pyperf result files, and refuses to give a verdict when the measurement
itself looks contaminated.
"""
