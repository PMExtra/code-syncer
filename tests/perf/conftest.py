"""Performance tests (design §16, REQ-NFR-03). Collected only with CODE_SYNCER_PERF=1."""

from tests.integration.conftest import git_server, platform, settings

__all__ = ["git_server", "platform", "settings"]
