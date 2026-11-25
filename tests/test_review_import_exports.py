from marshal_core.review_import_context import ImportRemovalSpec
from marshal_core.review_import_exports import discover_removed_exports


def test_export_removal_preserves_aliases_and_explicit_imports_outside_all():
    patch = ("diff --git a/src/pkg/api.py b/src/pkg/api.py\n--- a/src/pkg/api.py\n+++ b/src/pkg/api.py\n"
             "@@ -1,3 +1,2 @@\n-def legacy(): pass\n")
    trees = {
        ("org/pkg", "base"): {
            "src/pkg/api.py": "def legacy(): pass\ndef compatible(): pass\ndef public(): pass\n",
        },
        ("org/pkg", "head"): {
            "src/pkg/api.py": "from .helpers import new as compatible\ndef public(): pass\n__all__ = []\n",
            "src/pkg/helpers.py": "def new(): pass\n",
        },
        ("org/consumer", "pin"): {
            "src/use.py": "from pkg.api import legacy, compatible, public\n",
            "src/guarded.py": "try:\n    from pkg.api import legacy\nexcept ImportError:\n    pass\n",
        },
    }

    def scan():
        return discover_removed_exports(
            patch, "org/pkg", "base", "head", {"org/consumer": "pin"}, ImportRemovalSpec(include_exports=True),
            tracked=lambda repo, rev: trees[repo, rev],
            read=lambda repo, rev, path: trees[repo, rev][path],
            search=lambda repo, rev, terms: [
                path for path, body in trees[repo, rev].items() if any(term in body for term in terms)
            ],
        )

    candidates, sources = scan()
    assert [(row.module, row.member, row.caller_path) for row in candidates] == [("pkg.api", "legacy", "src/use.py")]
    assert [row.role for row in sources] == ["base", "head", "dependency"]
    head = trees["org/pkg", "head"]["src/pkg/api.py"]
    for fallback in ("def __getattr__(name): return lookup(name)\n",
                     "setattr(sys.modules[__name__], 'legacy', compatible)\n"):
        trees["org/pkg", "head"]["src/pkg/api.py"] = head + fallback
        assert scan() == ([], [])
