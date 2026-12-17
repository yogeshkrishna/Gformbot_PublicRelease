"""Run exact profiles over HTTP with durable submission boundaries."""

from __future__ import annotations

import random
import time


def submission_counts(config, confirmed, prepared):
    requested = getattr(config, "_requested_count", prepared)
    skipped = requested - prepared
    if skipped:
        return f"{confirmed} of {requested} submitted · {skipped} skipped during generation"
    return f"{confirmed}/{requested} submitted"


class Runner:
    def __init__(self, config, answers, ui, session=None):
        self.config, self.answers, self.ui, self.session = config, answers, ui, session
        import uuid

        from .followups import Recorder
        from .state import Journal

        self.followups = Recorder(
            Journal(getattr(session, "identity", None) or str(uuid.uuid4())),
            getattr(config, "log_file", "gformbot-runs.csv"),
            getattr(config, "form_title", "Google Form"),
        )

    def original(self, index):
        return self.session.ids[index - 1] if self.session else index

    def log(self, index, ok, message, *, uncertain=False):
        from .logger import log_result

        context = {"batch_id": self.session.identity, "form_url": self.config.url} if self.session else {}
        if uncertain:
            context["uncertain"] = True
        log_result(
            self.config.log_file,
            self.original(index),
            self.answers[index - 1] if getattr(self.config, "_log_answers", False) else None,
            ok,
            message,
            form_title=self.config.form_title,
            **context,
        )

    def run(self, *, compact=False, parallel=False, preview=None):
        from .access import require_public_form
        from .config import validate_config
        from .logger import validate_log_path
        from .routing import Routing

        try:
            c = self.config
            validate_config(c)
            if len(self.answers) != c.count:
                raise ValueError("Response count does not match prepared answers.")
            c._routing = Routing(c)
            validate_log_path(c.log_file)
            require_public_form(c)
            if parallel:
                from .submission_wave import run_wave

                return run_wave(self, preview=preview)
            self.validate_answers()
            self.followups.journal.register_activity_log(c.log_file)
            return self._http(compact=compact)
        finally:
            self.followups.show(self.ui)

    def validate_answers(self):
        from .generator import validate_answer

        c = self.config
        self.answers = [validate_answer(c, answer, routing=c._routing) for answer in self.answers]

    def _submit_one(self, client, index, answer, *, claim=None):
        observations = []
        original, url = self.original(index), self.config.url

        def save_observations():
            if observations:
                self.followups.record_many(observations, original, url)
                observations.clear()

        def observe(section, stage, blocks):
            if stage == "confirmation":
                save_observations()
                self.followups.record(blocks, original, section, stage, url)
            else:
                observations.append((section, stage, blocks))

        def before_submit():
            save_observations()
            if claim is not None:
                claim()
            elif self.session:
                self.session.before_submit(index)

        try:
            return client.submit(answer, observe=observe, before_submit=before_submit)
        finally:
            save_observations()

    def _batch_counts(self, completed):
        if self.session:
            return submission_counts(
                self.config, len(self.session.confirmed), len(self.session.payload["responses"])
            )
        return submission_counts(self.config, completed, len(self.answers))

    def _http(self, *, compact=False):
        from .access import SubmissionRejectedError, SubmissionUncertainError
        from .config import clean_path
        from .transport import Client

        c, ui = self.config, self.ui
        if not compact:
            ui._section("Submitting responses")
        completed = 0
        if self.session:
            self.session.start()
            c._plan_digest = self.session.digest
        with Client(c) as client:
            for index, answer in enumerate(self.answers, 1):
                original = self.original(index)
                try:
                    try:
                        ok, message = self._submit_one(client, index, answer)
                        if not ok:
                            raise SubmissionRejectedError(message)
                    except SubmissionUncertainError as exc:
                        if self.session:
                            self.session.failed(index, uncertain=True)
                        self.log(index, False, str(exc), uncertain=True)
                        raise ValueError(
                            f"Response {original} is uncertain. Check the form before retrying: {exc}"
                        ) from exc
                    except SubmissionRejectedError as exc:
                        if self.session:
                            self.session.failed(index, uncertain=False)
                        self.log(index, False, str(exc))
                        raise ValueError(f"Response {original} was rejected: {exc}") from exc
                except Exception as exc:
                    raise ValueError(
                        f"Response {original} failed after {completed}/{len(self.answers)} submitted: {exc}"
                    ) from exc

                if self.session:
                    try:
                        self.session.confirm(index)
                    except Exception as exc:
                        if original in self.session.confirmed:
                            raise ValueError(
                                f"Response {original} submitted and recorded. Could not save the batch file: "
                                f"{exc}. Stopped with {self._batch_counts(completed)}."
                            ) from exc
                        raise ValueError(
                            f"Google accepted response {original}. Could not record the confirmation in the "
                            f"journal: {exc}. Check the form before retrying."
                        ) from exc
                    c._plan_digest = self.session.digest
                completed += 1
                try:
                    self.log(index, True, message)
                except Exception as exc:
                    raise ValueError(
                        f"Response {original} submitted. Could not save the activity log: {exc}. "
                        f"Stopped with {self._batch_counts(completed)}."
                    ) from exc
                ui._info(f"[{completed}/{len(self.answers)}] Response {original} submitted")
                if index < len(self.answers) and c.max_delay:
                    time.sleep(random.uniform(c.min_delay, c.max_delay))
        ui._info(f"Finished: {self._batch_counts(completed)}. Log: {clean_path(c.log_file).resolve()}")
        return True
