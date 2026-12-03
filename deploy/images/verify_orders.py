"""Example trusted verifier carried in an image, outside the candidate snapshot."""
import sys

sys.path.insert(0, "/workspace")
from orders import total  # noqa: E402


try:
    empty = total(None)
except TypeError as exc:
    if "'NoneType' object is not iterable" not in str(exc):
        raise
    raise SystemExit("FACTORY_BASE_FAILURE: missing order item list") from exc

assert empty == 0, "A missing item list must have total 0"
assert total([2, 3]) == 5, "Existing two-item totals must remain unchanged"
assert total([1, 3, 9]) == 13, "Existing multi-item totals must remain unchanged"
print("Trusted order checks passed")
