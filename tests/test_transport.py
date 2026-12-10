"""HTTP protocol and acceptance boundaries, using only in-memory responses."""

import json
import ssl
import subprocess
import sys
import textwrap
from contextlib import nullcontext
from threading import Barrier, Event, Lock, Semaphore
from urllib.parse import parse_qs

import pytest
from test_inspector import URL, document, item
from test_routing import branch_items
from urllib3.exceptions import ReadTimeoutError

from gformbot import access, transport
from gformbot.access import FormAccessError, SubmissionRejectedError, SubmissionUncertainError
from gformbot.config import QuestionConfig, config_from_schema
from gformbot.inspector import parse_form_html, schema_fingerprint

FIELDS = '<input type="hidden" name="fbzx" value="fixture-token"><input type="hidden" name="pageHistory" value="0">'
CONFIRMED = '<div class="vHW8K">Thanks for testing!</div>'


class Response:
    def __init__(self, status, document, headers=None):
        self.status, self.headers = status, headers or {}
        self.data = document.encode()
        self.released = self.closed = False

    def read(self, limit):
        return self.data[:limit]

    def release_conn(self):
        self.released = True

    def close(self):
        self.closed = True


class Pool:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []
        self.cleared = False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        response = next(self.responses)
        if isinstance(response, BaseException):
            raise response
        return response

    def clear(self):
        self.cleared = True


def fixture_client(monkeypatch, *responses, items=None, markup=None):
    markup = (
        document(items if items is not None else [item(1, "Answer", 0)]) + FIELDS
        if markup is None
        else markup
    )
    config = config_from_schema(parse_form_html(markup, URL))
    pool = Pool([Response(200, markup), *responses])
    options = []
    monkeypatch.setattr(transport.urllib3, "PoolManager", lambda **kwargs: options.append(kwargs) or pool)
    return config, pool, options


@pytest.mark.parametrize("short_link", [False, True])
def test_form_setup_classifies_each_page_once(monkeypatch, short_link):
    markup = document([item(1, "Answer", 0)]) + FIELDS
    config = config_from_schema(parse_form_html(markup, URL))
    fingerprint = schema_fingerprint(config)
    responses = [Response(200, markup)]
    expected = [URL]
    if short_link:
        config.url = "https://forms.gle/fixture"
        responses.insert(0, Response(302, "", {"Location": URL}))
        expected.insert(0, config.url)
    pool = Pool(responses)
    monkeypatch.setattr(transport.urllib3, "PoolManager", lambda **kw: pool)
    calls = []
    classify = access.classify_access

    def record(document, url, status):
        calls.append(url)
        return classify(document, url, status)

    monkeypatch.setattr(access, "classify_access", record)
    with transport.Client(config, expected_fingerprint=fingerprint):
        assert calls == expected
    assert [(method, url) for method, url, _ in pool.calls] == [("GET", url) for url in expected]


@pytest.mark.parametrize("url", [URL, "https://forms.gle/fixture"])
@pytest.mark.parametrize("status", [200, 302])
def test_form_setup_preserves_access_error_before_parsing_or_redirecting(monkeypatch, url, status):
    markup = document([item(1, "Answer", 0)]) + FIELDS
    config = config_from_schema(parse_form_html(markup, URL))
    config.url = url
    markup += '<div class="freebirdFormviewerViewResponseStatus">No longer accepting responses</div>'
    headers = {"Location": URL} if status == 302 else {}
    pool = Pool([Response(status, markup, headers)])
    monkeypatch.setattr(transport.urllib3, "PoolManager", lambda **kw: pool)
    with pytest.raises(FormAccessError) as failure:
        transport.Client(config)
    assert failure.value.state == "closed"
    assert [method for method, *_ in pool.calls] == ["GET"]
    assert pool.cleared


def test_one_pool_submits_exact_profiles_without_retrying_or_following_post_redirects(monkeypatch):
    config, pool, options = fixture_client(monkeypatch, Response(200, CONFIRMED), Response(200, CONFIRMED))
    intents = []
    with transport.Client(config) as client:
        for answer in ("Roads, footpaths | 😀", "[literal] =SUM(1,2)"):
            assert client.submit({1: answer}, before_submit=lambda: intents.append(len(pool.calls)))[0]
    assert intents == [1, 2]
    assert [call[0] for call in pool.calls] == ["GET", "POST", "POST"]
    assert options[0]["retries"] is False
    assert options[0]["cert_reqs"] == "CERT_REQUIRED"
    for _, _, kwargs in pool.calls:
        assert kwargs["retries"] is False and kwargs["redirect"] is False
    assert parse_qs(pool.calls[1][2]["body"].decode())["entry.1"] == ["Roads, footpaths | 😀"]
    assert parse_qs(pool.calls[2][2]["body"].decode())["entry.1"] == ["[literal] =SUM(1,2)"]
    assert pool.cleared


@pytest.mark.parametrize(
    "answer,history,present,absent",
    [
        ({1: "Student", 2: "Math", 4: "Hello"}, "0,1,3", {"entry.2", "entry.4"}, {"entry.3"}),
        ({1: "Worker", 3: "Teacher", 4: "Hello"}, "0,2,3", {"entry.3", "entry.4"}, {"entry.2"}),
        ({1: "Skip"}, "0", {"entry.1"}, {"entry.2", "entry.3", "entry.4"}),
    ],
)
def test_only_the_selected_route_is_encoded(monkeypatch, answer, history, present, absent):
    config, pool, _ = fixture_client(monkeypatch, Response(200, CONFIRMED), items=branch_items())
    with transport.Client(config) as client:
        client.submit(answer)
    fields = parse_qs(pool.calls[1][2]["body"].decode(), keep_blank_values=True)
    assert fields["pageHistory"] == [history]
    assert present <= fields.keys() and not absent & fields.keys()
    assert json.loads(fields["partialResponse"][0]) == [None, None, "fixture-token"]


@pytest.mark.parametrize(
    "question,value,expected",
    [
        (
            QuestionConfig(1, "Choices", "checkbox", entry_id="1"),
            ["Roads, paths", "Trees"],
            {"entry.1": ["Roads, paths", "Trees"]},
        ),
        (
            QuestionConfig(1, "Choice", "radio", entry_id="1", allow_other=True),
            {"choices": [], "other": "Rust, C++"},
            {"entry.1": ["__other_option__"], "entry.1.other_option_response": ["Rust, C++"]},
        ),
        (
            QuestionConfig(1, "Date", "date", entry_id="1", date_include_time=True),
            "2028-02-29 00:05",
            {
                "entry.1_year": ["2028"],
                "entry.1_month": ["2"],
                "entry.1_day": ["29"],
                "entry.1_hour": ["00"],
                "entry.1_minute": ["05"],
            },
        ),
        (
            QuestionConfig(1, "Date", "date", entry_id="1", date_include_year=False),
            "02-29",
            {"entry.1_month": ["2"], "entry.1_day": ["29"]},
        ),
        (
            QuestionConfig(1, "Clock", "time", entry_id="1"),
            "00:05",
            {"entry.1_hour": ["00"], "entry.1_minute": ["05"]},
        ),
        (
            QuestionConfig(1, "Elapsed", "duration", entry_id="1"),
            "27:15:03",
            {"entry.1_hour": ["27"], "entry.1_minute": ["15"], "entry.1_second": ["03"]},
        ),
        (
            QuestionConfig(1, "Email", "text", entry_id="emailAddress"),
            "fictional@example.test",
            {"emailAddress": ["fictional@example.test"]},
        ),
    ],
)
def test_google_field_encoding_preserves_complete_values(question, value, expected):
    from urllib.parse import urlencode

    fields = parse_qs(urlencode(transport._values(question, value)), keep_blank_values=True)
    for key, values in expected.items():
        assert fields[key] == values
    if question.qtype in {"checkbox", "radio"}:
        assert fields["entry.1_sentinel"] == [""]


def test_local_http_validation_sends_no_post_and_has_no_confirmation(monkeypatch):
    config, pool, _ = fixture_client(monkeypatch)
    observed = []
    with transport.Client(config) as client:
        assert client.validate({1: "Exact answer"}, observe=lambda *args: observed.append(args))[0]
    assert [call[0] for call in pool.calls] == ["GET"]
    assert all(stage != "confirmation" for _, stage, _ in observed)


def test_journal_intent_can_abort_before_any_post(monkeypatch):
    config, pool, _ = fixture_client(monkeypatch)

    def unavailable():
        raise OSError("journal unavailable")

    with transport.Client(config) as client, pytest.raises(OSError, match="journal unavailable"):
        client.submit({1: "Answer"}, before_submit=unavailable)
    assert [call[0] for call in pool.calls] == ["GET"]


@pytest.mark.parametrize(
    "response",
    [
        Response(200, "<h1>An unfamiliar result</h1>"),
        Response(200, '<script>var text="Thanks for testing!"</script>'),
        Response(200, '<div hidden class="vHW8K">Thanks for testing!</div>'),
        Response(200, CONFIRMED + '<input name="entry.1">'),
        Response(200, CONFIRMED + '<div class="g-recaptcha"></div>'),
        Response(200, '<div class="vHW8K">Different confirmation</div>'),
        Response(200, "<h1>You have already responded</h1>"),
        Response(403, "<h1>You need permission</h1>"),
        Response(429, '<div role="alert">Please wait</div>'),
        Response(400, '<div class="g-recaptcha"></div>'),
        Response(503, ""),
        OSError("private transport details"),
    ],
)
def test_unproven_acceptance_is_uncertain_and_never_retried(monkeypatch, response):
    config, pool, _ = fixture_client(monkeypatch, response)
    observed, intents = [], []
    with transport.Client(config) as client, pytest.raises(SubmissionUncertainError):
        client.submit(
            {1: "Answer"},
            before_submit=lambda: intents.append(True),
            observe=lambda *args: observed.append(args),
        )
    assert intents == [True]
    assert [call[0] for call in pool.calls] == ["GET", "POST"]
    assert all(stage != "confirmation" for _, stage, _ in observed)
    assert pool.cleared


@pytest.mark.parametrize(
    "reply, reason",
    [
        (Response(200, "<p>Unexpected reply</p>"), "HTTP 200 without an acceptance message"),
        (Response(200, '<div class="vHW8K">Different receipt</div>'), "unexpected acceptance message"),
        (Response(429, ""), "HTTP 429"),
        (TimeoutError(), "timed out while waiting"),
    ],
)
def test_uncertain_receipt_names_the_reply_category(monkeypatch, reply, reason):
    config, _, _ = fixture_client(monkeypatch, reply)
    with transport.Client(config) as client, pytest.raises(SubmissionUncertainError, match=reason):
        client.submit({1: "Answer"})


@pytest.mark.parametrize(
    "document,status", [(FIELDS, 200), ('<div role="alert">Invalid answer</div>', 200), ("", 400)]
)
def test_definitive_rejection_remains_distinct_from_uncertainty(monkeypatch, document, status):
    config, pool, _ = fixture_client(monkeypatch, Response(status, document))
    with transport.Client(config) as client, pytest.raises(SubmissionRejectedError):
        client.submit({1: "Answer"})
    assert [call[0] for call in pool.calls] == ["GET", "POST"]


def test_accepted_followups_are_observed_only_after_positive_confirmation(monkeypatch):
    response = CONFIRMED.replace(
        "Thanks for testing!", 'Thanks for testing!<a href="https://discord.gg/public"></a>'
    )
    config, pool, _ = fixture_client(monkeypatch, Response(200, response))
    observed = []
    with transport.Client(config) as client:
        assert client.submit({1: "Answer"}, observe=lambda *args: observed.append(args))[0]
    assert observed[-1] == (
        0,
        "confirmation",
        [{"text": "Thanks for testing!", "links": ["https://discord.gg/public"]}],
    )
    assert len(pool.calls) == 2


def test_followup_storage_failure_cannot_undo_acceptance(monkeypatch):
    config, pool, _ = fixture_client(monkeypatch, Response(200, CONFIRMED))

    def observe(section, stage, blocks):
        if stage == "confirmation":
            raise OSError("closed storage")

    with transport.Client(config) as client:
        assert client.submit({1: "Answer"}, observe=observe)[0]
    assert [call[0] for call in pool.calls] == ["GET", "POST"]


@pytest.mark.parametrize(
    "destination", [URL, "https://accounts.google.com/ServiceLogin", "https://other.test/formResponse"]
)
def test_submission_redirect_outside_confirmation_is_uncertain_without_following(monkeypatch, destination):
    config, pool, _ = fixture_client(monkeypatch, Response(302, "", {"Location": destination}))
    with transport.Client(config) as client, pytest.raises(SubmissionUncertainError):
        client.submit({1: "Answer"})
    assert [call[0] for call in pool.calls] == ["GET", "POST"]


def test_same_form_confirmation_redirect_uses_one_get_and_never_repeats_post(monkeypatch):
    config, pool, _ = fixture_client(
        monkeypatch, Response(303, "", {"Location": "./formResponse?done=1"}), Response(200, CONFIRMED)
    )
    with transport.Client(config) as client:
        assert client.submit({1: "Answer"})[0]
    assert [call[0] for call in pool.calls] == ["GET", "POST", "GET"]


@pytest.mark.parametrize("restriction", ["requires_signin", "one_response", "email_collection"])
def test_account_restrictions_fail_before_constructing_a_connection_pool(monkeypatch, restriction):
    config = config_from_schema(parse_form_html(document([item(1, "Answer", 0)]), URL))
    setattr(config, restriction, "verified" if restriction == "email_collection" else True)
    monkeypatch.setattr(
        transport.urllib3, "PoolManager", lambda **kw: pytest.fail("Restricted client created a pool")
    )
    with pytest.raises(FormAccessError):
        transport.Client(config)


@pytest.mark.parametrize("mutation", ["schema", "instructions", "missing_fields", "challenge"])
def test_changed_or_unrecognized_snapshot_stops_before_post_and_closes_pool(monkeypatch, mutation):
    initial = document([item(1, "Answer", 0)]) + FIELDS
    config = config_from_schema(parse_form_html(initial, URL))
    current = initial
    if mutation == "schema":
        current = document([item(1, "Changed question", 0)]) + FIELDS
    elif mutation == "instructions":
        config.instructions = [{"page": 1, "title": "Old directions"}]
    elif mutation == "missing_fields":
        current = document([item(1, "Answer", 0)])
    else:
        current += '<div class="g-recaptcha"></div>'
    pool = Pool([Response(200, current)])
    monkeypatch.setattr(transport.urllib3, "PoolManager", lambda **kw: pool)
    with pytest.raises(ValueError):
        transport.Client(config)
    assert [call[0] for call in pool.calls] == ["GET"]
    assert pool.cleared


def test_supplied_csv_full_cli_runs_without_ai_or_browser_automation(tmp_path):
    script = textwrap.dedent("""
        import importlib.abc
        import json
        import sys
        from email.message import Message
        from io import BytesIO
        from pathlib import Path

        forbidden = ("selenium", "gformbot.browser", "gformbot.selenium_runtime", "gformbot._vendor.selenium", "gformbot.chatgpt", "gformbot.chatgpt_http")
        class Guard(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if any(fullname == name or fullname.startswith(name + ".") for name in forbidden):
                    raise AssertionError("Supplied data imported " + fullname)
        sys.meta_path.insert(0, Guard())
        from click.testing import CliRunner
        from gformbot import cli, inspector, transport

        url = "https://docs.google.com/forms/d/e/offline_fixture/viewform"
        metadata = ["Description", [[101, "Answer", None, 0, [[1, None, 1]]]], ["Recorded"]] + [None] * 5 + ["Form"]
        document = "<script>FB_PUBLIC_LOAD_DATA_=" + json.dumps([None, metadata]) + ";</script>"
        document += '<input type="hidden" name="fbzx" value="fixture"><input type="hidden" name="pageHistory" value="0">'
        class ReadResponse(BytesIO):
            def __init__(self):
                super().__init__(document.encode())
                self.url, self.headers = url, Message()
        inspector.urlopen = lambda *a, **kw: ReadResponse()
        calls = []
        def request(self, method, target, body=None):
            calls.append((method, body))
            return 200, {}, document if method == "GET" else '<div class="vHW8K">Recorded</div>'
        transport.Client._request = request
        cli._ask_confirm = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Unexpected Yes prompt"))
        cli._ask_select = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Unexpected review menu"))
        data = Path("supplied.csv")
        data.write_text("Q1\\nExact imported profile\\n", encoding="utf-8")
        before = data.read_bytes()
        result = CliRunner().invoke(cli.cli, ["generate", url, "--data", str(data)])
        assert result.exit_code == 0, repr(result.exception) + result.output
        assert [method for method, _ in calls] == ["GET", "POST"]
        assert b"Exact+imported+profile" in calls[-1][1]
        assert data.read_bytes() == before
        assert not any(name in sys.modules for name in forbidden)
    """)
    completed = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, capture_output=True, text=True, timeout=30
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


@pytest.mark.parametrize(
    "case",
    ["confirmed", "log answers", "mixed", "interrupted", "changed plan", "closed display", "warmup failed"],
)
def test_parallel_cli_uses_verified_receipts_and_preserves_partial_results(case, monkeypatch, tmp_path):
    from click.testing import CliRunner

    from gformbot import cli, submission_wave
    from gformbot.state import Journal, Session

    markup = document([item(1, "Answer", 0)]) + FIELDS
    config = config_from_schema(parse_form_html(markup, URL))
    monkeypatch.setattr(cli, "_run_inspect", lambda *args, **kwargs: config)
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "input.csv"
    data.write_text("Q1\ncafé\nsecond\nthird\n", encoding="utf-8")
    parallel = Barrier(3, timeout=10)
    lock = Lock()
    opened, posted = [], []
    stop = submission_wave._Stop()
    partial = case in {"mixed", "interrupted"}

    def request(self, method, url, body=None):
        if method == "GET":
            with lock:
                opened.append(self)
                if case == "warmup failed" and len(opened) == 2:
                    raise OSError("offline")
            return 200, {}, markup
        value = parse_qs(body.decode())["entry.1"][0]
        with lock:
            assert self in opened and len(opened) == 3
            posted.append(value)
        parallel.wait()
        if case == "interrupted" and value == "third":
            stop.request()
        if partial and value == "second":
            return 429, {}, '<p role="alert">Please wait</p>'
        if partial and value == "third":
            return 400, {}, ""
        return 200, {}, CONFIRMED

    def prevent_plan_sync(self):
        raise OSError("plan moved")

    def closed_progress(self, count):
        raise OSError("output closed")

    monkeypatch.setattr(transport.Client, "_request", request)
    monkeypatch.setattr(submission_wave, "_interrupt_flag", lambda: nullcontext(stop))
    if case == "changed plan":
        monkeypatch.setattr(Session, "finish_wave", prevent_plan_sync)
    if case == "closed display":
        monkeypatch.setattr(submission_wave.SubmissionProgress, "update", closed_progress)
    args = ["generate", URL, "--parallel", "--data", str(data), "-n", "3"]
    if case == "log answers":
        args.append("--log-answers")
    result = CliRunner().invoke(cli.cli, args)
    receipts = Journal.read_wave_activity(tmp_path / "gformbot-runs.csv")
    if case == "warmup failed":
        assert not posted and not receipts
        assert "No responses were sent" in str(result.exception)
        return
    assert len(opened) == 3 and len(set(opened)) == 3
    assert sorted(posted) == ["café", "second", "third"]
    assert "Confirming submissions" in result.output
    assert "Response 1 submitted" not in result.output
    if partial:
        assert result.exit_code == 1
        assert "1/3 submitted" in result.output and "1 rejected" in result.output
        assert "1 unconfirmed" in result.output and "All 3" not in result.output
        assert {row["run"]: row["status"] for row in receipts} == {"1": "OK", "2": "UNCERTAIN", "3": "ERROR"}
    else:
        assert result.exit_code == 0, repr(result.exception) + result.output
        assert "All 3 responses submitted and confirmed." in result.output
        assert all(row["status"] == "OK" for row in receipts)
    paths = list(tmp_path.glob("gformbot-responses*.json"))
    if case == "changed plan":
        assert "Could not update the batch file" in result.output
    assert len(paths) == (1 if partial or case == "changed plan" else 0)
    assert len(receipts) == 3
    if case == "log answers":
        assert sorted(json.loads(row["answers"])["1"] for row in receipts) == sorted(posted)
    else:
        assert all(row["answers"] == "" for row in receipts)
    blocks = Journal("").followups(log_path=tmp_path / "gformbot-runs.csv")
    assert sum(block["stage"] == "confirmation" for block in blocks) == (1 if partial else 3)
    assert data.read_text(encoding="utf-8").splitlines() == ["Q1", "café", "second", "third"]


@pytest.mark.parametrize("ambiguous", [False, True])
def test_parallel_refills_one_slot_and_holds_new_claims_after_uncertainty(monkeypatch, tmp_path, ambiguous):
    from click.testing import CliRunner

    from gformbot import cli, submission_wave
    from gformbot.state import Journal, Session, UncertainSubmission

    markup = document([item(1, "Answer", 0)]) + FIELDS
    config = config_from_schema(parse_form_html(markup, URL))
    config.min_delay = config.max_delay = 0
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_run_inspect", lambda *args, **kwargs: config)
    monkeypatch.setattr(submission_wave, "MAX_IN_FLIGHT", 2)
    data = tmp_path / "input.csv"
    data.write_text("Q1\n1\n2\n3\n4\n5\n", encoding="utf-8")

    first_pair = Barrier(2, timeout=8)
    release_slow = Event()
    lock = Lock()
    active, posted = set(), []
    peak = 0

    def request(self, method, url, body=None):
        nonlocal peak
        if method == "GET":
            return 200, {}, markup
        index = int(parse_qs(body.decode())["entry.1"][0])
        with lock:
            posted.append(index)
            active.add(index)
            peak = max(peak, len(active))
        try:
            if index <= 2:
                first_pair.wait()
            if index == 2:
                assert release_slow.wait(timeout=8), "The slow slot never saw a refill or a saved failure."
            if index > 2 and not release_slow.is_set():
                with lock:
                    assert 2 in active
                    release_slow.set()
            return 200, {}, "<p>Unknown outcome</p>" if ambiguous and index == 1 else CONFIRMED
        finally:
            with lock:
                active.remove(index)

    settle_wave = Session.settle_wave

    def settle(self, outcomes, **kwargs):
        settle_wave(self, outcomes, **kwargs)
        if "uncertain" in outcomes.values():
            release_slow.set()

    monkeypatch.setattr(transport.Client, "_request", request)
    monkeypatch.setattr(Session, "settle_wave", settle)
    cli_runner = CliRunner()
    result = cli_runner.invoke(cli.cli, ["generate", URL, "--parallel", "--data", str(data), "-n", "5"])

    sent = [1, 2] if ambiguous else [1, 2, 3, 4, 5]
    assert sorted(posted) == sent
    assert peak == 2 and not active
    receipts = Journal.read_wave_activity(tmp_path / "gformbot-runs.csv")
    assert len(receipts) == len(sent)

    if ambiguous:
        assert result.exit_code == 1
        assert "1/5 submitted" in result.output
        assert "1 unconfirmed" in result.output and "3 not sent" in result.output
        assert "HTTP 200 without an acceptance message" in result.output
        assert Journal(receipts[0]["batch_id"]).states() == {1: "uncertain", 2: "confirmed"}
        (saved_batch,) = tmp_path.glob("gformbot-responses*.json")
        retry = cli_runner.invoke(cli.cli, ["generate", URL, "--parallel", "--data", str(saved_batch)])
        assert isinstance(retry.exception, UncertainSubmission)
        assert sorted(posted) == sent
    else:
        assert result.exit_code == 0, repr(result.exception) + result.output
        assert "All 5 responses submitted and confirmed." in result.output
        assert not list(tmp_path.glob("gformbot-responses*.json"))


def test_parallel_warmup_shares_verified_tls_and_bounds_connection_opening(monkeypatch):
    from gformbot import submission_wave

    markup = document([item(1, "Answer", 0)]) + FIELDS
    config = config_from_schema(parse_form_html(markup, URL))
    cap = submission_wave._MAX_WARMING
    assert (cap, submission_wave.MAX_IN_FLIGHT) == (24, 32)
    ready, release, overflow = Event(), Event(), Event()
    active = 0
    lock = Lock()
    pools, options = [], []

    class WarmPool(Pool):
        def request(self, method, url, **kwargs):
            nonlocal active
            with lock:
                active += 1
                if active == cap:
                    ready.set()
                elif active > cap:
                    overflow.set()
            try:
                assert release.wait(timeout=8)
                return super().request(method, url, **kwargs)
            finally:
                with lock:
                    active -= 1

    def make_pool(**kwargs):
        pool = WarmPool([Response(200, markup)])
        with lock:
            pools.append(pool)
            options.append(kwargs)
        return pool

    monkeypatch.setattr(transport.urllib3, "PoolManager", make_pool)
    with submission_wave._connections(config, cap + 2) as (_, futures):
        try:
            assert ready.wait(timeout=8)
            assert not overflow.wait(timeout=0.25)
        finally:
            release.set()
        for future in futures:
            assert future.result().token == "fixture-token"
    assert len(options) == len(pools) == cap + 2
    context = options[0]["ssl_context"]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname and context.cert_store_stats()["x509_ca"] > 0
    assert all(o["ssl_context"] is context and "ca_certs" not in o for o in options)
    assert all(p.cleared and [method for method, _, _ in p.calls] == ["GET"] for p in pools)


def test_aborted_parallel_setup_does_not_open_waiting_connections(monkeypatch):
    from gformbot import submission_wave

    markup = document([item(1, "Answer", 0)]) + FIELDS
    config = config_from_schema(parse_form_html(markup, URL))
    started, release = Event(), Event()
    calls = []

    def request(self, method, url, body=None):
        calls.append(method)
        started.set()
        assert release.wait(timeout=8)
        return 200, {}, markup

    class ReleasingPool(submission_wave.ThreadPoolExecutor):
        def shutdown(self, *args, **kwargs):
            release.set()
            return super().shutdown(*args, **kwargs)

    monkeypatch.setattr(submission_wave, "_OPENING_SLOTS", Semaphore(1))
    monkeypatch.setattr(submission_wave, "ThreadPoolExecutor", ReleasingPool)
    monkeypatch.setattr(transport.Client, "_request", request)
    with submission_wave._connections(config, 8):
        assert started.wait(timeout=8)
    assert calls == ["GET"]


@pytest.mark.parametrize("case", ["submit", "back", "changed", "expired", "timeout", "busy"])
def test_prepared_parallel_batch_warms_while_waiting_for_submit(monkeypatch, tmp_path, case):
    from time import monotonic

    from click import Context

    from gformbot import cli, submission_wave
    from gformbot.state import Journal, batch_id

    markup = document([item(1, "Answer", 0)]) + FIELDS
    config = config_from_schema(parse_form_html(markup, URL))
    answers = [{1: "First prepared answer"}, {1: "Second prepared answer"}]
    if case == "back":
        answers.append({1: "Queued third answer"})
        monkeypatch.setattr(submission_wave, "_REVIEW_SLOTS", Semaphore(1))
    config.count = len(answers)
    monkeypatch.chdir(tmp_path)
    plan = cli._save_plan(config, answers, cleanup_on_success=False)
    journal = Journal(batch_id(json.loads(plan.read_text(encoding="utf-8"))))

    speculative, fresh, posted, closed = [], [], [], []
    ready, cleaned, released, allowed = Event(), Event(), Event(), Event()
    lock = Lock()
    offset = 0
    warmups = []
    original_warmup = submission_wave.SubmissionWarmup

    def warmup(*args, **kwargs):
        preview = original_warmup(*args, **kwargs)
        warmups.append(preview)
        return preview

    def request(self, method, url, body=None):
        if method == "GET":
            if self._initial_timeout is not None:
                speculative.append(self)
                ready.set()
                if case in {"back", "busy"}:
                    assert released.wait(timeout=8), "The CLI waited for the speculative GET."
                if case == "timeout":
                    raise OSError("Timed out during review")
            else:
                fresh.append(self)
                if case == "changed":
                    return 200, {}, document([item(1, "Changed answer prompt", 0)]) + FIELDS
            return 200, {}, markup
        assert method == "POST" and allowed.is_set()
        value = parse_qs(body.decode())["entry.1"][0]
        with lock:
            posted.append((self, value))
        return 200, {}, CONFIRMED

    close = transport.Client.close

    def close_client(self):
        close(self)
        with lock:
            closed.append(self)
            if self in speculative:
                cleaned.set()

    def choose(count):
        nonlocal offset
        assert count == len(answers)
        assert ready.wait(timeout=5), "The parallel connections did not start before the action menu."
        assert not posted and not fresh and journal.states() == {}
        if case in {"submit", "changed", "expired"}:
            warmups[0]._futures[0].result(timeout=5)
        if case == "expired":
            offset = submission_wave._PREVIEW_LIFETIME + 1
        if case == "back":
            return "back"
        allowed.set()
        return "submit"

    monkeypatch.setattr(transport.Client, "_request", request)
    monkeypatch.setattr(transport.Client, "close", close_client)
    monkeypatch.setattr(submission_wave, "monotonic", lambda: monotonic() + offset)
    monkeypatch.setattr(submission_wave, "SubmissionWarmup", warmup)
    monkeypatch.setattr(cli, "_next_action", choose)
    try:
        with Context(cli.cli) as ctx:
            ctx.meta[cli._PARALLEL_SUBMISSION] = True
            cli._manage_batch(config, answers, plan, keep_files=True)
        if case in {"back", "busy"}:
            assert not cleaned.is_set(), "The menu waited for the active connection."
    finally:
        released.set()

    assert cleaned.wait(timeout=5)
    assert len(speculative) == 1 and set(closed) == set(speculative + fresh)
    assert plan.is_file()
    if case in {"submit", "expired", "timeout", "busy"}:
        assert len(fresh) == (1 if case == "submit" else 2)
        expected = fresh + speculative if case == "submit" else fresh
        assert {client for client, _ in posted} == set(expected)
        assert sorted(value for _, value in posted) == [row[1] for row in answers]
        assert journal.states() == {1: "confirmed", 2: "confirmed"}
    else:
        assert len(fresh) == (1 if case == "changed" else 0)
        assert not posted and journal.states() == {}


@pytest.mark.parametrize(
    "first_error", [TimeoutError("connect timed out"), ReadTimeoutError(None, URL, "read timed out")]
)
def test_parallel_setup_retries_one_read_but_never_repeats_post(monkeypatch, first_error):
    from gformbot import submission_wave

    markup = document([item(1, "Answer", 0)]) + FIELDS
    config = config_from_schema(parse_form_html(markup, URL))
    calls = []

    def request(self, method, url, body=None):
        calls.append(method)
        if calls == ["GET"]:
            raise first_error
        if method == "POST":
            raise TimeoutError("submission timed out")
        return 200, {}, markup

    monkeypatch.setattr(transport.Client, "_request", request)
    with submission_wave._connections(config, 1) as (_, (future,)):
        client = future.result()
        with pytest.raises(SubmissionUncertainError):
            client.submit({1: "Exact answer"})
    assert calls == ["GET", "GET", "POST"]


@pytest.mark.parametrize(
    ("failure", "expected_exception", "attempts"),
    [
        (TimeoutError("connect timed out"), TimeoutError, 2),
        (ValueError("invalid form settings"), ValueError, 1),
        (ssl.SSLCertVerificationError("invalid certificate"), ssl.SSLCertVerificationError, 1),
        (403, FormAccessError, 1),
        (429, FormAccessError, 1),
    ],
    ids=["persistent-timeout", "invalid-form", "invalid-certificate", "restricted", "rate-limited"],
)
def test_parallel_setup_stops_retrying_read_failures(monkeypatch, failure, expected_exception, attempts):
    from gformbot import submission_wave

    markup = document([item(1, "Answer", 0)]) + FIELDS
    config = config_from_schema(parse_form_html(markup, URL))
    calls = []

    def request(self, method, url, body=None):
        calls.append(method)
        if isinstance(failure, Exception):
            raise failure
        return failure, {}, ""

    monkeypatch.setattr(transport.Client, "_request", request)
    with submission_wave._connections(config, 1) as (_, (future,)), pytest.raises(expected_exception):
        future.result()
    assert calls == ["GET"] * attempts


def test_speculative_and_foreground_gets_share_connection_limit(monkeypatch):
    from gformbot import submission_wave

    markup = document([item(1, "Answer", 0)]) + FIELDS
    config = config_from_schema(parse_form_html(markup, URL))
    review_ready, foreground_ready, overflow = Event(), Event(), Event()
    release, review_closed = Event(), Event()
    lock = Lock()
    active = peak = 0
    calls, speculative_clients = [], set()

    def request(self, method, url, body=None):
        nonlocal active, peak
        with lock:
            speculative = self._initial_timeout is not None
            calls.append((method, speculative))
            active += 1
            peak = max(peak, active)
            if active > 2:
                overflow.set()
            if speculative:
                speculative_clients.add(self)
                review_ready.set()
            else:
                foreground_ready.set()
        try:
            assert release.wait(timeout=8)
            return 200, {}, markup
        finally:
            with lock:
                active -= 1

    close = transport.Client.close

    def close_client(self):
        close(self)
        with lock:
            if self in speculative_clients:
                review_closed.set()

    monkeypatch.setattr(submission_wave, "_REVIEW_SLOTS", Semaphore(1))
    monkeypatch.setattr(submission_wave, "_OPENING_SLOTS", Semaphore(2))
    monkeypatch.setattr(transport.Client, "_request", request)
    monkeypatch.setattr(transport.Client, "close", close_client)
    preview = submission_wave.SubmissionWarmup(config, 2)
    try:
        assert review_ready.wait(timeout=5)
        with submission_wave._connections(config, 2, preview=preview) as (_, futures):
            try:
                assert foreground_ready.wait(timeout=5)
                assert not overflow.wait(timeout=0.25)
                with lock:
                    assert active == 2
            finally:
                release.set()
            for future in futures:
                assert future.result().token == "fixture-token"
    finally:
        release.set()
        preview.close()

    assert review_closed.wait(timeout=5)
    assert peak == 2
    assert calls == [("GET", True), ("GET", False), ("GET", False)]


@pytest.mark.parametrize("continue_to_submit", [False, True])
def test_short_quick_warmup_can_be_cancelled_before_opening_connections(monkeypatch, continue_to_submit):
    from gformbot import submission_wave

    markup = document([item(1, "Answer", 0)]) + FIELDS
    config = config_from_schema(parse_form_html(markup, URL))
    calls = []
    background = []

    def request(self, method, url, body=None):
        calls.append((method, self._initial_timeout))
        return 200, {}, markup

    class TrackingThread(submission_wave.Thread):
        def start(self):
            background.append(self)
            super().start()

    monkeypatch.setattr(submission_wave, "Thread", TrackingThread)
    monkeypatch.setattr(submission_wave, "_QUICK_WARMUP_DELAY", 60)
    monkeypatch.setattr(transport.Client, "_request", request)
    preview = submission_wave.SubmissionWarmup(config, 2, quick=True)
    try:
        if continue_to_submit:
            with submission_wave._connections(config, 2, preview=preview) as (_, futures):
                for future in futures:
                    assert future.result(timeout=5).token == "fixture-token"
    finally:
        preview.close()
        for worker in background:
            worker.join(timeout=2)
            assert not worker.is_alive()

    assert len(background) == 1
    assert calls == ([("GET", None)] * 2 if continue_to_submit else [])
