"""Agent Economy Lab - M1 simulation + M2 agent + M3 evaluation + M4 replay UI + v0.5 c-v2 polish.

Layering (dependencies point downwards only):

    cli / evaluation / inspect_diff / reporting / runner
            |
         engine  --------  scenarios  ->  world   (private to the simulator)
   ======================== wall (AST-tested) ========================
    strategies (A, B, C)  ->  tools, llm  ->  ordering, models, config
                              (public, strategy-visible; C talks to a model adapter:
                               offline mock by default, live only when asked)
"""

__version__ = "0.5.0"
