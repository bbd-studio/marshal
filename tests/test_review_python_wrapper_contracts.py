from textwrap import dedent

from marshal_core.review_python_wrapper_contracts import python_wrapper_observations


def test_python_wrapper_evidence_reads_inherited_child_replacement():
    project = dedent("""\
        from nodes import Base as Parent

        class Wrapper(Parent):
            pass

        def create(value):
            return None if value is None else Wrapper(value)
    """)
    dependency = dedent("""\
        class Base:
            def rebind(self, names):
                return [item.rebind(names) if item else None for item in self.children]
    """)
    sources = {"project.py": project, "src/nodes.py": dependency}
    locations = {"project.py": {7: "changed_line"}}

    def read(_, path):
        return sources.get(path, "").splitlines(keepends=True)

    assert python_wrapper_observations(locations, read) == [{
        "file": "project.py", "line": 7, "constructs": "Wrapper",
        "inherited_rewrites": [{
            "file": "src/nodes.py", "line": 3, "method": "Base.rebind",
            "expression": "item.rebind(names) if item else None",
        }],
    }]
    sources["project.py"] = project.replace("    pass", "    def rebind(self, names): return self")
    assert python_wrapper_observations(locations, read) == []
