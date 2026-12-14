from code_syncer.core.errors import ErrorCode, classify_git_error, match_git_error
from code_syncer.core.outcome import (
    RunStatus,
    decide_retry,
    has_changes,
    merge_scope,
    run_outcome,
    source_settled,
)
from code_syncer.core.plan import Action, ItemStatus, PlanItem
from code_syncer.core.redact import redact
from code_syncer.core.snapshot import content_hash


def item(
    status: ItemStatus,
    action: Action = Action.CREATE,
    code: ErrorCode | None = None,
    src: str = "refs/heads/a",
) -> PlanItem:
    return PlanItem(
        "t1", "r", src, "a" * 40, src, None, "a" * 40, action, status=status, reason_code=code
    )


def test_req_exe_01_run_outcome() -> None:
    ok = item(ItemStatus.SUCCESS)
    bad = item(ItemStatus.FAILED, code=ErrorCode.NON_FAST_FORWARD)
    skip = item(ItemStatus.SKIPPED, Action.SKIP)
    assert run_outcome([ok, skip], None) is RunStatus.SUCCEEDED
    assert run_outcome([ok, bad], None) is RunStatus.PARTIAL
    assert run_outcome([bad, skip], None) is RunStatus.FAILED
    assert run_outcome([], ErrorCode.NETWORK_ERROR) is RunStatus.FAILED
    assert run_outcome([], ErrorCode.CANCELED) is RunStatus.CANCELED
    assert has_changes([ok]) and not has_changes([item(ItemStatus.SUCCESS, Action.NOOP)])


def test_req_exe_03_retry_only_retryable_refs_with_backoff() -> None:
    items = [
        item(ItemStatus.FAILED, code=ErrorCode.TARGET_CHANGED, src="refs/heads/a"),
        item(ItemStatus.FAILED, code=ErrorCode.NON_FAST_FORWARD, src="refs/heads/b"),
    ]
    d = decide_retry(RunStatus.PARTIAL, None, items, attempt=1)
    assert d.retry and d.scope == ["refs/heads/a"] and d.delay_seconds == 20
    assert not decide_retry(RunStatus.PARTIAL, None, items[1:], attempt=0).retry
    assert not decide_retry(RunStatus.PARTIAL, None, items, attempt=3).retry
    full = decide_retry(RunStatus.FAILED, ErrorCode.LEASE_EXPIRED, [], attempt=0)
    assert full.retry and full.scope is None and full.delay_seconds == 10
    assert not decide_retry(RunStatus.FAILED, ErrorCode.AUTH_FAILED, [], attempt=0).retry


def test_target_level_failure_retries_the_run_scope() -> None:
    # A target whose refs could not be listed reports a failure without a source ref,
    # next to the failed items planned for it.
    target_down = [
        item(ItemStatus.FAILED, Action.NOOP, ErrorCode.NETWORK_ERROR, src=""),
        item(ItemStatus.FAILED, Action.CREATE, ErrorCode.NETWORK_ERROR, src="refs/heads/a"),
    ]
    scoped = decide_retry(RunStatus.FAILED, None, target_down, attempt=0, scope=["refs/heads/old"])
    assert scoped.retry and scoped.scope == ["refs/heads/old"]
    full = decide_retry(RunStatus.FAILED, None, target_down, attempt=0, scope=None)
    assert full.retry and full.scope is None


def test_req_trg_05_merge_scope() -> None:
    assert merge_scope(["b"], ["a", "b"]) == ["a", "b"]
    assert merge_scope(None, ["a"]) is None
    assert merge_scope(["a"], None) is None


def test_req_nfr_04_redaction() -> None:
    text = (
        "fatal: https://user:tok-123456@host/x.git tok-123456\n"
        "Authorization: Basic Zm9vOmJhcg==\n"
        "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----"
    )
    out = redact(text, ["tok-123456"])
    assert "tok-123456" not in out and "user:" not in out
    assert "Zm9vOmJhcg" not in out and "abc" not in out


def test_req_aud_05_content_hash_is_canonical() -> None:
    assert content_hash({"a": 1, "b": [1, 2]}) == content_hash({"b": [1, 2], "a": 1})


def test_classify_git_error_known_patterns() -> None:
    cases = {
        "fatal: unable to access 'https://h/x/': Could not resolve host: h": (
            ErrorCode.NETWORK_ERROR,
            "resolve-host",
        ),
        "Host key verification failed.\nfatal: Could not read from remote repository.": (
            ErrorCode.HOST_KEY_MISMATCH,
            "host-key",
        ),
        "fatal: Authentication failed for 'https://h/x/'": (ErrorCode.AUTH_FAILED, "auth-failed"),
        "fatal: unable to access 'https://h/x/': The requested URL returned error: 401": (
            ErrorCode.AUTH_FAILED,
            "http-401",
        ),
        # Refused, but the credential is not thereby shown to be invalid.
        "fatal: unable to access 'https://h/x/': The requested URL returned error: 403": (
            ErrorCode.ACCESS_DENIED,
            "http-403",
        ),
        "git@h: Permission denied (publickey).": (ErrorCode.AUTH_FAILED, "ssh-denied"),
        "fatal: repository 'https://h/x/' not found": (ErrorCode.REPO_NOT_FOUND, "repo-not-found"),
        "fatal: unable to access 'https://h/x/': The requested URL returned error: 404": (
            ErrorCode.REPO_NOT_FOUND,
            "http-404",
        ),
        "fatal: 'x' does not appear to be a git repository": (
            ErrorCode.REPO_NOT_FOUND,
            "not-a-repository",
        ),
        "error: RPC failed; curl 28 Operation too slow. Less than 1000 bytes/sec": (
            ErrorCode.TIMEOUT,
            "low-speed",
        ),
        "ssh: connect to host h port 22: Connection timed out": (ErrorCode.TIMEOUT, "timed-out"),
        "fatal: unable to access 'https://h/x/': SSL certificate problem: self-signed "
        "certificate": (ErrorCode.TLS_ERROR, "certificate"),
        "fatal: unable to access 'https://h/x/': server certificate verification failed. "
        "CAfile: none CRLfile: none": (ErrorCode.TLS_ERROR, "certificate"),
        # schannel on Windows (ADR-0025), as Git for Windows 2.56 prints them.
        "fatal: unable to access 'https://h/x/': schannel: SEC_E_UNTRUSTED_ROOT (0x80090325) "
        "- The certificate chain was issued by an authority that is not trusted.": (
            ErrorCode.TLS_ERROR,
            "schannel-certificate",
        ),
        "fatal: unable to access 'https://h/x/': schannel: CertGetNameString() failed to match "
        "connection hostname (h) against server certificate names": (
            ErrorCode.TLS_ERROR,
            "schannel-certificate",
        ),
        "fatal: unable to access 'https://h/x/': Failed to connect to h port 443 after 2 ms: "
        "Couldn't connect to server": (ErrorCode.NETWORK_ERROR, "connect-failed"),
        "fatal: the remote end hung up unexpectedly": (ErrorCode.NETWORK_ERROR, "hung-up"),
        "fatal: couldn't find remote ref refs/heads/x": (
            ErrorCode.NETWORK_ERROR,
            "source-ref-vanished",
        ),
        # Too large for the server: not a network problem, whatever the last line says.
        "error: RPC failed; HTTP 413 curl 22 The requested URL returned error: 413\n"
        "fatal: the remote end hung up unexpectedly": (ErrorCode.UNKNOWN_ERROR, "http-other"),
    }
    for stderr, expected in cases.items():
        assert match_git_error(stderr) == expected, stderr
        assert classify_git_error(stderr) is expected[0]


def test_classify_git_error_ignores_words_in_the_remote_url() -> None:
    assert (
        classify_git_error(
            "fatal: Authentication failed for 'https://git.example.com/mirror/openssl.git/'"
        )
        is ErrorCode.AUTH_FAILED
    )
    assert (
        classify_git_error("fatal: Authentication failed for 'https://h/tools/timed out.git/'")
        is ErrorCode.AUTH_FAILED
    )
    assert (
        classify_git_error("fatal: repository 'https://h/returned error: 403/' not found")
        is ErrorCode.REPO_NOT_FOUND
    )


def test_classify_git_error_server_answer_outranks_what_broke_after_it() -> None:
    assert (
        classify_git_error(
            "error: RPC failed; HTTP 403 curl 22 The requested URL returned error: 403\n"
            "fatal: the remote end hung up unexpectedly"
        )
        is ErrorCode.ACCESS_DENIED
    )


def test_classify_git_error_anything_else_is_unknown() -> None:
    """Design §8.8: no guessing. In particular nothing here may invalidate a credential."""
    for stderr in (
        "",
        "fatal: something nobody has seen before",
        "error: unable to write file ./objects/pack/tmp_pack_x: Permission denied",
        "fatal: unable to access 'https://h/x/': Received HTTP code 403 from proxy after CONNECT",
        "fatal: unable to access 'https://h/x/': error:0A000419:SSL routines::tlsv1 alert "
        "access denied",
        "error: 403 bytes of body are still expected",
        "fatal: unable to access 'https://h/x/': Failed to connect after 401 ms",
        "git-lfs: command not found",
        # The Worker always answers through askpass; when git cannot run it, the
        # credential itself has not been judged by anyone.
        "fatal: cannot exec '/tmp/x/askpass.sh': Permission denied\n"
        "fatal: could not read Username for 'https://h': terminal prompts disabled",
    ):
        assert match_git_error(stderr) == (ErrorCode.UNKNOWN_ERROR, None), stderr


def test_req_exe_03_unknown_errors_are_retried_once() -> None:
    unknown = [item(ItemStatus.FAILED, code=ErrorCode.UNKNOWN_ERROR)]
    first = decide_retry(RunStatus.FAILED, None, unknown, attempt=0)
    assert first.retry and first.scope == ["refs/heads/a"]
    assert not decide_retry(RunStatus.FAILED, None, unknown, attempt=1).retry
    assert decide_retry(RunStatus.FAILED, ErrorCode.UNKNOWN_ERROR, [], attempt=0).retry
    assert not decide_retry(RunStatus.FAILED, ErrorCode.UNKNOWN_ERROR, [], attempt=1).retry
    # A known transient failure next to it keeps its own, larger allowance.
    mixed = [*unknown, item(ItemStatus.FAILED, code=ErrorCode.NETWORK_ERROR, src="refs/heads/b")]
    assert decide_retry(RunStatus.PARTIAL, None, mixed, attempt=1).scope == ["refs/heads/b"]
    assert not decide_retry(RunStatus.FAILED, ErrorCode.INTERNAL_ERROR, [], attempt=0).retry
    assert not decide_retry(RunStatus.FAILED, ErrorCode.ACCESS_DENIED, [], attempt=0).retry


def test_req_exe_03_streak_ends_when_nothing_could_be_retried() -> None:
    """Design §9.4: only permanent failures end the streak; exhausted retries do not."""
    rejected = [item(ItemStatus.FAILED, code=ErrorCode.NON_FAST_FORWARD)]
    over = decide_retry(RunStatus.PARTIAL, None, rejected, attempt=3)
    assert not over.retry and over.streak_over
    assert decide_retry(RunStatus.FAILED, ErrorCode.AUTH_FAILED, [], attempt=2).streak_over

    transient = [item(ItemStatus.FAILED, code=ErrorCode.NETWORK_ERROR)]
    exhausted = decide_retry(RunStatus.FAILED, None, transient, attempt=3)
    assert not exhausted.retry and not exhausted.streak_over
    unknown = decide_retry(RunStatus.FAILED, ErrorCode.UNKNOWN_ERROR, [], attempt=1)
    assert not unknown.retry and not unknown.streak_over
    assert not decide_retry(RunStatus.PARTIAL, None, transient, attempt=0).streak_over


def test_req_exe_03_one_retryable_failure_of_a_ref_is_enough() -> None:
    """The same source ref may fail differently on two targets; either may be retried."""
    two_targets = [
        item(ItemStatus.FAILED, code=ErrorCode.NETWORK_ERROR),
        item(ItemStatus.FAILED, code=ErrorCode.NON_FAST_FORWARD),
    ]
    for items in (two_targets, two_targets[::-1]):
        d = decide_retry(RunStatus.FAILED, None, items, attempt=0)
        assert d.retry and d.scope == ["refs/heads/a"] and not d.streak_over


def test_req_trg_02_only_a_settled_run_may_record_the_source_fingerprint() -> None:
    """design §9.5: transient failures stay visible to polling; failures that would
    only repeat, unrecognised ones included, do not start a run at every probe."""
    ok = item(ItemStatus.SUCCESS)
    rejected = item(ItemStatus.FAILED, code=ErrorCode.NON_FAST_FORWARD)
    unknown = item(ItemStatus.FAILED, code=ErrorCode.UNKNOWN_ERROR)
    mendable = item(ItemStatus.FAILED, code=ErrorCode.NETWORK_ERROR)
    assert source_settled(RunStatus.SUCCEEDED, None, [ok])
    assert source_settled(RunStatus.PARTIAL, None, [ok, rejected, unknown])
    assert not source_settled(RunStatus.FAILED, ErrorCode.UNKNOWN_ERROR, [])
    assert not source_settled(RunStatus.FAILED, ErrorCode.AUTH_FAILED, [rejected])
    assert not source_settled(RunStatus.PARTIAL, None, [ok, rejected, mendable])
    assert not source_settled(RunStatus.FAILED, ErrorCode.NETWORK_ERROR, [])
    assert not source_settled(RunStatus.CANCELED, ErrorCode.CANCELED, [])
