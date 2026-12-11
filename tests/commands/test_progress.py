import io
import os
import threading
import time
import unittest
from unittest.mock import patch

from oneploom.commands.progress import Progress
from oneploom.errors import Problem
from oneploom.installation.progress import StepProgress


class Terminal(io.StringIO):
    def __init__(self):
        super().__init__()
        self.refreshed = threading.Event()
        self.fail = False

    def isatty(self):
        return True

    def fileno(self):
        return 1

    def write(self, value):
        if self.fail:
            raise OSError("private output detail")
        result = super().write(value)
        if "\r" in value:
            self.refreshed.set()
        return result


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"CI": "", "TERM": "xterm"}))
        self.enterContext(patch("os.get_terminal_size", return_value=os.terminal_size((80, 25))))

    def test_redirected_output_has_stage_boundaries_without_per_file_lines(self):
        output = io.StringIO()
        with Progress(output) as progress:
            for count in range(101):
                progress.update("파일 준비", count, 100)
            progress.update("최종 확인")
        result = output.getvalue()
        self.assertEqual(len(result.splitlines()), 4)
        self.assertIn("파일 준비: 100/100개 완료", result)
        self.assertIn("최종 확인: 완료", result)
        self.assertNotIn("\r", result)
        self.assertNotIn("\x1b", result)

    def test_live_count_and_unknown_work_stop_before_next_output(self):
        output = Terminal()
        with Progress(output) as progress:
            progress.update("파일 준비", 1, 4)
            self.assertTrue(output.refreshed.wait(2))
            self.assertIn("1/4개", output.getvalue())
            self.assertIn("[=====               ]", output.getvalue())
            progress.update("파일 준비", 4, 4)
            progress.update("실행 환경 확인")
            output.refreshed.clear()
            self.assertTrue(output.refreshed.wait(2))
        output.write("사용자 질문\n")
        saved = output.getvalue()
        self.assertFalse(any(t.name == "oneploom-progress" for t in threading.enumerate()))
        self.assertTrue(saved.endswith("사용자 질문\n"))
        self.assertIn("25%", saved)
        self.assertIn("100%", saved)
        self.assertIn("파일 준비: 4/4개 완료", saved)

    def test_unknown_total_pulses_without_claiming_fraction_or_remaining_time(self):
        output = Terminal()
        with Progress(output) as progress:
            progress.update("환경 생성")
            self.assertTrue(output.refreshed.wait(2))
            first = output.getvalue()
            output.refreshed.clear()
            self.assertTrue(output.refreshed.wait(2))
            self.assertIn("[==>                 ]", first)
            self.assertIn("[ ==>                ]", output.getvalue())
        self.assertIn("환경 생성: 완료", output.getvalue())
        self.assertNotIn("%", output.getvalue())
        self.assertNotIn("남은", output.getvalue())

    def test_zero_fast_disabled_and_never_started_do_not_delay_or_invent_work(self):
        for enabled, total in ((True, 0), (False, 4)):
            output = Terminal()
            with patch("threading.Thread") as worker:
                with Progress(output, enabled=enabled) as progress:
                    progress.update("파일 확인", 0, total)
                if not enabled:
                    worker.assert_not_called()
                    self.assertEqual(output.getvalue(), "")
                else:
                    self.assertIn("0/0개 완료", output.getvalue())
                    self.assertNotIn("%", output.getvalue())
        output = Terminal()
        with Progress(output):
            pass
        self.assertEqual(output.getvalue(), "")

    def test_exception_and_keyboard_interrupt_preserve_partial_counts(self):
        for error in (RuntimeError("operation failed"), KeyboardInterrupt()):
            output = Terminal()
            with self.assertRaises(type(error)):
                with Progress(output) as progress:
                    progress.update("파일 준비", 2, 5)
                    raise error
            self.assertIn("2/5개 중단", output.getvalue())
            self.assertNotIn("완료", output.getvalue())
            self.assertFalse(any(t.name == "oneploom-progress" for t in threading.enumerate()))

    def test_missing_observations_are_not_displayed_as_complete(self):
        output = io.StringIO()
        with Progress(output) as progress:
            progress.update("파일 확인", 1, 3)
        self.assertIn("1/3개 미완료", output.getvalue())

    def test_narrow_resizing_terminal_and_control_characters(self):
        output = Terminal()
        with patch("os.get_terminal_size", return_value=os.terminal_size((15, 20))):
            with Progress(output) as progress:
                progress.update("한글\n\x1b실행 상태", 1, 5)
                self.assertTrue(output.refreshed.wait(2))
                with patch("os.get_terminal_size", return_value=os.terminal_size((5, 20))):
                    output.refreshed.clear()
                    self.assertTrue(output.refreshed.wait(2))
                progress.update("한글\n\x1b실행 상태", 5, 5)
        result = output.getvalue()
        self.assertNotIn("\x1b", result)
        self.assertIn("한글  실행 상태: 5/5개 완료", result)
        self.assertEqual(result.count("\n"), 1)

    def test_ci_and_dumb_terminal_have_no_animation(self):
        for setting in ({"CI": "true"}, {"TERM": "dumb"}):
            with patch.dict(os.environ, setting), patch("threading.Thread") as worker:
                output = Terminal()
                with Progress(output) as progress:
                    progress.update("실행 중")
                worker.assert_not_called()
                self.assertNotIn("\r", output.getvalue())

    def test_failed_output_keeps_original_failure_and_does_not_reveal_details(self):
        output = Terminal()
        with self.assertRaises(Problem) as caught:
            with Progress(output) as progress:
                progress.update("설치")
                output.fail = True
        self.assertEqual(caught.exception.reason, "progress_output_failed")
        self.assertNotIn("private", str(caught.exception))
        with self.assertRaisesRegex(RuntimeError, "operation failed"):
            with Progress(output) as progress:
                progress.update("설치")
                raise RuntimeError("operation failed")

    def test_background_output_failure_is_reported_at_exit(self):
        output = Terminal()
        with self.assertRaises(Problem):
            with Progress(output) as progress:
                progress.update("설치")
                self.assertTrue(output.refreshed.wait(2))
                output.fail = True
                time.sleep(0.3)
        self.assertFalse(any(t.name == "oneploom-progress" for t in threading.enumerate()))

    def test_many_observations_do_not_write_at_event_frequency(self):
        output = Terminal()
        with Progress(output) as progress:
            for count in range(10001):
                progress.update("파일 확인", count, 10000)
        self.assertIn("10000/10000개 완료", output.getvalue())
        self.assertLess(output.getvalue().count("\r"), 20)

    def test_steps_accumulate_with_observed_items_and_finish_once(self):
        output = Terminal()
        with Progress(output) as display:
            steps = StepProgress(display.update, 4)
            steps.update("환경 준비")
            steps.complete()
            steps.update("파일 확인", 1, 2)
            output.refreshed.clear()
            self.assertTrue(output.refreshed.wait(2))
            self.assertIn("37%", output.getvalue())
            steps.update("파일 확인", 2, 2)
            steps.complete()
            steps.update("PATH 반영")
            steps.complete()
            steps.update("등록 확인")
            steps.complete()
            display.update("내부 자료 정리")
        result = output.getvalue()
        self.assertIn("25% 환경 준비: 완료", result)
        self.assertIn("50% 파일 확인: 2/2개 완료", result)
        self.assertIn("75% PATH 반영: 완료", result)
        self.assertEqual(result.count("100% 등록 확인: 완료"), 1)
        self.assertIn("  내부 자료 정리: 완료", result)
        self.assertFalse(any(t.name == "oneploom-progress" for t in threading.enumerate()))

    def test_unmeasured_step_does_not_advance_with_elapsed_time(self):
        output = Terminal()
        with Progress(output) as display:
            steps = StepProgress(display.update, 4)
            steps.update("준비")
            steps.complete()
            steps.update("환경 생성")
            for _ in range(2):
                output.refreshed.clear()
                self.assertTrue(output.refreshed.wait(2))
        result = output.getvalue()
        self.assertGreaterEqual(result.count("25% 환경 생성:"), 3)
        self.assertNotIn("26%", result)
        self.assertIn("환경 생성: 미완료", result)

    def test_final_items_do_not_claim_overall_success_on_failure_or_cancellation(self):
        for error in (RuntimeError("verification failed"), KeyboardInterrupt()):
            output = Terminal()
            with self.assertRaises(type(error)):
                with Progress(output) as display:
                    steps = StepProgress(display.update, 1)
                    steps.update("최종 확인", 3, 3)
                    self.assertTrue(output.refreshed.wait(2))
                    raise error
            self.assertIn("99% 최종 확인: 3/3개 중단", output.getvalue())
            self.assertNotIn("100%", output.getvalue())

    def test_reused_steps_and_empty_items_keep_plain_output_bounded(self):
        output = io.StringIO()
        with Progress(output) as display:
            steps = StepProgress(display.update, 6)
            steps.update("기존 환경 재사용 확인")
            steps.complete(5)
            steps.update("추가 대상 확인", 0, 0)
            steps.complete()
        result = output.getvalue()
        self.assertIn("83% 기존 환경 재사용 확인: 완료", result)
        self.assertIn("100% 추가 대상 확인: 0/0개 완료", result)
        self.assertEqual(len(result.splitlines()), 4)
        self.assertNotIn("\r", result)

    def test_invalid_completion_cannot_skip_unfinished_work(self):
        steps = StepProgress(None, 2)
        with self.assertRaises(ValueError):
            steps.complete()
        steps.update("파일 확인", 1, 2)
        with self.assertRaises(ValueError):
            steps.complete()
        steps.update("파일 확인", 2, 2)
        with self.assertRaises(ValueError):
            steps.complete(3)
        steps.complete()
        with self.assertRaises(ValueError):
            steps.complete()


if __name__ == "__main__":
    unittest.main()
