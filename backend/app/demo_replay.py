"""Replay mode for the demo: a recorded agent session for broken-shop, so the pipeline,
sandbox and verification run for real without an API key. Turn on with
SELFHEAL_DEMO_REPLAY=true. The dashboard labels these runs as replays."""
import time

from .llm import ScriptedLLM

STEPS = [
    {"tool": "read_file", "input": {"path": "tests/test_cart.py"},
     "say": "The failing test expects 10% off $200 to be $180. Cart.total delegates to apply_discount, so I'll start there."},
    {"tool": "read_file", "input": {"path": "shop/pricing.py"}},
    {"tool": "search_code", "input": {"pattern": r"apply_discount\("},
     "say": "apply_discount subtracts `percent` as a flat amount: 200 - 10 = 190. Checking other callers before changing it."},
    {"tool": "edit_file", "input": {"path": "shop/pricing.py",
                                    "old": "    return to_money(price - percent)",
                                    "new": "    return to_money(price * (Decimal(100) - percent) / Decimal(100))"},
     "say": "Root cause confirmed. Fixing it to take a percentage of the price."},
    {"tool": "write_test", "input": {"path": "tests/test_selfheal_discount.py", "content":
        '"""Regression test added by PatchFlow."""\nfrom decimal import Decimal\n\nimport pytest\n\n'
        "from shop.pricing import apply_discount\n\n\n"
        "@pytest.mark.parametrize(\"price,percent,expected\", [\n"
        "    (\"50.00\", 20, \"40.00\"),\n    (\"19.99\", 15, \"16.99\"),\n    (\"10.00\", 0, \"10.00\"),\n"
        "    (\"10.00\", 100, \"0.00\"),\n])\n"
        "def test_discount_is_a_percentage_of_the_price(price, percent, expected):\n"
        "    assert apply_discount(Decimal(price), percent) == Decimal(expected)\n"},
     "say": "Pinning the behavior with a regression test that fails on the old code."},
    {"tool": "run_tests", "input": {"tests": ["tests/test_cart.py::test_total_with_discount",
                                              "tests/test_selfheal_discount.py"]}},
    {"tool": "run_tests", "input": {}},
    {"tool": "finish", "input": {
        "fixed": True,
        "root_cause": "pricing.apply_discount subtracted the discount percent as a flat currency amount "
                      "(200 - 10 = 190) instead of taking that percentage of the price.",
        "summary": "Compute discounted price as price × (100 − percent) / 100, keeping the existing rounding.",
        "regression_test": "tests/test_selfheal_discount.py"}},
]


class SlowReplay(ScriptedLLM):
    def __init__(self, delay: float = 1.2):
        super().__init__(STEPS)
        self.delay = delay

    def chat(self, system, messages, tools):
        time.sleep(self.delay)  # pace it like a live model so the dashboard is watchable
        return super().chat(system, messages, tools)
