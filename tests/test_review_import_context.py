from marshal_core.review_import_context import (
    ImportRemovalSpec, ImportTraceSpec, discover_import_context, discover_removed_imports,
)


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


def test_removed_imports_find_an_unchanged_consumer_and_skip_supported_fallbacks():
    patch = (
        "diff --git a/python/app/old.py b/python/app/old.py\n"
        "deleted file mode 100644\n--- a/python/app/old.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 1\n"
    )
    trees = {
        ("org/app", "base"): {"python/app/old.py": "x = 1\n"},
        ("org/app", "head"): {
            "python/app/new.py": "x = 1\n",
            "python/app/optional.py": "try:\n    from .old import x\nexcept ImportError:\n    from .new import x\n",
        },
        ("org/consumer", "pin"): {
            "src/consumer/main.py": "from app.old import x\n",
            "src/consumer/conditional.py": "if platform.gpu:\n    from app.old import x\n",
            "src/consumer/types.py": "if TYPE_CHECKING:\n    from app.old import x\n",
        },
    }

    def detect():
        return discover_removed_imports(
            patch, "org/app", "base", "head", {"org/consumer": "pin"}, ImportRemovalSpec(),
            tracked=lambda repo, rev: trees[repo, rev],
            read=lambda repo, rev, path: trees[repo, rev][path],
            search=lambda repo, rev, terms: [
                path for path, source in trees[repo, rev].items() if any(term in source for term in terms)
            ],
        )

    findings, sources = detect()
    assert [(f.module, f.caller_repository, f.caller_path, f.line) for f in findings] == [
        ("app.old", "org/consumer", "src/consumer/main.py", 1),
    ]
    assert [item.role for item in sources] == ["dependency", "base"]
    assert all(item.paths == ["python/app/old.py"] for item in sources)
    trees["org/app", "head"]["python/app/old/__init__.py"] = "from app.new import x\n"
    assert detect() == ([], [])


def test_added_import_can_use_history_to_confirm_a_previously_removed_module():
    patch = ("diff --git a/app/run.py b/app/run.py\n--- a/app/run.py\n+++ b/app/run.py\n"
             "@@ -1 +1,2 @@\n+from .old import start\n print('starting')\n")
    trees = {
        "base": {"app/run.py": "print('starting')\n"},
        "head": {"app/run.py": "from .old import start\nprint('starting')\n"},
        "former": {"app/old.py": "def start(): pass\n"},
    }
    candidates, excerpts = discover_removed_imports(
        patch, "org/app", "base", "head", {}, ImportRemovalSpec(),
        tracked=lambda _, rev: trees[rev], read=lambda _, rev, path: trees[rev][path],
        search=lambda *_: [], history=lambda name: ("former", "app/old.py") if name == "app.old" else None,
    )
    candidate, = candidates
    assert (candidate.anchor_path, candidate.removed_path, candidate.former_revision) == (
        "app/run.py", "app/old.py", "former",
    )
    assert [item.role for item in excerpts] == ["head", "history"]
