"""Keep submission workers busy and durably record their receipts."""

import json
import signal
from collections import Counter
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager, suppress
from copy import copy
from itertools import cycle
from queue import Empty, SimpleQueue
from threading import Event, Lock, Semaphore, Thread, current_thread, main_thread
from time import monotonic

import certifi
from urllib3 import Timeout
from urllib3.exceptions import ConnectTimeoutError, HTTPError, ProtocolError, ReadTimeoutError
from urllib3.util.ssl_ import create_urllib3_context

from .access import SubmissionRejectedError, SubmissionUncertainError
from .execution import submission_counts
from .inspector import schema_fingerprint
from .terminal import SubmissionProgress
from .transport import Client

MAX_IN_FLIGHT = 32
_MAX_WARMING = 24
_OPENING_SLOTS = Semaphore(_MAX_WARMING)
_REVIEW_WORKERS = 4
_REVIEW_SLOTS = Semaphore(_REVIEW_WORKERS)
_PREVIEW_LIFETIME = 8
_PREVIEW_TIMEOUT = 2
_QUICK_WARMUP_DELAY = 0.35
_RETRYABLE_SETUP = (ConnectTimeoutError, ReadTimeoutError, ProtocolError, ConnectionError, TimeoutError)
_RECEIPT_WINDOW = 0.01
_INTERRUPT_INTERVAL = 0.25
_ACTIVITY_STATUS = {"confirmed": "OK", "prepared": "ERROR", "uncertain": "UNCERTAIN"}


class _Stop:
    requested = False

    def request(self, *_):
        self.requested = True


@contextmanager
def _interrupt_flag():
    stopped = _Stop()
    defer = (
        current_thread() is main_thread() and signal.getsignal(signal.SIGINT) is signal.default_int_handler
    )
    if defer:
        signal.signal(signal.SIGINT, stopped.request)
    try:
        yield stopped
    finally:
        if defer:
            signal.signal(signal.SIGINT, signal.default_int_handler)


def _tls_context():
    context = create_urllib3_context()
    context.load_verify_locations(cafile=certifi.where())
    return context


def _close_preview_client(future):
    if not future.cancelled() and future.exception() is None:
        future.result().close()


class SubmissionWarmup:
    """Open read-only form connections during final checks or batch review."""

    def __init__(self, config, count, *, quick=False):
        self._config = config
        self._deadline = monotonic() + _PREVIEW_LIFETIME
        self.context = None
        self._lock = Lock()
        self._released = Event()
        self._futures = [Future() for _ in range(min(count, MAX_IN_FLIGHT) - 1)]
        snapshot = copy(config)
        # The review code replaces the config on edit. Execution attributes are
        # assigned later, so keep those separate from the speculative reads.
        with suppress(RuntimeError):
            Thread(target=self._start, args=(snapshot, quick), name="gformbot-review", daemon=True).start()

    def _start(self, config, quick):
        # If Quick Submit finishes promptly, foreground setup can take over
        # before we spend any requests on speculative connections.
        if quick and self._released.wait(_QUICK_WARMUP_DELAY):
            return
        queue = SimpleQueue()
        futures = tuple(self._futures)
        if not futures:
            return
        try:
            context, fingerprint = _tls_context(), schema_fingerprint(config)
        except (ValueError, OSError):
            self.close()
            return
        self.context = context
        for future in futures:
            queue.put(future)

        def warm():
            background_slots, opening_slots = _REVIEW_SLOTS, _OPENING_SLOTS
            if not background_slots.acquire(blocking=False):
                return
            try:
                while not self._released.is_set() and monotonic() < self._deadline:
                    try:
                        future = queue.get_nowait()
                    except Empty:
                        return
                    # Speculative reads share the setup budget and never wait
                    # for a slot that foreground setup may already need.
                    if not opening_slots.acquire(blocking=False):
                        return
                    try:
                        if future.set_running_or_notify_cancel():
                            try:
                                client = Client(
                                    config,
                                    ssl_context=context,
                                    expected_fingerprint=fingerprint,
                                    initial_timeout=Timeout(connect=_PREVIEW_TIMEOUT, read=_PREVIEW_TIMEOUT),
                                )
                            except Exception as exc:
                                future.set_exception(exc)
                            else:
                                future.set_result(client)
                    finally:
                        opening_slots.release()
            finally:
                background_slots.release()

        workers = 1 if quick else min(len(futures), _REVIEW_WORKERS)
        for _ in range(workers - 1):
            with suppress(RuntimeError):
                Thread(target=warm, name="gformbot-review", daemon=True).start()
        warm()
        if not self._released.wait(max(0, self._deadline - monotonic())):
            self.close()

    def take(self, config, limit):
        adopted = []
        reusable = config is self._config and monotonic() < self._deadline
        with self._lock:
            futures, self._futures = self._futures, []
            self._released.set()
        for future in futures:
            if future.cancel():
                continue  # Leave idle slots for ordinary submission setup.
            if reusable and len(adopted) < limit and future.done() and future.exception() is None:
                adopted.append(future)
            else:
                future.add_done_callback(_close_preview_client)
        return adopted

    def close(self):
        self.take(None, 0)


@contextmanager
def _connections(config, count, preview=None):
    closing = Event()
    opened = SimpleQueue()

    def open_client():
        with _OPENING_SLOTS:
            for attempt in range(2):
                if closing.is_set():
                    raise CancelledError()
                try:
                    client = Client(config, ssl_context=context, expected_fingerprint=expected_fingerprint)
                except _RETRYABLE_SETUP:
                    if attempt:
                        raise
                else:
                    opened.put(client)
                    return client

    pool = ThreadPoolExecutor(max_workers=count, thread_name_prefix="gformbot-submit")
    # Reserve one ordinary GET so approval always checks the current form.
    prefetched = preview.take(config, count - 1) if preview is not None else ()
    futures = []
    try:
        context = (preview.context if preview is not None else None) or _tls_context()
        expected_fingerprint = schema_fingerprint(config)
        try:
            for _ in range(count - len(prefetched)):
                futures.append(pool.submit(open_client))
            futures.extend(prefetched)
        except RuntimeError as exc:
            raise ValueError("Could not start every submission worker. No responses were sent.") from exc
        yield pool, futures
    finally:
        closing.set()
        pool.shutdown(wait=True, cancel_futures=True)
        for future in prefetched:
            future.add_done_callback(_close_preview_client)
        while not opened.empty():
            opened.get_nowait().close()


def _send(client, body, launch, stopped, paused):
    launch.wait()
    if stopped.requested or paused.is_set():
        return "prepared", None, ()
    try:
        message, confirmations = client._submit_prepared(body)
    except SubmissionRejectedError as exc:
        paused.set()
        return "prepared", str(exc), ()
    except SubmissionUncertainError as exc:
        paused.set()
        return "uncertain", str(exc), ()
    except (Exception, KeyboardInterrupt):
        paused.set()
        return "uncertain", "The request ended before a confirmation could be saved.", ()
    return "confirmed", message, confirmations


def _save_group(runner, group, prepared):
    session, config, recorder = runner.session, runner.config, runner.followups
    states, activity, followups, observed = {}, [], [], []
    for index, (state, message, confirmations) in group.items():
        states[index] = state
        if message is None:
            continue  # This worker stopped before sending a request.
        original = runner.original(index)
        _, notes, answer = prepared[index - 1]
        activity.append(
            (
                original,
                _ACTIVITY_STATUS[state],
                message,
                answer,
                config.log_file,
                config.url,
                config.form_title,
            )
        )
        values = recorder.collect([*notes, (0, "confirmation", confirmations)], config.url)
        observed.append((original, values))
        followups.extend(
            (original, section, stage, block, config.log_file, recorder.title)
            for section, stage, block in values
        )
    session.settle_wave(states, activity=activity, followups=followups)
    for original, values in observed:
        recorder.remember(original, values)


def _receipt_group(receipts, pending):
    try:
        index, future = receipts.get(timeout=_INTERRUPT_INTERVAL)
    except Empty:
        return {}
    group = {index: future.result()}
    deadline = monotonic() + _RECEIPT_WINDOW
    while len(group) < pending and (remaining := deadline - monotonic()) > 0:
        try:
            index, future = receipts.get(timeout=remaining)
        except Empty:
            break
        group[index] = future.result()
    return group


def _summarize(runner, total, outcomes):
    confirmed = len(runner.session.confirmed)
    if confirmed == total == getattr(runner.config, "_requested_count", total):
        label = "response" if total == 1 else "responses"
        runner.ui._info(f"All {total} {label} submitted and confirmed.")
        return True

    labels = {"prepared": "rejected", "uncertain": "unconfirmed"}
    counts = Counter(
        labels[state] if message is not None else "not sent"
        for state, message, _ in outcomes.values()
        if state != "confirmed"
    )
    counts["not sent"] += len(runner.answers) - len(outcomes)
    summary = submission_counts(runner.config, confirmed, total)
    details = " · ".join(
        f"{counts[label]} {label}" for label in (*labels.values(), "not sent") if counts[label]
    )
    runner.ui._info(f"Finished: {summary}" + (f" · {details}." if details else "."))
    for state, label in labels.items():
        example = next(
            (
                (i, message)
                for i, (result, message, _) in sorted(outcomes.items())
                if result == state and message
            ),
            None,
        )
        if example:
            index, message = example
            runner.ui._info(f"Response {runner.original(index)} {label}: {message}")
    return confirmed == total


def _warmed_client(future, stopped, progress):
    while not stopped.requested:
        try:
            return future.result(timeout=_INTERRUPT_INTERVAL)
        except FutureTimeout:
            if future.done():
                return future.result()
    progress.stopping()
    raise KeyboardInterrupt


def _run_rolling(runner, pool, clients, prepared, stopped, progress):
    receipts = SimpleQueue()
    paused = Event()
    width = len(clients)
    outcomes = {}
    pending = 0
    dispatch_error = None

    def dispatch(indices):
        nonlocal pending, dispatch_error
        if not indices or stopped.requested or paused.is_set():
            return
        launch = Event()
        try:
            futures = []
            for index in indices:
                client = clients[(index - 1) % width]
                body = prepared[index - 1][0]
                futures.append(pool.submit(_send, client, body, launch, stopped, paused))
            if stopped.requested or paused.is_set():
                return
            runner.session.before_wave(indices)
            for index, future in zip(indices, futures, strict=True):
                future.add_done_callback(lambda result, index=index: receipts.put((index, result)))
            pending += len(indices)
        except BaseException as exc:
            paused.set()
            if not isinstance(exc, Exception):
                raise
            dispatch_error = exc
        finally:
            launch.set()

    progress.begin()
    dispatch(list(range(1, width + 1)))
    while pending:
        if stopped.requested:
            with suppress(OSError, ValueError):
                progress.stopping()
        group = _receipt_group(receipts, pending)
        if not group:
            continue
        try:
            _save_group(runner, group, prepared)
        except BaseException:
            paused.set()
            raise
        outcomes.update(group)
        pending -= len(group)
        with suppress(OSError, ValueError):
            progress.update(len(runner.session.confirmed))
        # Each slot retains its own form token and reusable connection.
        dispatch([index + width for index in group if index + width <= len(prepared)])
    if dispatch_error is not None:
        raise ValueError(f"Could not start more parallel submissions: {dispatch_error}") from dispatch_error
    return outcomes


def run_wave(runner, *, preview=None):
    session, config = runner.session, runner.config
    if session is None:
        raise ValueError("Parallel submissions require a saved response batch.")
    count = len(runner.answers)
    total = len(session.payload["responses"])
    log_answers = getattr(config, "_log_answers", False)
    session.start()
    config._plan_digest = session.digest
    sync_error = None
    with (
        SubmissionProgress(runner.ui.console, total, already_confirmed=len(session.confirmed)) as progress,
        _interrupt_flag() as stopped,
        _connections(config, min(count, MAX_IN_FLIGHT), preview) as (pool, warming),
    ):
        runner.validate_answers()
        try:
            clients = [_warmed_client(future, stopped, progress) for future in warming]
        except (HTTPError, OSError) as exc:
            raise ValueError("Could not prepare every form connection. No responses were sent.") from exc
        prepared = []
        for client, answer in zip(cycle(clients), runner.answers):
            observations = []
            body = client._prepare_submission(
                answer,
                observe=lambda *note, observations=observations: observations.append(note),
                validated=True,
            )
            recorded = json.dumps(answer, ensure_ascii=False, allow_nan=False) if log_answers else ""
            prepared.append((body, observations, recorded))
        outcomes = _run_rolling(runner, pool, clients, prepared, stopped, progress)
        try:
            session.finish_wave()
        except (OSError, ValueError) as exc:
            sync_error = exc
        else:
            config._plan_digest = session.digest
    complete = _summarize(runner, total, outcomes)
    if sync_error is not None:
        runner.ui._info(
            f"Results are saved in the submission journal. Could not update the batch file: {sync_error}"
        )
    if stopped.requested and not complete:
        runner.ui._info("Open Continue batches from Start to continue.")
        raise KeyboardInterrupt
    if not complete:
        runner.ui._info("Open Continue batches from Start to continue.")
    return complete
