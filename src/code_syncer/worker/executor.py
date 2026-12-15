"""Executes one run: list refs, fetch, plan, fast-forward check, leased push (design §8)."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from code_syncer.core.errors import ErrorCode
from code_syncer.core.plan import (
    Action,
    ItemStatus,
    PlanItem,
    apply_fast_forward,
    compute_plan,
    source_candidates,
)
from code_syncer.core.protocol import (
    RefResultReport,
    RemoteSpec,
    RuleSpec,
    RunResultReport,
    RunSpec,
)
from code_syncer.core.refs import is_valid_ref_name
from code_syncer.core.rules import Rule, make_rule
from code_syncer.worker.git import (
    IS_WINDOWS,
    Canceled,
    GitError,
    GitSession,
    arg_batches,
    is_plain_http,
    remove_tree,
)
from code_syncer.worker.lfs import LfsObject, LfsScanner, failed_objects

log = logging.getLogger(__name__)

SOURCE_NS = "refs/code-syncer/source/"
PUSH_BATCH = 500  # refs per push: fewer pushes vs. argv size and blast radius (design §16)
# Characters of a push command line. git push takes refs only on its command line, and
# Windows caps a whole command line at 32767 characters (design §16).
PUSH_COMMAND_BUDGET = 30_000 if os.name == "nt" else 256_000
CACHE_INIT_OPTIONS = ["--ref-format=reftable"] if IS_WINDOWS else []
CACHE_FORMAT_CHECK = ["--show-ref-format"] if IS_WINDOWS else []  # git 2.45+
CACHE_EXPECTED = ["true", "reftable"] if IS_WINDOWS else ["true"]
FETCH_ATTEMPTS = 3


def make_rules(specs: Iterable[RuleSpec]) -> list[Rule]:
    return [
        make_rule(
            r.key, r.source_pattern, r.target_pattern, r.excludes, r.non_ff, r.prune, r.targets
        )
        for r in specs
    ]


def fingerprint(rules: Iterable[Rule], refs: dict[str, str]) -> str:
    """Fingerprint of the source refs the rules care about (design §9.5)."""
    rules = list(rules)
    watched = sorted(
        (r, s) for r, s in refs.items() if any(x.source.match(r) is not None for x in rules)
    )
    return hashlib.sha256("\n".join(f"{s} {r}" for r, s in watched).encode()).hexdigest()


def parse_ls_remote(output: str) -> dict[str, str]:
    refs = {}
    for line in output.split("\n"):  # not splitlines(): U+2028 and friends are legal in refs
        sha, _, ref = line.partition("\t")
        if ref.startswith("refs/") and not ref.endswith("^{}"):
            refs[ref] = sha
    return refs


def _lease_arg(item: PlanItem) -> str:
    return f"--force-with-lease={item.target_ref}:{item.old_sha or ''}"


def _refspec_arg(item: PlanItem) -> str:
    if item.action is Action.DELETE:
        return f":{item.target_ref}"
    return f"{item.new_sha}:{item.target_ref}"


def push_batches(items: list[PlanItem], max_refs: int, max_chars: int) -> list[list[PlanItem]]:
    """Split pushes by ref count and by the length of their ref arguments.

    A ref whose arguments alone exceed ``max_chars`` still gets a batch of its own:
    git then reports the failure for that ref only.
    """
    batches: list[list[PlanItem]] = []
    current: list[PlanItem] = []
    size = 0
    for item in items:
        # Each argument may be quoted and is separated by a space on Windows.
        cost = len(_lease_arg(item)) + len(_refspec_arg(item)) + 6
        if current and (len(current) >= max_refs or size + cost > max_chars):
            batches.append(current)
            current, size = [], 0
        current.append(item)
        size += cost
    if current:
        batches.append(current)
    return batches


def parse_porcelain(output: str) -> dict[str, tuple[str, str]]:
    """Map target ref -> (flag, summary) from ``git push --porcelain``."""
    results = {}
    for line in output.split("\n"):
        parts = line.split("\t")
        if len(parts) < 3 or len(parts[0]) != 1:
            continue
        _, _, dst = parts[1].partition(":")
        results[dst] = (parts[0], parts[2])
    return results


@dataclass
class _LfsPlan:
    """One target's refs that bring LFS objects, and those objects by pointer blob."""

    remote: RemoteSpec
    items: list[PlanItem]
    news: list[str]
    exclude: list[str]
    pointers: dict[str, LfsObject]

    def blobs_of(self, objects: set[LfsObject]) -> set[str]:
        return {blob for blob, obj in self.pointers.items() if obj in objects}


class RunExecutor:
    def __init__(self, spec: RunSpec, cache_root: Path, git: GitSession) -> None:
        self.spec = spec
        self.git = git
        self.repo = cache_root / f"{spec.job_id}.git"
        self.source = next(e for e in spec.remotes if e.role == "source")
        self.targets = [e for e in spec.remotes if e.role == "target"]
        self.items: list[PlanItem] = []
        self.scanned_at: datetime | None = None

    # -- result helpers --

    def _report(
        self,
        *,
        error: ErrorCode | None = None,
        message: str = "",
        remote_id: str | None = None,
        fp: str | None = None,
        canceled: bool = False,
    ) -> RunResultReport:
        for item in self.items:
            if item.status is ItemStatus.PENDING:
                if self.spec.dry_run and error is None:
                    item.status = ItemStatus.PLANNED
                else:
                    item.fail(error or ErrorCode.INTERNAL_ERROR, "not executed: run aborted")
        return RunResultReport(
            lease_token=self.spec.lease_token,
            canceled=canceled,
            error_code=None if canceled else error,
            error_message=message,
            error_remote_id=remote_id,
            source_fingerprint=fp,
            scanned_at=self.scanned_at,
            ref_results=[
                RefResultReport(
                    target_remote_id=i.target_remote_id,
                    rule_key=i.rule_key,
                    source_ref=i.source_ref,
                    source_sha=i.source_sha,
                    target_ref=i.target_ref,
                    old_sha=i.old_sha,
                    new_sha=i.new_sha,
                    action=i.action,
                    status=i.status,
                    reason_code=i.reason_code,
                    message=i.message,
                )
                for i in self.items
            ],
        )

    # -- steps --

    def _ensure_cache(self) -> None:
        if self.repo.exists():
            # Windows caches keep refs in reftable: NTFS folds case and rejects some
            # names that are valid refs (design §8.6, §8.10, ADR-0025).
            check = self.git.run(
                ["rev-parse", "--is-bare-repository", *CACHE_FORMAT_CHECK],
                cwd=self.repo,
                check=False,
                quiet=True,
            )
            # Ended by a cancel, stop or timeout: interrupted, not corrupt; keep it.
            self.git.control.check()
            if check.returncode == 0 and check.stdout.split() == CACHE_EXPECTED:
                return
            self.git.log(f"cache {self.repo.name} is corrupt or of another format; rebuilding")
            remove_tree(self.repo)
        self.repo.parent.mkdir(parents=True, exist_ok=True)
        self.git.run(["init", "--bare", "--quiet", *CACHE_INIT_OPTIONS, str(self.repo)])

    def _ls_remote(self, remote: RemoteSpec) -> dict[str, str]:
        return parse_ls_remote(
            self.git.run(["ls-remote", remote.url], cwd=self.repo, remote=remote).stdout
        )

    def _cached_source_refs(self) -> dict[str, str]:
        out = self.git.run(
            ["for-each-ref", "--format=%(objectname) %(refname)", SOURCE_NS], cwd=self.repo
        ).stdout
        cached = {}
        for line in out.split("\n"):
            sha, _, ref = line.partition(" ")
            if ref:
                cached[ref[len(SOURCE_NS) :]] = sha
        return cached

    def _fetch(self, refs: list[str], source_refs: dict[str, str]) -> dict[str, str]:
        cached = self._cached_source_refs()
        # Drop cached refs the source no longer has: besides growing forever, a leftover
        # ``release`` blocks fetching ``release/1.0`` (directory/file conflict) and back.
        stale = [r for r in cached if r not in source_refs]
        if stale:
            self.git.run(
                ["update-ref", "--stdin"],
                cwd=self.repo,
                stdin="".join(f"delete {SOURCE_NS}{r}\n" for r in stale),
            )
        # A cached ref already at the listed sha has its objects here: fetching it again
        # only costs a negotiation that grows with the number of refs (design §8.3).
        wanted = [r for r in refs if cached.get(r) != source_refs.get(r)]
        if wanted:
            self.git.run(
                [
                    "fetch",
                    "--quiet",
                    "--no-tags",
                    "--no-write-fetch-head",
                    "--stdin",
                    self.source.url,
                ],
                cwd=self.repo,
                remote=self.source,
                stdin="".join(f"+{r}:{SOURCE_NS}{r}\n" for r in wanted),
            )
        return self._cached_source_refs()

    def _fast_forwards(self, pairs: set[tuple[str, str]]) -> dict[tuple[str, str], bool]:
        """Whether each ``(old, new)`` is a fast-forward; each pair is decided once, however
        many targets share it, and presence is checked in one process (design §8.3)."""
        olds = sorted({old for old, _ in pairs})
        listing = self.git.run(
            ["cat-file", "--batch-check=%(objecttype)"],
            cwd=self.repo,
            stdin="".join(f"{old}^{{commit}}\n" for old in olds),
        ).stdout.split("\n")
        # One line per input, in order: "commit", or "<input> missing" when the object is
        # absent or does not peel to a commit.
        present = {old for old, line in zip(olds, listing, strict=False) if line == "commit"}
        verdicts = {}
        for old, new in sorted(pairs):
            if old not in present:
                verdicts[old, new] = False  # unknown to the source history: not an ancestor
                continue
            res = self.git.run(
                ["merge-base", "--is-ancestor", old, new], cwd=self.repo, check=False
            )
            if res.returncode not in (0, 1):
                raise self.git.error(res.stderr, limit=2000)
            verdicts[old, new] = res.returncode == 0
        return verdicts

    def _push(self, remote: RemoteSpec, items: list[PlanItem]) -> None:
        base = ["push", "--porcelain", "--no-verify", remote.url]
        fixed = sum(len(a) + 3 for a in self.git.command(base, remote, self.repo))
        for batch in push_batches(items, PUSH_BATCH, max(PUSH_COMMAND_BUDGET - fixed, 1)):
            args = list(base)
            args += [_lease_arg(i) for i in batch]
            args += [_refspec_arg(i) for i in batch]
            res = self.git.run(args, cwd=self.repo, remote=remote, check=False)
            outcome = parse_porcelain(res.stdout)
            fallback: GitError | None = None
            for i in batch:
                if i.target_ref not in outcome:
                    if fallback is None:
                        fallback = self.git.error(res.stderr, limit=500)
                    i.fail(fallback.code, fallback.message or "push failed")
                    continue
                flag, summary = outcome[i.target_ref]
                if flag in " +*-=":
                    i.status = ItemStatus.SUCCESS
                elif "stale info" in summary or "fetch first" in summary:
                    i.fail(ErrorCode.TARGET_CHANGED, "target ref changed after planning")
                else:
                    i.fail(ErrorCode.PUSH_REJECTED, summary)

    def _lfs(self, target_refs: dict[str, dict[str, str]]) -> None:
        """Move the LFS objects pushed refs introduce; failing refs are not pushed (§8.5)."""
        scanner = LfsScanner(self.git, self.repo)
        plans: list[_LfsPlan] = []
        for remote in self.targets:
            items = [
                i
                for i in self.items
                if i.target_remote_id == remote.id
                and i.needs_push
                and i.action is not Action.DELETE
            ]
            if not items:
                continue
            exclude = scanner.present(target_refs.get(remote.id, {}).values())
            news = sorted({i.new_sha or "" for i in items})
            pointers = scanner.pointers(news, exclude)  # one walk per target
            if pointers:
                plans.append(_LfsPlan(remote, items, news, exclude, pointers))
        if not plans:
            return
        total = {o for plan in plans for o in plan.pointers.values()}
        self.git.log(f"lfs: {len(total)} object(s) for {len(plans)} target(s)")

        unavailable: set[LfsObject] = set()
        missing = {o for o in total if not scanner.cached(o)}
        if missing:
            fetch_error = self._lfs_fetch(scanner, plans, missing)
            unavailable = {o for o in missing if not scanner.cached(o)}
            if unavailable:
                example = min(unavailable).oid
                message = (
                    f"LFS objects unavailable from the source ({len(unavailable)} in this "
                    f"run, such as {example})" + (f": {fetch_error}" if fetch_error else "")
                )
                for plan in plans:
                    self._lfs_fail(scanner, plan, plan.blobs_of(unavailable), message)

        for plan in plans:
            if not any(i.status is ItemStatus.PENDING for i in plan.items):
                continue
            objects = set(plan.pointers.values()) - unavailable
            failure = self._lfs_push(plan.remote, objects, scanner)
            if failure is None:
                continue
            error, refused_ids = failure
            refused = {o for o in objects if o.oid in refused_ids}
            rest = objects - refused
            if refused and (not rest or self._lfs_push(plan.remote, rest, scanner) is None):
                # Only the refused objects failed: only the refs bringing them fail.
                self._lfs_fail(scanner, plan, plan.blobs_of(refused), f"LFS upload failed: {error}")
                continue
            # The whole target failed (LFS disabled, authentication, network): every ref
            # bringing LFS objects fails, the others are pushed (REQ-EXE-05).
            self._lfs_fail(scanner, plan, set(plan.pointers), f"LFS upload failed: {error}")

    def _lfs_fetch(
        self, scanner: LfsScanner, plans: list[_LfsPlan], missing: set[LfsObject]
    ) -> str:
        """Fetch from the source: the tips' objects first, which usually suffices, then
        the full history of the same commits (ADR-0023). Returns the last error, if any."""
        shas = sorted({sha for plan in plans for sha in plan.news})
        error = ""
        for options in ([], ["--all"]):
            base = ["lfs", "fetch", *options, self.source.url]
            fixed = sum(len(a) + 3 for a in self.git.command(base, self.source, self.repo))
            for batch in arg_batches(shas, max(PUSH_COMMAND_BUDGET - fixed, 1)):
                res = self.git.run([*base, *batch], cwd=self.repo, remote=self.source, check=False)
                if res.returncode != 0:
                    error = scanner.error_text(res.stderr)
            if all(scanner.cached(o) for o in missing):
                return ""
        return error

    def _lfs_push(
        self, remote: RemoteSpec, objects: set[LfsObject], scanner: LfsScanner
    ) -> tuple[str, set[str]] | None:
        """None on success, else the error message and the object ids git-lfs reported
        failing one by one (read from all of its output, not the shortened message)."""
        if not objects:
            return None
        res = self.git.run(
            ["lfs", "push", "--object-id", remote.url, "--stdin"],
            cwd=self.repo,
            remote=remote,
            stdin="".join(f"{o.oid}\n" for o in sorted(objects)),
            check=False,
        )
        if res.returncode == 0:
            return None
        return scanner.error_text(res.stderr) or "failed", failed_objects(res.stderr)

    def _lfs_fail(self, scanner: LfsScanner, plan: _LfsPlan, blobs: set[str], message: str) -> None:
        pending = [i for i in plan.items if i.status is ItemStatus.PENDING]
        news = sorted({i.new_sha or "" for i in pending})
        hit = scanner.introducers(blobs, news, plan.exclude)
        for item in pending:
            if item.new_sha in hit:
                item.fail(ErrorCode.LFS_ERROR, message)

    # -- main --

    def execute(self) -> RunResultReport:
        rules = make_rules(self.spec.rules)
        for remote in self.spec.remotes:
            if is_plain_http(remote):
                self.git.log(
                    f"WARNING: remote {remote.name} uses plain HTTP; credentials and code "
                    "are sent unencrypted"
                )
        try:
            self._ensure_cache()
            try:
                source_refs = self._ls_remote(self.source)
            except GitError as exc:
                return self._report(
                    error=exc.code, message=f"source: {exc.message}", remote_id=self.source.id
                )
            target_refs: dict[str, dict[str, str]] = {}
            target_errors: dict[str, GitError] = {}
            for remote in self.targets:
                try:
                    target_refs[remote.id] = self._ls_remote(remote)
                except GitError as exc:
                    target_refs[remote.id] = {}
                    target_errors[remote.id] = exc
            self.scanned_at = datetime.now(UTC)
            if len(target_errors) == len(self.targets):
                remote_id, target_error = next(iter(target_errors.items()))
                return self._report(
                    error=target_error.code,
                    message=f"targets: {target_error.message}",
                    remote_id=remote_id,
                )

            # A source ref deleted between listing and fetching makes git refuse the whole
            # fetch; list again and go on with the refs that are still there.
            for attempt in range(FETCH_ATTEMPTS):
                # Names git itself would refuse (such as the escaped form of a non-UTF-8
                # name) are not fetched; the plan fails those refs one by one.
                candidates = [
                    r
                    for r in source_candidates(rules, source_refs, self.spec.scope)
                    if is_valid_ref_name(r)
                ]
                if not candidates:
                    break
                try:
                    local = self._fetch(candidates, source_refs)
                except GitError as exc:
                    vanished = "couldn't find remote ref" in exc.message.lower()
                    if not vanished or attempt == FETCH_ATTEMPTS - 1:
                        # A source that keeps changing ends retryably ("source-ref-vanished").
                        return self._report(
                            error=exc.code,
                            message=f"fetch: {exc.message}",
                            remote_id=self.source.id,
                        )
                    self.git.log("a source ref disappeared during the run; listing again")
                    try:
                        source_refs = self._ls_remote(self.source)
                    except GitError as relist:
                        return self._report(
                            error=relist.code,
                            message=f"source: {relist.message}",
                            remote_id=self.source.id,
                        )
                    continue
                source_refs.update({r: local[r] for r in candidates if r in local})
                break
            fp = fingerprint(rules, source_refs)

            self.items = compute_plan(rules, source_refs, target_refs, self.spec.scope)
            for item in self.items:
                if item.status is ItemStatus.PENDING and not is_valid_ref_name(item.target_ref):
                    item.fail(
                        ErrorCode.INVALID_REF_NAME, f"invalid target ref name: {item.target_ref}"
                    )
            for remote_id, target_error in target_errors.items():
                self._fail_target(remote_id, target_error)
            self.git.log(f"plan: {len(self.items)} item(s)")
            if self.spec.dry_run:
                return self._report(fp=fp)

            updates = [
                i
                for i in self.items
                if i.action is Action.UPDATE and i.status is ItemStatus.PENDING
            ]
            if updates:
                verdicts = self._fast_forwards(
                    {(i.old_sha or "", i.new_sha or "") for i in updates}
                )
                for item in updates:
                    apply_fast_forward(item, verdicts[item.old_sha or "", item.new_sha or ""])
            self._lfs(target_refs)
            for remote in self.targets:
                pending = [
                    i for i in self.items if i.target_remote_id == remote.id and i.needs_push
                ]
                if pending:
                    self._push(remote, pending)
            names = {e.id: e.name for e in self.spec.remotes}
            for i in self.items:
                self.git.log(
                    f"[{names.get(i.target_remote_id, i.target_remote_id)}] "
                    f"{i.target_ref}: {i.action} {i.status}"
                    + (f" {i.reason_code}" if i.reason_code else "")
                )
            return self._report(fp=fp)
        except Canceled:
            return self._report(error=ErrorCode.CANCELED, message="canceled", canceled=True)
        except GitError as exc:
            return self._report(error=exc.code, message=exc.message)
        except Exception as exc:
            log.exception("run %s failed", self.spec.run_id)
            return self._report(error=ErrorCode.INTERNAL_ERROR, message=type(exc).__name__)

    def _fail_target(self, remote_id: str, exc: GitError) -> None:
        message = f"cannot list target refs: {exc.message}"
        for i in self.items:
            if i.target_remote_id == remote_id and i.status is not ItemStatus.FAILED:
                i.fail(exc.code, message)
        # The failure belongs to the target, not to a ref: this item (no ref names) keeps
        # it visible when nothing was planned and makes a retry repeat the run's scope.
        item = PlanItem(remote_id, "", "", None, "", None, None, Action.NOOP)
        item.fail(exc.code, message)
        self.items.append(item)
