import os
import socket
import threading
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QObject, QSettings, pyqtSignal
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from tucson_simulator_gui import (
    SIMULATOR_CONTROL,
    SIMULATOR_GEAR_CONTROL,
    CONTROL_UPDATE_DELAY_MS,
    TYPED_VALUE_DELAY_MS,
    TCP_PACKET_HEADER,
    TCP_PACKET_TYPE_SIMULATOR_CONTROL,
    TCP_PACKET_TYPE_SIMULATOR_DIAGNOSTICS,
    TucsonSimulatorWindow,
    encode_control_payload,
)


class FakeSender(QObject):
    completed = pyqtSignal(bool, str)
    finished = pyqtSignal()
    instances = []

    def __init__(self, host, port, payload):
        super().__init__()
        self.host = host
        self.port = port
        self.payload = payload
        self.instances.append(self)

    def start(self):
        pass

    def complete(self, success=True):
        self.completed.emit(success, "Accepted" if success else "Connection failed")
        self.finished.emit()

    def isRunning(self):
        return False


class FakeDiagnosticSender(FakeSender):
    completed = pyqtSignal(bool, str, object)
    instances = []

    def complete(self, success=True, status=(0, 0, 0xFFFF, 0)):
        self.completed.emit(success, "Accepted" if success else "Connection failed", status)
        self.finished.emit()


class TucsonSimulatorGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_address_persists_and_gears_use_shifter_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "settings.ini")
            window = TucsonSimulatorWindow(QSettings(path, QSettings.Format.IniFormat))
            window.host_input.setText("192.0.2.10")
            self.assertTrue(window._save_host())
            self.assertEqual(SIMULATOR_CONTROL.unpack(window._make_payload(False))[-2:], (0, 130))

            for index, code in enumerate((1, 2, 3, 4)):
                window.gear_input.setCurrentIndex(index)
                self.assertEqual(SIMULATOR_CONTROL.unpack(window._make_payload(False))[4], code)

            window.coolant_enabled_input.setChecked(True)
            window.coolant_celsius_input.setValue(90)
            self.assertEqual(SIMULATOR_CONTROL.unpack(window._make_payload(False))[-2:], (1, 130))
            self.assertEqual(SIMULATOR_CONTROL.unpack(window._make_payload(True))[-2:], (1, 130))
            window.coolant_enabled_input.setChecked(False)
            self.assertEqual(SIMULATOR_CONTROL.unpack(window._make_payload(False))[-2:], (0, 130))

            window.close()
            reopened = TucsonSimulatorWindow(QSettings(path, QSettings.Format.IniFormat))
            self.assertEqual(reopened.host_input.text(), "192.0.2.10")
            reopened.close()

    def test_experimental_celsius_mapping(self):
        with tempfile.TemporaryDirectory() as directory:
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.coolant_enabled_input.setChecked(True)
            for celsius, raw in ((-40, 0), (90, 130), (215, 255)):
                window.coolant_celsius_input.setValue(celsius)
                self.assertEqual(
                    SIMULATOR_CONTROL.unpack(window._make_payload(False))[-2:], (1, raw)
                )
            window.close()

    def test_rpm_experiment_is_opt_in_and_encodes_assumed_rpm(self):
        with tempfile.TemporaryDirectory() as directory:
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            self.assertFalse(window.rpm_enabled_input.isChecked())
            window.gear_frames_input.setCurrentIndex(4)
            window.rpm_enabled_input.setChecked(True)
            for rpm, raw_bytes in ((0, b"\x00\x00\x00"), (2000, b"\xd0\x07\x00"),
                                   (3500, b"\xac\x0d\x00"), (0xFFFFFF, b"\xff\xff\xff")):
                window.rpm_input.setValue(rpm)
                for automatic in (False, True):
                    payload = window._make_payload(automatic)
                    self.assertEqual(len(payload), 15)
                    self.assertEqual(payload[10:], b"\x04\x01" + raw_bytes)
            window.rpm_enabled_input.setChecked(False)
            self.assertEqual(len(window._make_payload(False)), SIMULATOR_GEAR_CONTROL.size)
            window.gear_frames_input.setCurrentIndex(0)
            self.assertEqual(len(window._make_payload(False)), SIMULATOR_CONTROL.size)
            window.close()

    def test_experimental_raw_value_out_of_range_is_rejected(self):
        with self.assertRaises(ValueError):
            encode_control_payload(False, 0, 0, 0, 1, False, False, False, True, True, 256)

    def test_selectable_gear_frame_protocol_and_legacy_default(self):
        with tempfile.TemporaryDirectory() as directory:
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            self.assertEqual(len(window._make_payload(False)), SIMULATOR_CONTROL.size)
            for index in range(1, 6):
                window.gear_frames_input.setCurrentIndex(index)
                for gear_index in range(4):
                    window.gear_input.setCurrentIndex(gear_index)
                    for automatic in (False, True):
                        payload = SIMULATOR_GEAR_CONTROL.unpack(window._make_payload(automatic))
                        self.assertEqual(
                            (payload[0], payload[4], payload[-1]),
                            (automatic, gear_index + 1, index),
                        )
            window.gear_frames_input.setCurrentIndex(0)
            self.assertEqual(len(window._make_payload(False)), SIMULATOR_CONTROL.size)
            window.close()

    def test_invalid_gear_frame_selection_is_rejected(self):
        args = (False, 0, 0, 0, 1, False, False, False, True)
        with self.assertRaises(ValueError):
            encode_control_payload(*args, gear_frames=6)
        with self.assertRaises(ValueError):
            encode_control_payload(False, 0, 0, 0, 0, False, False, False, True,
                                   gear_frames=3)
        for raw in (-1, 0x1000000):
            with self.assertRaises(ValueError):
                encode_control_payload(*args, experimental_rpm=True, rpm_raw=raw)

    def test_heartbeat_profile_packet_and_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            self.assertFalse(window.heartbeat_profile_input.isChecked())
            window.heartbeat_profile_input.setChecked(True)
            window.coolant_enabled_input.setChecked(True)
            window.coolant_celsius_input.setValue(90)
            window.rpm_enabled_input.setChecked(True)
            window.rpm_input.setValue(2000)
            for automatic in (False, True):
                payload = window._make_payload(automatic)
                self.assertEqual(len(payload), 16)
                self.assertEqual(payload[8:], b"\x01\x82\x00\x01\xd0\x07\x00\x01")
            window.rpm_input.setValue(16384)
            with self.assertRaises(ValueError):
                window._make_payload(False)
            window.rpm_input.setValue(16383)
            window.coolant_celsius_input.setValue(-1)
            with self.assertRaises(ValueError):
                window._make_payload(False)
            window.coolant_celsius_input.setValue(0)
            self.assertEqual(len(window._make_payload(False)), 16)
            window.heartbeat_profile_input.setChecked(False)
            self.assertEqual(len(window._make_payload(False)), 15)
            window.close()

    def test_heartbeat_profile_without_rpm_still_sends_selector(self):
        args = (False, 0, 0, 0, 1, False, False, False, True)
        payload = encode_control_payload(*args, heartbeat_profile=True)
        self.assertEqual(payload[10:], b"\x00\x00\x00\x00\x00\x01")

    def test_outside_temperature_requires_profile_and_encodes_celsius(self):
        args = (False, 0, 0, 0, 1, False, False, False, True)
        with self.assertRaisesRegex(ValueError, "heartbeat profile"):
            encode_control_payload(*args, experimental_outside=True)
        for value, raw in ((-40, 0), (0, 80), (17, 114), (22, 124),
                           (30, 140), (87.5, 255)):
            payload = encode_control_payload(
                *args, heartbeat_profile=True, experimental_outside=True,
                outside_celsius=value
            )
            self.assertEqual(len(payload), 19)
            self.assertEqual(payload[15:], bytes((1, 1, raw, 1)))
        for value in (-40.5, 88, 22.1):
            with self.assertRaisesRegex(ValueError, "Outside temperature"):
                encode_control_payload(*args, heartbeat_profile=True,
                                       experimental_outside=True, outside_celsius=value)

    def test_profile_coolant_extended_range_and_outside(self):
        with tempfile.TemporaryDirectory() as directory:
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.heartbeat_profile_input.setChecked(True)
            window.coolant_enabled_input.setChecked(True)
            for value in (50, 70, 90, 115, 125, 215):
                window.coolant_celsius_input.setValue(value)
                payload = window._make_payload(False)
                self.assertEqual(payload[8:10], bytes((1, value + 40)))
                self.assertEqual(len(payload), 16)
            for value in (216, 250):
                window.coolant_celsius_input.setValue(value)
                payload = window._make_payload(False)
                self.assertEqual(payload[8:10], b"\x01\xff")
                self.assertEqual(payload[15:], bytes((1, 0, 0, 1, value)))
            window.outside_enabled_input.setChecked(True)
            window.outside_celsius_input.setValue(-10.5)
            self.assertEqual(window._make_payload(False)[15:], bytes((1, 1, 59, 1, 250)))
            window.heartbeat_profile_input.setChecked(False)
            with self.assertRaisesRegex(ValueError, "above 215"):
                window._make_payload(False)
            window.coolant_enabled_input.setChecked(False)
            self.assertEqual(len(window._make_payload(False)), 10)
            window.close()

    def test_coolant_slider_and_outside_control_send_changes(self):
        FakeSender.instances = []
        with tempfile.TemporaryDirectory() as directory, patch(
            "tucson_simulator_gui.SimulatorControlSender", FakeSender
        ):
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.host_input.setText("192.0.2.10")
            self.assertFalse(window.outside_enabled_input.isEnabled())
            window.heartbeat_profile_input.setChecked(True)
            window.coolant_slider.setValue(95)
            window.outside_enabled_input.setChecked(True)
            window.outside_celsius_input.setValue(25)
            QTest.qWait(CONTROL_UPDATE_DELAY_MS + 50)
            self.assertTrue(window.coolant_enabled_input.isChecked())
            self.assertEqual(window.coolant_celsius_input.value(), 95)
            self.assertEqual(len(FakeSender.instances), 1)
            payload = FakeSender.instances[0].payload
            self.assertEqual(payload[0], 0)
            self.assertEqual(payload[8:10], bytes((1, 135)))
            self.assertEqual(payload[15:], bytes((1, 1, 130, 1)))
            FakeSender.instances[0].complete()
            window.heartbeat_profile_input.setChecked(False)
            self.assertFalse(window.outside_enabled_input.isChecked())
            self.assertEqual(len(window._make_payload(False)), 10)
            window.close()

    def test_live_updates_coalesce_and_send_latest_after_in_flight_request(self):
        FakeSender.instances = []
        with tempfile.TemporaryDirectory() as directory, patch(
            "tucson_simulator_gui.SimulatorControlSender", FakeSender
        ):
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.host_input.setText("192.0.2.10")
            window.speed_slider.setValue(20)
            window.speed_slider.setValue(42)
            window.left_blinker_input.setChecked(True)
            QTest.qWait(CONTROL_UPDATE_DELAY_MS + 50)
            self.assertEqual(len(FakeSender.instances), 1)
            first = SIMULATOR_CONTROL.unpack(FakeSender.instances[0].payload)
            self.assertEqual((first[0], first[1], first[5] & 1), (0, 42, 1))

            window.speed_slider.setValue(70)
            QTest.qWait(CONTROL_UPDATE_DELAY_MS + 50)
            self.assertEqual(len(FakeSender.instances), 1)
            FakeSender.instances[0].complete()
            self.assertEqual(len(FakeSender.instances), 2)
            self.assertEqual(SIMULATOR_CONTROL.unpack(FakeSender.instances[1].payload)[1], 70)
            FakeSender.instances[1].complete()
            self.assertEqual(window.status_label.text(), "Accepted")
            window.close()

    def test_demo_and_later_manual_changes_are_sent_in_order(self):
        FakeSender.instances = []
        with tempfile.TemporaryDirectory() as directory, patch(
            "tucson_simulator_gui.SimulatorControlSender", FakeSender
        ):
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.host_input.setText("192.0.2.10")
            window.speed_input.setValue(30)
            QTest.qWait(CONTROL_UPDATE_DELAY_MS + 50)
            window.resume_auto_demo()
            FakeSender.instances[0].complete()
            self.assertEqual(SIMULATOR_CONTROL.unpack(FakeSender.instances[1].payload)[0], 1)
            window.speed_input.setValue(40)
            QTest.qWait(CONTROL_UPDATE_DELAY_MS + 50)
            FakeSender.instances[1].complete()
            manual = SIMULATOR_CONTROL.unpack(FakeSender.instances[2].payload)
            self.assertEqual((manual[0], manual[1]), (0, 40))
            FakeSender.instances[2].complete(False)
            self.assertEqual(window.status_label.text(), "Connection failed")
            window._retry_controls()
            self.assertEqual(SIMULATOR_CONTROL.unpack(FakeSender.instances[3].payload)[0], 0)
            FakeSender.instances[3].complete()
            window.close()

    def test_continuous_changes_are_sent_without_waiting_for_a_pause(self):
        FakeSender.instances = []
        with tempfile.TemporaryDirectory() as directory, patch(
            "tucson_simulator_gui.SimulatorControlSender", FakeSender
        ):
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.host_input.setText("192.0.2.10")
            window.speed_slider.setValue(10)
            QTest.qWait(90)
            window.speed_slider.setValue(20)
            QTest.qWait(90)
            self.assertEqual(len(FakeSender.instances), 1)
            self.assertEqual(SIMULATOR_CONTROL.unpack(FakeSender.instances[0].payload)[1], 20)
            FakeSender.instances[0].complete()
            window.close()

    def test_typed_value_is_sent_without_pressing_enter_or_changing_focus(self):
        FakeSender.instances = []
        with tempfile.TemporaryDirectory() as directory, patch(
            "tucson_simulator_gui.SimulatorControlSender", FakeSender
        ):
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.host_input.setText("192.0.2.10")
            editor = window.speed_input.lineEdit()
            editor.selectAll()
            QTest.keyClicks(editor, "120")
            QTest.qWait(TYPED_VALUE_DELAY_MS + CONTROL_UPDATE_DELAY_MS + 100)
            self.assertEqual(len(FakeSender.instances), 1)
            self.assertEqual(SIMULATOR_CONTROL.unpack(FakeSender.instances[0].payload)[1], 120)
            FakeSender.instances[0].complete()
            window.close()

    def test_live_updates_use_real_tcp_and_send_latest_after_slow_ack(self):
        received = []
        errors = []
        release_ack = threading.Event()
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(2)
        server.settimeout(4)

        def receive_exact(connection, size):
            data = b""
            while len(data) < size:
                part = connection.recv(size - len(data))
                if not part:
                    raise EOFError("Connection closed before the packet was complete")
                data += part
            return data

        def serve():
            try:
                for index in range(2):
                    with server.accept()[0] as connection:
                        connection.settimeout(4)
                        packet_type, length = TCP_PACKET_HEADER.unpack(
                            receive_exact(connection, TCP_PACKET_HEADER.size)
                        )
                        received.append((packet_type, receive_exact(connection, length)))
                        if index == 0 and not release_ack.wait(4):
                            raise TimeoutError("Test did not release the first acknowledgement")
                        connection.sendall(b"\x00")
            except (OSError, EOFError, TimeoutError) as error:
                errors.append(error)

        def wait_until(predicate):
            deadline = time.monotonic() + 3
            while not predicate() and time.monotonic() < deadline:
                QTest.qWait(20)
            self.assertTrue(predicate())

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                window = TucsonSimulatorWindow(
                    QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
                )
                try:
                    window.host_input.setText("127.0.0.1")
                    window.port_input.setValue(server.getsockname()[1])
                    window.speed_input.setValue(33)
                    wait_until(lambda: len(received) == 1)
                    window.speed_input.setValue(77)
                    QTest.qWait(CONTROL_UPDATE_DELAY_MS + 50)
                    release_ack.set()
                    wait_until(lambda: len(received) == 2 and window._sender is None)
                    self.assertEqual([packet[0] for packet in received],
                                     [TCP_PACKET_TYPE_SIMULATOR_CONTROL] * 2)
                    self.assertEqual([SIMULATOR_CONTROL.unpack(packet[1])[1]
                                      for packet in received], [33, 77])
                    self.assertIn("accepted", window.status_label.text())
                finally:
                    window.close()
        finally:
            release_ack.set()
            thread.join(5)
            server.close()
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def test_pending_changes_wait_for_address_and_invalid_values(self):
        FakeSender.instances = []
        with tempfile.TemporaryDirectory() as directory, patch(
            "tucson_simulator_gui.SimulatorControlSender", FakeSender
        ):
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.speed_input.setValue(50)
            QTest.qWait(CONTROL_UPDATE_DELAY_MS + 50)
            self.assertEqual(len(FakeSender.instances), 0)
            self.assertIn("IP address", window.status_label.text())
            window.host_input.setText("192.0.2.10")
            window._connection_changed()
            window.heartbeat_profile_input.setChecked(True)
            window.coolant_enabled_input.setChecked(True)
            window.coolant_celsius_input.setValue(-1)
            QTest.qWait(CONTROL_UPDATE_DELAY_MS + 50)
            self.assertEqual(len(FakeSender.instances), 0)
            self.assertIn("coolant", window.status_label.text())
            window.coolant_celsius_input.setValue(90)
            QTest.qWait(CONTROL_UPDATE_DELAY_MS + 50)
            self.assertEqual(len(FakeSender.instances), 1)
            FakeSender.instances[0].complete()
            window.close()

    def test_rpm_slider_preserves_values_above_quick_range(self):
        with tempfile.TemporaryDirectory() as directory:
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.rpm_input.setValue(12000)
            self.assertEqual(window.rpm_input.value(), 12000)
            self.assertEqual(window.rpm_slider.value(), 8000)
            window.rpm_slider.setValue(5000)
            self.assertEqual(window.rpm_input.value(), 5000)
            window.close()

    def test_rpm_slider_enables_and_sends_profile_rpm(self):
        FakeSender.instances = []
        with tempfile.TemporaryDirectory() as directory, patch(
            "tucson_simulator_gui.SimulatorControlSender", FakeSender
        ):
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.host_input.setText("192.0.2.10")
            window.heartbeat_profile_input.setChecked(True)
            self.assertTrue(window.rpm_slider.isEnabled())
            window.rpm_slider.setValue(2000)
            QTest.qWait(CONTROL_UPDATE_DELAY_MS + 50)
            self.assertEqual(len(FakeSender.instances), 1)
            payload = FakeSender.instances[0].payload
            self.assertEqual(payload[0], 0)
            self.assertEqual(payload[11:16], b"\x01\xd0\x07\x00\x01")
            FakeSender.instances[0].complete()
            window.close()

    def test_profile_rpm_calibration_is_opt_in_and_rejects_overflow(self):
        with tempfile.TemporaryDirectory() as directory:
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.heartbeat_profile_input.setChecked(True)
            window.rpm_input.setValue(2000)
            self.assertFalse(window.rpm_calibration_input.isChecked())
            self.assertEqual(window._make_payload(False)[12:15], b"\xd0\x07\x00")
            window.rpm_calibration_input.setChecked(True)
            self.assertEqual(window._make_payload(False)[12:15], b"\x40\x1f\x00")
            window.rpm_input.setValue(4095)
            self.assertEqual(window._make_payload(False)[12:15], b"\xfc\x3f\x00")
            window.rpm_input.setValue(4096)
            with self.assertRaisesRegex(ValueError, "4095"):
                window._make_payload(False)
            window.heartbeat_profile_input.setChecked(False)
            self.assertEqual(window._make_payload(False)[12:15], b"\x00\x10\x00")
            window.close()

    def test_dashboard_sends_epb_and_prioritizes_sweep_stop(self):
        FakeSender.instances = []
        FakeDiagnosticSender.instances = []
        with tempfile.TemporaryDirectory() as directory, patch(
            "tucson_simulator_gui.SimulatorControlSender", FakeSender
        ), patch("tucson_simulator_gui.DiagnosticControlSender", FakeDiagnosticSender):
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.host_input.setText("192.0.2.10")
            window.epb_input.setCurrentIndex(3)
            self.assertEqual(FakeDiagnosticSender.instances[0].payload, b"\x01\x02")
            window.speed_slider.setValue(60)
            self.assertEqual(window.speed_gauge.value, 60)
            QTest.qWait(CONTROL_UPDATE_DELAY_MS + 50)
            window._queue_diagnostic(3)
            window._queue_diagnostic(5)
            window._queue_diagnostic(4)
            FakeDiagnosticSender.instances[0].complete(status=(2, 1, 0x390, 2))
            self.assertIn("0x390", window.sweep_status_label.text())
            self.assertEqual(FakeDiagnosticSender.instances[1].payload, b"\x04\x00")
            FakeDiagnosticSender.instances[1].complete()
            self.assertEqual(len(FakeDiagnosticSender.instances), 2)
            self.assertEqual(SIMULATOR_CONTROL.unpack(FakeSender.instances[0].payload)[1], 60)
            FakeSender.instances[0].complete()
            window.close()

    def test_diagnostics_use_real_tcp_and_read_fragmented_status(self):
        received = []
        errors = []
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(4)

        def serve():
            try:
                with server.accept()[0] as connection:
                    connection.settimeout(4)
                    packet = bytearray()
                    while len(packet) < TCP_PACKET_HEADER.size + 2:
                        chunk = connection.recv(TCP_PACKET_HEADER.size + 2 - len(packet))
                        if not chunk:
                            raise EOFError("Incomplete diagnostic command")
                        packet.extend(chunk)
                    received.append(bytes(packet))
                    connection.sendall(b"\x00\x02")
                    time.sleep(0.02)
                    connection.sendall(b"\x01\x90\x03\x02")
            except (OSError, EOFError) as error:
                errors.append(error)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                window = TucsonSimulatorWindow(
                    QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
                )
                try:
                    window.host_input.setText("127.0.0.1")
                    window.port_input.setValue(server.getsockname()[1])
                    window.epb_input.setCurrentIndex(3)
                    deadline = time.monotonic() + 3
                    while window._sender is not None and time.monotonic() < deadline:
                        QTest.qWait(20)
                    self.assertIsNone(window._sender)
                    self.assertEqual(received, [
                        TCP_PACKET_HEADER.pack(TCP_PACKET_TYPE_SIMULATOR_DIAGNOSTICS, 2)
                        + b"\x01\x02"
                    ])
                    self.assertIn("0x390", window.sweep_status_label.text())
                    self.assertIn("0x02", window.sweep_status_label.text())
                finally:
                    window.close()
        finally:
            thread.join(5)
            server.close()
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def test_diagnostic_rejection_is_visible_and_stops_polling(self):
        FakeDiagnosticSender.instances = []
        with tempfile.TemporaryDirectory() as directory, patch(
            "tucson_simulator_gui.DiagnosticControlSender", FakeDiagnosticSender
        ):
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.host_input.setText("192.0.2.10")
            window._start_sweep()
            self.assertTrue(window._diagnostic_timer.isActive())
            FakeDiagnosticSender.instances[0].complete(False, None)
            self.assertEqual(window.diagnostic_status_label.text(), "Connection failed")
            self.assertFalse(window._diagnostic_timer.isActive())
            window.close()

    def test_dashboard_reflows_without_horizontal_scroll_at_compact_width(self):
        with tempfile.TemporaryDirectory() as directory:
            window = TucsonSimulatorWindow(
                QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            )
            window.resize(650, 900)
            window.show()
            self.app.processEvents()
            self.assertEqual(window.centralWidget().horizontalScrollBar().maximum(), 0)
            window.close()


if __name__ == "__main__":
    unittest.main()
