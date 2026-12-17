"""Eval harness (docs/08): fixed YAML datasets in evals/data, scored field by field. No LLM judge.

Run `python -m evals.run` (offline RuleParser by default) and `python -m evals.make_cases` to regenerate
the template cases. Never tune prompts on evals/data/heldout.yaml.
"""
