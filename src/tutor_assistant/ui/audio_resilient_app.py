from __future__ import annotations

import logging
from typing import cast

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QInputDialog, QMessageBox

from ..application import (
    AudioDeviceSelection,
    AudioPreflightResult,
    AudioPreflightUseCase,
    RefreshAudioDevicesUseCase,
)
from ..application.lesson_board import LessonBoardCoordinator, LocalBoardLaunch
from ..application.recording import (
    RecordingRuntimeRecorder,
    RecordingRuntimeState,
    RecordingWorkflowController,
    RecordingWorkflowRejected,
    StartRecordingUseCase,
)
from ..domain import Lesson, LessonProcessingMode
from ..quick_start import selected_profile
from ..recording import (
    DualRecorder,
    SystemAudioSource,
    list_input_devices,
    list_system_audio_sources,
)
from ..recording.devices import probe_input_device
from . import app as base_app
from .recording_presentation import RecordingPanelPhase
from .transcript_publication_app import MainWindow as ProductionMainWindow


class MainWindow(ProductionMainWindow):
    """Production window with hot-plug-safe audio and application recording lifecycle."""

    def __init__(self, config_path):
        self.recording_workflow = RecordingWorkflowController()
        super().__init__(config_path)
        self.audio_devices_use_case = RefreshAudioDevicesUseCase(
            list_input_devices,
            list_system_audio_sources,
            probe_input_device,
        )
        self.start_recording_use_case = StartRecordingUseCase(
            self.pipeline,
            self.content_service,
            self._create_live_recorder,
        )
        self.audio_preflight_use_case = AudioPreflightUseCase(
            self._create_preflight_recorder,
        )
        self.lesson_board_coordinator = LessonBoardCoordinator(
            self.pipeline,
            self.config.board.base_url,
            expected_user_id=self.config.board.expected_user_id,
            expected_organization_id=self.config.board.expected_organization_id,
        )
        self._board_launchers: list[LocalBoardLaunch] = []
        try:
            expired, completed = self.lesson_board_coordinator.reconcile()
            if expired or completed:
                logging.info(
                    "Reconciled board lifecycle: expired=%s completed=%s",
                    expired, completed,
                )
        except Exception:
            logging.exception("Could not reconcile TutorBoard lesson state during startup")
            self._set_status("Не удалось восстановить состояние досок", "warning")
        self.recording_workflow.observe_runtime(self._recording_runtime_state())
        try:
            self._refresh_live_audio_devices(require_ready=False)
        except Exception:
            logging.exception("Не удалось обновить аудиоустройства после запуска")

    def _recording_runtime_state(self) -> RecordingRuntimeState:
        return RecordingRuntimeState(
            active=bool(self.recorder and self.recorder.active),
            stopping=bool(self._recording_stop_started),
            shutdown_requested=bool(self._shutdown_requested),
        )

    def _create_live_recorder(self) -> RecordingRuntimeRecorder:
        return DualRecorder(
            self.config.recording.sample_rate,
            self.config.recording.channels,
            self.config.recording.chunk_seconds,
            self.config.recording.queue_blocks,
            self.config.recording.target_sample_rate,
            output_format=self.config.recording.output_format,
        )

    def _create_preflight_recorder(self, chunk_seconds: int):
        return DualRecorder(
            self.config.recording.sample_rate,
            self.config.recording.channels,
            chunk_seconds,
            self.config.recording.queue_blocks,
            self.config.recording.target_sample_rate,
        )

    def _present_recording_started(
        self,
        recording_lesson: Lesson,
        system_source: SystemAudioSource,
    ) -> None:
        self._update_scheduled_occurrence(
            "in_progress",
            lesson_id=recording_lesson.lesson_id,
        )
        self.recording_seconds = 0
        self._recording_stop_started = False
        self.recording_health_monitor.reset()
        self.timer.start(1000)
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.test_devices_button.setEnabled(False)
        self.quick_automatic_pipeline.setEnabled(False)
        self.detailed_automatic_pipeline.setEnabled(False)
        self.quick_board_enabled.setEnabled(False)
        self.detailed_board_enabled.setEnabled(False)
        self.quick_board_retry.setEnabled(recording_lesson.board.enabled)
        self.detailed_board_retry.setEnabled(recording_lesson.board.enabled)
        if (
            self._quick_auto_transcribe_active
            or recording_lesson.pipeline.processing_mode
            == LessonProcessingMode.AUTO_TRANSCRIPT_GITHUB
        ):
            self.quick_start_button.setText("Завершить занятие")
            self.quick_start_button.setEnabled(True)
        self._set_recording_panel_phase(RecordingPanelPhase.RECORDING)
        self._set_status("Идёт запись", "working")
        logging.info(
            "Запись начата через application use case: lesson=%s mic=%s system=%s",
            recording_lesson.lesson_id,
            self.mic.currentText(),
            system_source.display_name,
        )
        self._launch_lesson_board(recording_lesson)

    def _launch_lesson_board(self, lesson: Lesson) -> None:
        """Launch browser authentication after capture is durably active."""

        if not lesson.board.enabled:
            return
        try:
            recording_lease = (
                self._recording_lease
                if self.recording_lesson is not None
                and self.recording_lesson.lesson_id == lesson.lesson_id
                else None
            )
            launch, url = self.lesson_board_coordinator.launch(
                lesson, recording_lease=recording_lease
            )
            self._board_launchers.append(launch)
            if not QDesktopServices.openUrl(QUrl(url)):
                launch.close()
                raise RuntimeError("Не удалось открыть браузер TutorBoard")
        except Exception as exc:
            logging.exception("Lesson board launch failed: lesson=%s", lesson.lesson_id)
            try:
                self.lesson_board_coordinator.launch_failed(lesson.lesson_id, str(exc))
            except Exception:
                logging.exception("Could not persist TutorBoard launch failure")
            self._set_status("Идёт запись; автоматический запуск доски не выполнен", "warning")

    def _retry_lesson_board(self) -> None:
        """Reopen a failed handoff for a recorded or active lesson."""

        lesson = self.recording_lesson or self.lesson
        if lesson is None or lesson.board.status != "failed":
            candidates = [
                item
                for item in self.content_service.iter_lessons()
                if item.board.enabled
                and item.board.status == "failed"
                and item.board.board_id is None
            ]
            if not candidates:
                QMessageBox.information(
                    self, "Доска занятия", "Занятий с ошибкой открытия доски нет."
                )
                return
            labels = [
                f"{item.lesson_date} · {item.student.full_name} · "
                f"{item.topic} ({item.lesson_id[:8]})"
                for item in candidates
            ]
            selected, confirmed = QInputDialog.getItem(
                self,
                "Повторить открытие доски",
                "Выберите занятие:",
                labels,
                0,
                False,
            )
            if not confirmed:
                return
            lesson = candidates[labels.index(selected)]
        try:
            lease = (
                self._recording_lease
                if self.recording_lesson is not None
                and self.recording_lesson.lesson_id == lesson.lesson_id
                else None
            )
            if lease is not None and lease.valid:
                with self.pipeline.recording_lease_scope(
                    lease, lesson_id=lesson.lesson_id
                ):
                    pending = self.lesson_board_coordinator.retry_launch(lesson.lesson_id)
            else:
                pending = self.lesson_board_coordinator.retry_launch(lesson.lesson_id)
            self._launch_lesson_board(pending)
        except Exception as exc:
            logging.exception("Could not retry TutorBoard for lesson=%s", lesson.lesson_id)
            QMessageBox.warning(self, "Доска занятия", str(exc))

    def _reset_failed_start_presentation(self) -> None:
        self.recorder = None
        self.recording_lesson = None
        self._recording_lease = None
        self._update_scheduled_occurrence("planned", clear=True)
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.test_devices_button.setEnabled(True)
        self._quick_auto_transcribe_active = False
        self._reset_quick_processing_selection(clear_selection=True)
        self._refresh_quick_readiness()

    def _persist_audio_selection(self) -> None:
        selected_index = self.mic.currentData()
        selected = next(
            (device for device in self.devices if device.index == selected_index),
            None,
        )
        if selected is not None:
            self.config.recording.mic_device_name = selected.name
            self.config.recording.mic_host_api = selected.host_api
        super()._persist_audio_selection()

    def _refresh_live_audio_devices(
        self,
        *,
        require_ready: bool,
        probe: bool = False,
    ) -> None:
        previous_identity = (
            self.config.recording.mic_device,
            self.config.recording.mic_device_name,
            self.config.recording.mic_host_api,
            self.config.recording.system_device_id,
            self.config.recording.system_backend,
        )
        current_system = self.loopback.currentData() if hasattr(self, "loopback") else None
        selection = AudioDeviceSelection(
            microphone_index=self.config.recording.mic_device,
            microphone_name=self.config.recording.mic_device_name,
            microphone_host_api=self.config.recording.mic_host_api,
            system_device_id=(
                current_system.device_id
                if isinstance(current_system, SystemAudioSource)
                else self.config.recording.system_device_id
            ),
            system_backend=(
                current_system.backend
                if isinstance(current_system, SystemAudioSource)
                else self.config.recording.system_backend
            ),
            legacy_loopback_index=self.config.recording.loopback_device,
        )
        inventory = self.audio_devices_use_case.refresh(
            selection,
            target_sample_rate=self.config.recording.target_sample_rate,
        )
        devices = list(inventory.input_devices)
        sources = list(inventory.system_sources)
        microphone = inventory.microphone
        system_source = cast(SystemAudioSource | None, inventory.system_source)

        self.devices = devices
        self.system_sources = sources
        self._rebuild_microphone_combo(microphone)
        self._rebuild_system_combo(system_source)

        if microphone is not None:
            self.config.recording.mic_device = microphone.index
            self.config.recording.mic_device_name = microphone.name
            self.config.recording.mic_host_api = microphone.host_api
        if system_source is not None:
            self.config.recording.system_device_id = system_source.device_id
            self.config.recording.system_backend = system_source.backend
            self.config.recording.loopback_device = system_source.legacy_index

        current_identity = (
            self.config.recording.mic_device,
            self.config.recording.mic_device_name,
            self.config.recording.mic_host_api,
            self.config.recording.system_device_id,
            self.config.recording.system_backend,
        )
        if current_identity != previous_identity:
            self.preflight_passed = False
            self.preflight_result = None
            self.config.save(self.config_path)
            logging.info(
                "Аудиоустройства переопределены: mic=%s system=%s",
                self.mic.currentText(),
                self.loopback.currentText(),
            )

        self._refresh_quick_readiness()

        if require_ready and microphone is None:
            raise RuntimeError(
                "Сохранённый микрофон больше не найден в Windows. "
                "Откройте рабочее пространство, выберите микрофон заново "
                "и повторите проверку аудио."
            )
        if require_ready and system_source is None:
            raise RuntimeError(
                "Сохранённый источник системного звука больше не найден. "
                "Выберите WASAPI Loopback-устройство заново и повторите проверку аудио."
            )
        if probe and microphone is not None:
            self.audio_devices_use_case.probe_microphone(
                microphone,
                channels=self.config.recording.channels,
            )

    def _rebuild_microphone_combo(self, selected) -> None:
        self.mic.blockSignals(True)
        try:
            self.mic.clear()
            for device in self.devices:
                label = f"{device.index}: {device.name} [{device.host_api}]"
                self.mic.addItem(label, device.index)
            if selected is None:
                self.mic.setCurrentIndex(-1)
            else:
                index = self.mic.findData(selected.index)
                self.mic.setCurrentIndex(index)
        finally:
            self.mic.blockSignals(False)

    def _rebuild_system_combo(self, selected: SystemAudioSource | None) -> None:
        self.loopback.blockSignals(True)
        try:
            self.loopback.clear()
            for source in self.system_sources:
                self.loopback.addItem(source.display_name, source)
            if not self.system_sources:
                self.loopback.addItem("WASAPI Loopback-устройства не найдены", None)
                self.loopback.setEnabled(False)
                return
            self.loopback.setEnabled(True)
            if selected is None:
                self.loopback.setCurrentIndex(-1)
                return
            index = next(
                (
                    item
                    for item in range(self.loopback.count())
                    if isinstance(self.loopback.itemData(item), SystemAudioSource)
                    and self.loopback.itemData(item).key == selected.key
                ),
                -1,
            )
            self.loopback.setCurrentIndex(index)
        finally:
            self.loopback.blockSignals(False)

    def _prepare_audio_or_warn(self, *, probe: bool) -> bool:
        try:
            self._refresh_live_audio_devices(require_ready=True, probe=probe)
        except Exception as exc:
            logging.exception("Аудиоустройства недоступны перед запуском")
            self.preflight_passed = False
            self.preflight_result = None
            self._refresh_quick_readiness()
            QMessageBox.warning(self, "Проверка аудио", str(exc))
            return False
        return True

    def _begin_preflight(self, show_intro: bool) -> None:
        if not self._prepare_audio_or_warn(probe=True):
            self.test_devices_button.setEnabled(True)
            self._quick_start_pending = False
            self._quick_auto_transcribe_active = False
            self._reset_quick_processing_selection(clear_selection=False)
            self._refresh_quick_readiness()
            return

        mic_device = self.mic.currentData()
        system_source = self.loopback.currentData()
        if mic_device is None or not isinstance(system_source, SystemAudioSource):
            self.test_devices_button.setEnabled(True)
            self._quick_start_pending = False
            self._quick_auto_transcribe_active = False
            self._reset_quick_processing_selection(clear_selection=False)
            self._refresh_quick_readiness()
            QMessageBox.warning(
                self,
                "Проверка аудио",
                "Выберите микрофон и источник WASAPI Loopback для системного звука.",
            )
            return

        if show_intro:
            QMessageBox.information(
                self,
                "Тестовая запись",
                "После закрытия окна говорите в микрофон и одновременно воспроизводите звук. "
                f"Запись продлится {self.config.recording.diagnostics_seconds} секунд.",
            )

        self.test_devices_button.setEnabled(False)
        self._set_status("Записываю тест микрофона и системного звука…", "working")
        logging.info(
            "Тестовая запись запущена через application use case: mic=%s system=%s",
            self.mic.currentText(),
            system_source.display_name,
        )
        worker = base_app.Worker(
            self.audio_preflight_use_case.run,
            self.config.workspace,
            int(mic_device),
            system_source,
            self.config.recording.diagnostics_seconds,
            self.config.recording.chunk_seconds,
        )
        worker.succeeded.connect(self._device_test_ready)
        worker.failed.connect(lambda details: self._operation_failed("device-test", details))
        worker.finished.connect(lambda: self._worker_finished(worker))
        self.workers.append(worker)
        worker.start()

    def _device_test_ready(self, result: AudioPreflightResult) -> None:
        self.mic_level.setValue(round(min(1.0, result.microphone_rms * 5) * 100))
        self.system_level.setValue(round(min(1.0, result.system_rms * 5) * 100))
        warnings = list(result.warnings)
        self.preflight_passed = result.ready
        self.preflight_result = result
        self.play_mic_test_button.setEnabled(True)
        self.play_system_test_button.setEnabled(True)
        message = (
            "Тестовая запись прошла проверку. Прослушайте обе дорожки."
            if self.preflight_passed
            else "Проверка выявила проблемы: " + "; ".join(warnings)
        )
        if not self._quick_start_pending or not self.preflight_passed:
            QMessageBox.information(self, "Диагностика аудио", message)
        self.test_devices_button.setEnabled(True)
        self._set_status(message, "warning" if warnings else "success")
        logging.info(
            "Тестовая запись завершена через application use case: ready=%s report=%s",
            self.preflight_passed,
            result.quality_report,
        )
        if self._quick_start_pending and self.preflight_passed:
            profile = selected_profile(self.config, self.quick_profile.currentData())
            self._start_quick_countdown(profile.countdown_seconds)
        elif self._quick_start_pending:
            self._quick_start_pending = False
            self._quick_auto_transcribe_active = False
            self._reset_quick_processing_selection(clear_selection=False)
            self._refresh_quick_readiness()

    def start_recording(self) -> None:
        if getattr(self, "_cleanup_in_progress", False):
            QMessageBox.warning(
                self, "Запись недоступна", "Дождитесь завершения очистки материалов."
            )
            return
        try:
            self.recording_workflow.begin_start(self._recording_runtime_state())
        except RecordingWorkflowRejected as exc:
            logging.warning("Команда начала записи отклонена: %s", exc)
            QMessageBox.critical(self, "Ошибка записи", str(exc))
            return

        if not self._prepare_audio_or_warn(probe=True):
            self.recording_workflow.abort_start()
            self._quick_auto_transcribe_active = False
            self._reset_quick_processing_selection(clear_selection=False)
            self._update_scheduled_occurrence("planned", clear=True)
            return

        self.audio_output_format.setEnabled(False)
        started = None
        try:
            self.playback_controller.prepare_recording()
            if self.config.recording.require_preflight and not self.preflight_passed:
                answer = QMessageBox.question(
                    self,
                    "Проверка аудио",
                    "Тестовая запись ещё не прошла проверку. Продолжить занятие без неё?",
                    QMessageBox.Yes | QMessageBox.Cancel,
                    QMessageBox.Cancel,
                )
                if answer != QMessageBox.Yes:
                    self.recording_workflow.abort_start()
                    self._quick_auto_transcribe_active = False
                    self._reset_quick_processing_selection(clear_selection=False)
                    return

            system_source = self.loopback.currentData()
            if not isinstance(system_source, SystemAudioSource):
                raise ValueError("Выберите устройство WASAPI Loopback для системного звука")
            recording_lesson = self._build_lesson_from_form()
            started = self.start_recording_use_case.start(
                recording_lesson,
                mic_device=int(self.mic.currentData()),
                system_source=system_source,
            )
            self.recording_lesson = started.lesson
            self.recorder = cast(RecordingRuntimeRecorder, started.recorder)
            self._recording_lease = started.lease
            self._quick_launch_active = False
            self._present_recording_started(recording_lesson, system_source)
        except Exception as exc:
            logging.exception("Не удалось начать запись через application use case")
            if started is not None:
                self.start_recording_use_case.abort(started, exc)
            self._reset_failed_start_presentation()
            self.recording_workflow.mark_failed()
            QMessageBox.critical(self, "Ошибка записи", str(exc))
        finally:
            self.recording_workflow.observe_runtime(self._recording_runtime_state())
            if not (self.recorder and self.recorder.active):
                self.audio_output_format.setEnabled(True)
            self._refresh_teacher_cockpit()
            self._sync_parallel_review_ui()


def main() -> None:
    base_app.main(MainWindow)


if __name__ == "__main__":
    main()
