import pytest

from marshal_core.review_yarn_lock import yarn_classic_registry_pin


LOCK = """\
# yarn lockfile v1

"@demo/loader@^2.0.0", "@demo/loader@~2.1.0":
  version "2.1.4"
  resolved "https://registry.yarnpkg.com/@demo/loader/-/loader-2.1.4.tgz#2db9"
  integrity sha512-example
  dependencies:
    chain "^3"
"""


@pytest.mark.parametrize("declaration", ["^2.0.0", "~2.1.0"])
def test_yarn_classic_pin_retains_exact_registry_archive(declaration):
    assert yarn_classic_registry_pin(LOCK, package="@demo/loader", declaration=declaration) == (
        "2.1.4", 4, "sha512-example",
    )


def test_yarn_classic_pin_rejects_duplicate_descriptors():
    repeated = LOCK + '\n"@demo/loader@^2.0.0":\n  version "2.1.5"\n'
    with pytest.raises(ValueError, match="duplicate Yarn classic lock descriptor"):
        yarn_classic_registry_pin(repeated, package="@demo/loader", declaration="^2.0.0")


def test_yarn_classic_pin_rejects_an_unrelated_archive():
    wrong = LOCK.replace("loader-2.1.4.tgz", "different-2.1.4.tgz")
    with pytest.raises(ValueError, match="HTTPS npm archive"):
        yarn_classic_registry_pin(wrong, package="@demo/loader", declaration="^2.0.0")
