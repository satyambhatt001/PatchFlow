# broken-shop (demo)

A tiny cart with a planted bug: `apply_discount` subtracts the percent as a flat
amount, so a 10% discount on $200 gives $190 instead of $180.
`tests/test_cart.py::test_total_with_discount` fails. PatchFlow should trace it
through `Cart.total` into `pricing.apply_discount`, fix it, and add a regression test.
