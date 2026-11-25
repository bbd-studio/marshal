from marshal_core.review_call_context import CallCompatibilitySpec, discover_call_compatibility


def test_call_compatibility_follows_a_pinned_public_constructor_and_skips_shadowing():
    patch = ("diff --git a/lib/impl.py b/lib/impl.py\n--- a/lib/impl.py\n+++ b/lib/impl.py\n"
             "@@ -1,2 +1,2 @@\n class Client:\n"
             "-    def __init__(self, *, app=None): pass\n+    def __init__(self): pass\n")
    facade = "from .impl import *\n"
    trees = {
        ("org/lib", "base"): {
            "lib/__init__.py": facade,
            "lib/impl.py": '__all__ = ["Client"]\nclass Client:\n    def __init__(self, *, app=None): pass\n',
        },
        ("org/lib", "head"): {
            "lib/__init__.py": facade,
            "lib/impl.py": '__all__ = ["Client"]\nclass Client:\n    def __init__(self): pass\n',
        },
        ("org/consumer", "pin"): {
            "src/adapter.py": (
                "try:\n    import lib as library\nexcept ImportError:\n    raise RuntimeError('requires lib')\n"
                "class Adapter(library.Client):\n"
                "    def __init__(self):\n"
                "        super().__init__(app=None)\n"
                "def other(library):\n    library.Client(app=None)\n"
            ),
        },
    }

    candidates, excerpts = discover_call_compatibility(
        patch, "org/lib", "base", "head", {"org/consumer": "pin"}, CallCompatibilitySpec(),
        tracked=lambda repo, rev: trees[repo, rev],
        read=lambda repo, rev, path: trees[repo, rev][path],
        search=lambda repo, rev, terms: [
            path for path, text in trees[repo, rev].items() if any(term in text for term in terms)
        ],
    )
    assert [(item.callable, item.keywords, item.caller_path, item.line) for item in candidates] == [
        ("lib.Client", ["app"], "src/adapter.py", 7),
    ]
    assert any(item.repository == "org/consumer" and item.paths == ["lib/impl.py"] for item in excerpts)


def test_call_compatibility_follows_forwarded_kwargs_but_skips_unmodeled_changes():
    patch = ("diff --git a/lib/api.py b/lib/api.py\n--- a/lib/api.py\n+++ b/lib/api.py\n"
             "@@ -1,2 +1,2 @@\n class Client:\n"
             "-    def __init__(self, *, flag=None): pass\n+    def __init__(self): pass\n")
    borrower = (
        "from lib.api import Client\n"
        "class Default(Client):\n"
        "    def __init__(self, **kwargs):\n"
        "        kwargs.setdefault('flag', None)\n"
        "        super().__init__(**kwargs)\n"
        "if TYPE_CHECKING:\n"
        "    Adapter = Client\n"
        "else:\n"
        "    Adapter = Default\n"
        "class Wrapper(Adapter):\n"
        "    pass\n"
        "Wrapper()\n"
    )
    trees = {
        ("org/lib", "base"): {"lib/api.py": "class Client:\n    def __init__(self, *, flag=None): pass\n"},
        ("org/lib", "head"): {"lib/api.py": "class Client:\n    def __init__(self): pass\n"},
        ("org/consumer", "pin"): {"use.py": borrower},
    }

    def scan():
        return discover_call_compatibility(
            patch, "org/lib", "base", "head", {"org/consumer": "pin"}, CallCompatibilitySpec(),
            tracked=lambda repo, rev: trees[repo, rev], read=lambda repo, rev, path: trees[repo, rev][path],
            search=lambda repo, rev, terms: [
                path for path, text in trees[repo, rev].items() if any(term in text for term in terms)
            ],
        )[0]

    item, = scan()
    assert (item.callable, item.keywords, item.line, item.forwarding_lines) == ("lib.api.Client", ["flag"], 12, [5])
    trees["org/consumer", "pin"]["use.py"] = borrower.replace(
        "kwargs.setdefault('flag', None)", "kwargs.pop('flag', None)",
    )
    assert scan() == []
