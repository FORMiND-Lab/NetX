"""NetX agentic API: session + atomic operations over netlists.

The package exposes the symbolic machinery of netx (simulation, truncated
polynomial rewriting, interpolation, linear/comparator fitting, predicate
search, e-graph minimization, CEC) as stateless-looking *atomic operations*
on a stateful Session, with JSON-serializable inputs and outputs.  Any agent
(an LLM tool-use loop, an MCP client, or a shell-driven sub-agent) can
compose them into a solving strategy.
"""

from .session import Session
from .ops import OPS, run_op

__all__ = ["Session", "OPS", "run_op"]
