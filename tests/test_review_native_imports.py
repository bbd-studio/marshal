from marshal_core.review_native_imports import NativeImportSpec, discover_native_imports


def test_new_eager_import_joins_operator_reads_to_pinned_cpu_registry():
    patch = ("diff --git a/run.py b/run.py\n--- a/run.py\n+++ b/run.py\n"
             "@@ -1 +1 @@\n-pass\n+import worker\n")
    namespace = "torch.ops._C"
    trees = {
        "base": {"run.py": "pass\n"},
        "head": {
            "run.py": "import worker\n",
            "worker.py": 'CURRENT = torch.ops._C.gpu_only.default\n',
            "cpu.cpp": ('TORCH_LIBRARY(_C, ops) { ops.def("normal() -> ()");\n// ops.def("gpu_only() -> ()");\n}\n'
                        'TORCH_LIBRARY(_Other, ops) { ops.def("gpu_only() -> ()"); }'),
            "gpu.cpp": 'TORCH_LIBRARY(_C, ops) { ops.def("normal() -> ()"); ops.def("gpu_only() -> ()"); }',
        },
    }
    spec = NativeImportSpec(environment="cpu", namespace=namespace,
                            registry_paths=["cpu.cpp"], reference_paths=["gpu.cpp"])

    def scan():
        return discover_native_imports(
            patch, "org/app", "base", "head", {}, spec,
            tracked=lambda repo, rev: trees[rev], read=lambda repo, rev, file: trees[rev][file],
            search=lambda repo, rev, terms: [
                file for file, code in trees[rev].items() if file.endswith(".py") and any(term in code for term in terms)
            ],
        )

    rows, excerpts = scan()
    row, = rows
    assert (row.anchor_path, row.target_path, row.missing_symbols) == ("run.py", "worker.py", ["gpu_only"])
    assert {"run.py", "worker.py", "gpu.cpp"} == {item.path for item in excerpts}
    trees["base"]["run.py"] = "import worker as already_loaded\n"
    assert scan() == ([], [])
    trees["base"]["run.py"] = "pass\n"
    trees["head"]["worker.py"] = ('if hasattr(torch.ops._C, "gpu_only"):\n'
                                   '    CURRENT = torch.ops._C.gpu_only.default\n')
    assert scan() == ([], [])
    trees["head"]["worker.py"] = 'CURRENT = torch.ops._C.gpu_only.default\n'
    patch = patch.replace("+1 @@", "+2 @@").replace("+import worker", "+    import worker")
    trees["head"]["run.py"] = "try:\n    import worker\nexcept AttributeError:\n    pass\n"
    assert scan() == ([], [])
    trees["head"]["run.py"] = trees["head"]["run.py"].replace("AttributeError", "ImportError")
    assert len(scan()[0]) == 1
