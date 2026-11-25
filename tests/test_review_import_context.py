from marshal_core.review_import_context import ImportTraceSpec, discover_import_context


def test_trace_changed_import_through_package_initializer_and_local_dependency():
    patch = (
        "diff --git a/tests/check.py b/tests/check.py\n--- a/tests/check.py\n+++ b/tests/check.py\n"
        "@@ -1 +1 @@\n-pass\n+from app.work import go\n"
    )
    trees = {
        ("org/app", "head"): {
            "tests/check.py": "from app.work import go\n",
            "app/__init__.py": (
                "if TYPE_CHECKING or not platform.is_accelerated():\n"
                "    from .setup import prepare\n"
                "else:\n"
                "    from .alternate import prepare\n"
            ),
            "app/work.py": "def go(): pass\n",
            "app/setup.py": "from external.worker import boot\n",
            "app/alternate.py": "from external.worker import boot\n",
            "app/lazy.py": "def maybe():\n    from external.worker import boot\n",
            "app/stub.py": "if TYPE_CHECKING:\n    from external.worker import boot\n",
        },
        ("org/dep", "pin"): {"src/external/worker.py": "ACTIVE = native_ops.CPU_OPERATION\n"},
    }

    def search(repo, rev, terms):
        return [path for path, source in trees[repo, rev].items() if any(term in source for term in terms)]

    excerpts = discover_import_context(
        patch, "org/app", "head", {"org/dep": "pin"},
        ImportTraceSpec(anchors=["CPU_OPERATION"], conditions={"platform.is_accelerated()": False}),
        tracked=lambda repo, rev: trees[repo, rev],
        read=lambda repo, rev, path: trees[repo, rev][path], search=search,
    )
    assert [item.path for item in excerpts] == [
        "tests/check.py", "app/__init__.py", "app/setup.py", "src/external/worker.py",
    ]
    assert all(item.paths == ["tests/check.py"] for item in excerpts)
    assert (excerpts[-1].role, excerpts[-1].repository, excerpts[-1].revision) == ("dependency", "org/dep", "pin")
