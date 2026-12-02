from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QComboBox, QMainWindow, QMessageBox

from tutor_assistant.application.transcription_queue import (
    TranscriptionPumpContext,
    TranscriptionQueueCoordinator,
)
from tutor_assistant.domain import Lesson, Student
from tutor_assistant.store import LessonStore
from tutor_assistant.transcription import EmptyTranscriptionError
from tutor_assistant.ui.recording_recovery_app import MainWindow
from tutor_assistant.ui.transcription_worker import TranscriptionWorker


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def _lesson(identifier: str) -> Lesson:
    return Lesson(
        lesson_id=identifier,
        student=Student(id=f"student_{identifier}", full_name=identifier),
        subject="mathematics",
        lesson_date=date(2026, 12, 2),
        topic="Тема",
    )


class FailureWindow(MainWindow):
    """Use production callbacks and queue; replace unrelated I/O and presentation."""

    def __init__(self, coordinator: TranscriptionQueueCoordinator) -> None:
        QMainWindow.__init__(self)
        self.transcription_queue_coordinator = coordinator
        self._cleanup_in_progress = False
        self._shutdown_requested = False
        self._normalization_cancellation = None
        self.transcription_worker = TranscriptionWorker(None)
        self.refreshes: list[str] = []
        self.student_content_page = SimpleNamespace(
            refresh_if_loaded=lambda: self.refreshes.append("library")
        )
        self.statuses: list[tuple[str, str]] = []

    def _set_status(self, message: str, tone: str = "normal") -> None:
        self.statuses.append((message, tone))

    def _refresh_teacher_cockpit(self) -> None:
        self.refreshes.append("cockpit")


@pytest.mark.parametrize("error_type", [EmptyTranscriptionError, FileNotFoundError, RuntimeError])
def test_production_transcription_failure_releases_queue(
    tmp_path: Path, application: QApplication, error_type: type[Exception],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = LessonStore(tmp_path / "lessons.sqlite3")
    coordinator = TranscriptionQueueCoordinator(store)
    for identifier in ("first", "second"):
        lesson = _lesson(identifier)
        store.save(lesson)
        coordinator.enqueue(lesson, tmp_path / f"{identifier}.wav")

    first = coordinator.pump(TranscriptionPumpContext())
    assert first is not None and first.job_id == "first"
    window = FailureWindow(coordinator)
    worker = window.transcription_worker
    worker.failed.connect(window._background_transcription_failed)
    try:
        # Exercise the actual Qt signal and effective production MRO.
        worker.failed.emit(first.job_id, error_type("ASR failure"), "diagnostic traceback")

        failed = coordinator.get(first.job_id)
        assert failed is not None
        assert failed.status.value == "failed"
        assert failed.error == "ASR failure"
        persisted = {job.lesson_id: job for job in store.list_transcription_jobs()}
        assert persisted[first.job_id].status == "failed"
        assert persisted[first.job_id].error == "ASR failure"
        assert persisted["second"].status == "running"
        assert coordinator.active is not None
        assert coordinator.active.id == "second"
        assert worker.pending.get_nowait()[0] == "second"
        worker.pending.task_done()

        # The final failing job also releases the queue, not just the first.
        worker.failed.emit("second", error_type("second failure"), "diagnostic traceback")
        assert coordinator.active is None
        assert coordinator.snapshot().unfinished_count == 0
        assert worker.pending.empty()
        persisted = {job.lesson_id: job for job in store.list_transcription_jobs()}
        assert persisted["second"].status == "failed"
        assert persisted["second"].error == "second failure"
        assert window.statuses[-1][1] == "error"
        assert window.refreshes == ["library", "cockpit", "library", "cockpit"]
        assert "diagnostic traceback" in caplog.text

        restored = TranscriptionQueueCoordinator(store)
        assert restored.restore_history(store.list(limit=1000), store.list_transcription_jobs()) == 2
        assert restored.active is None
        assert restored.snapshot().unfinished_count == 0
        assert restored.pump(TranscriptionPumpContext()) is None
    finally:
        window.deleteLater()
        application.processEvents()


@pytest.mark.parametrize("state", ["idle", "waiting", "running", "failed"])
def test_provider_change_obeys_coordinator(
    tmp_path: Path, application: QApplication, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    coordinator = TranscriptionQueueCoordinator()
    if state != "idle":
        coordinator.enqueue(_lesson("pending"), tmp_path / "pending.wav")
    if state in {"running", "failed"}:
        submission = coordinator.pump(TranscriptionPumpContext())
        assert submission is not None
        if state == "failed":
            coordinator.fail(submission.job_id, "ASR failure")
    busy = state in {"waiting", "running"}

    window = FailureWindow(coordinator)
    saved: list[str] = []
    warnings: list[str] = []
    window.config_path = tmp_path / "app.yaml"
    window.config = SimpleNamespace(
        whisper=SimpleNamespace(provider="faster_whisper"),
        save=lambda _path: saved.append(window.config.whisper.provider),
    )
    window.transcription_provider = QComboBox(window)
    window.transcription_provider.addItem("Whisper", "faster_whisper")
    window.transcription_provider.addItem("GigaAM", "gigaam")
    monkeypatch.setattr(
        QMessageBox, "warning", lambda _parent, _title, message: warnings.append(message)
    )
    window.transcription_provider.currentIndexChanged.connect(window._transcription_provider_changed)
    try:
        window.transcription_provider.setCurrentIndex(1)

        expected = "faster_whisper" if busy else "gigaam"
        assert window.transcription_provider.currentData() == expected
        assert window.config.whisper.provider == expected
        assert saved == ([] if busy else ["gigaam"])
        assert bool(warnings) is busy
        assert not window.transcription_provider.signalsBlocked()
    finally:
        window.deleteLater()
        application.processEvents()
