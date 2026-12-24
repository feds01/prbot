import pytest

from prbot.infrastructure.github_webhook_models import CheckSuiteEvent, PullRequestEvent


class TestCheckSuiteEvent:
    def test_parses_pull_request_numbers(self) -> None:
        event = CheckSuiteEvent.model_validate(
            {
                "action": "completed",
                "check_suite": {
                    "conclusion": "failure",
                    "pull_requests": [{"number": 7}, {"number": 8}],
                },
                "repository": {"full_name": "octocat/hello"},
                "sender": {"login": "ci-bot"},
            }
        )

        assert event.action == "completed"
        assert [pr.number for pr in event.check_suite.pull_requests] == [7, 8]
        assert event.repository.full_name == "octocat/hello"
        assert event.sender.login == "ci-bot"

    def test_empty_pull_requests_for_fork_runs(self) -> None:
        # Forked-PR check suites omit pull_requests — must parse to an empty list.
        event = CheckSuiteEvent.model_validate(
            {
                "action": "completed",
                "check_suite": {"conclusion": "failure", "pull_requests": []},
                "repository": {"full_name": "octocat/hello"},
                "sender": {"login": "ci-bot"},
            }
        )

        assert event.check_suite.pull_requests == []


class TestPullRequestEvent:
    @pytest.mark.parametrize(
        ("action", "expected"),
        [
            ("closed", True),
            ("reopened", True),
            ("opened", False),
            ("synchronize", False),
            ("review_requested", False),
        ],
    )
    def test_is_state_change(self, action: str, expected: bool) -> None:
        event = PullRequestEvent.model_validate(
            {
                "action": action,
                "pull_request": {"number": 7, "state": "closed", "merged": True},
                "repository": {"full_name": "octocat/hello"},
                "sender": {"login": "factory[bot]"},
            }
        )

        assert event.is_state_change is expected
