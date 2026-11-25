import subprocess

from marshal_core.review_git import review_git
from marshal_core.review_git_flow import git_state_sources


def test_state_source_follows_the_writer_into_an_unchanged_provider(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True)

    git("init", "-q")
    provider = tmp_path / "provider.py"
    provider.write_text(
        "class Provider:\n    def members(self):\n        return self.live_nodes\n\n"
        "class Unrelated:\n    def members(self):\n        return {'unrelated'}\n\n"
        "class Sink:\n    def update(self, eligible):\n        self.consumer.apply(allowed=eligible)\n"
    )
    controller = tmp_path / "controller.py"
    unchanged = (
        "from provider import Provider, Sink\n\n"
        "class Controller:\n"
        "    def __init__(self):\n        self.state = set()\n        self.provider = Provider()\n        self.sink = Sink()\n"
        "    def recompute(self):\n        self.state = self.provider.members()\n"
        "    def publish(self):\n"
    )
    controller.write_text(unchanged + "        self.sink.update()\n")
    another = tmp_path / "other.txt"
    another.write_text("preexisting documentation\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "before")
    controller.write_text(unchanged + "        self.sink.update(eligible=self.state)\n")
    another.write_text("unrelated change\n")
    git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qam", "after")
    head = git("rev-parse", "HEAD").strip()
    provider.write_text("uncommitted version\n")

    findings = git_state_sources(tmp_path, git("diff", "HEAD^", "HEAD"), head, byte_limit=6000)
    assert [item.path for item in findings] == ["controller.py", "provider.py", "provider.py"]
    assert all(item.revision == head and item.paths == ["controller.py"] for item in findings)
    assert "self.provider.members()" in findings[0].text
    assert "self.live_nodes" in findings[1].text
    assert "unrelated" not in findings[1].text
    assert "self.consumer.apply(allowed=eligible)" in findings[2].text

    class Model:
        name = "mock"
        calls = 0

        def complete(self, system, user, max_tokens):
            self.calls += 1
            if self.calls == 1:
                assert "self.provider.members()" in user
                assert "unrelated change" not in user
                return '{"requests":[],"hypothesis":"Check whether publishing changes provider membership."}', {}
            assert "unrelated change" in user
            assert "Tentative state-flow hypothesis" in user
            return '{"findings":[]}', {}

    result = review_git(tmp_path, "HEAD^", head, Model())
    assert result["investigation"]["automatic_state_sources"] == 3
