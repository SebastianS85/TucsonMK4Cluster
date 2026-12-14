import socket
import struct
import sys
from collections import deque

from PyQt6.QtCore import QRectF, QSettings, QSignalBlocker, QThread, QTime, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QPainter, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

TCP_PACKET_HEADER = struct.Struct("<BH")
SIMULATOR_CONTROL = struct.Struct("<BHhBBBBB")
SIMULATOR_GEAR_CONTROL = struct.Struct("<BHhBBBBBB")
TCP_PACKET_TYPE_SIMULATOR_CONTROL = 6
TCP_PACKET_TYPE_SIMULATOR_DIAGNOSTICS = 7
DIAGNOSTIC_STATUS = struct.Struct("<BBHB")
DEFAULT_TCP_PORT = 3334
CONTROL_UPDATE_DELAY_MS = 150
TYPED_VALUE_DELAY_MS = 350


def encode_control_payload(
    automatic: bool,
    speed_kph: int,
    steering_degrees: float,
    accelerator: int,
    gear: int,
    left_blinker: bool,
    right_blinker: bool,
    driver_door_open: bool,
    driver_belt_latched: bool,
    experimental_coolant: bool = False,
    coolant_raw: int = 0,
    gear_frames: int = 0,
    experimental_rpm: bool = False,
    rpm_raw: int = 0,
    heartbeat_profile: bool = False,
    experimental_outside: bool = False,
    outside_celsius: float = 22,
    profile_coolant_celsius: int | None = None,
) -> bytes:
    steering_tenths = round(steering_degrees * 10)
    if not 0 <= speed_kph <= 255:
        raise ValueError("Speed must be between 0 and 255 km/h.")
    if not -5400 <= steering_tenths <= 5400:
        raise ValueError("Steering angle must be between -540 and 540 degrees.")
    if not 0 <= accelerator <= 100:
        raise ValueError("Accelerator must be between 0 and 100 percent.")
    if not 0 <= gear <= 7:
        raise ValueError("Gear code must be between 0 and 7.")
    if not 0 <= coolant_raw <= 255:
        raise ValueError("Experimental coolant value must be between 0 and 255.")
    if not 0 <= gear_frames <= 5:
        raise ValueError("Unknown gear frame selection.")
    if gear_frames and not 1 <= gear <= 4:
        raise ValueError("Experimental gear frames require Park, Reverse, Neutral or Drive.")
    if not 0 <= rpm_raw <= 0xFFFFFF:
        raise ValueError("Experimental RPM raw value must be between 0 and 16777215.")
    if heartbeat_profile and experimental_rpm and rpm_raw > 16383:
        raise ValueError("The heartbeat profile supports RPM values from 0 to 16383.")
    if heartbeat_profile and experimental_coolant and coolant_raw < 40:
        raise ValueError("The heartbeat profile supports coolant temperatures from 0 °C.")
    if not -40 <= outside_celsius <= 87.5:
        raise ValueError("Outside temperature must be between -40 and 87.5 °C.")
    outside_raw = (outside_celsius + 40) * 2
    if outside_raw != round(outside_raw):
        raise ValueError("Outside temperature must use 0.5 °C increments.")
    if experimental_outside and not heartbeat_profile:
        raise ValueError("Outside temperature requires the heartbeat profile.")
    if profile_coolant_celsius is not None:
        if not heartbeat_profile or not experimental_coolant:
            raise ValueError("Extended coolant temperature requires the heartbeat profile.")
        if not 216 <= profile_coolant_celsius <= 250:
            raise ValueError("Extended coolant temperature must be between 216 and 250 °C.")

    flags = (
        int(left_blinker)
        | (int(right_blinker) << 1)
        | (int(driver_door_open) << 2)
        | (int(driver_belt_latched) << 3)
    )
    values = (
        int(automatic),
        speed_kph,
        steering_tenths,
        accelerator,
        gear,
        flags,
        int(experimental_coolant),
        coolant_raw,
    )
    if experimental_rpm or heartbeat_profile:
        result = (
            SIMULATOR_GEAR_CONTROL.pack(*values, gear_frames)
            + bytes((int(experimental_rpm),))
            + rpm_raw.to_bytes(3, "little")
        )
        if heartbeat_profile:
            result += bytes((1,))
        if profile_coolant_celsius is not None:
            result += bytes((int(experimental_outside),
                             round(outside_raw) if experimental_outside else 0,
                             1, profile_coolant_celsius))
        elif experimental_outside:
            result += bytes((1, round(outside_raw), 1))
        return result
    if gear_frames:
        return SIMULATOR_GEAR_CONTROL.pack(*values, gear_frames)
    return SIMULATOR_CONTROL.pack(*values)


class SimulatorControlSender(QThread):
    completed = pyqtSignal(bool, str)

    def __init__(self, host: str, port: int, payload: bytes) -> None:
        super().__init__()
        self.host = host
        self.port = port
        self.payload = payload

    def run(self) -> None:
        try:
            with socket.create_connection((self.host, self.port), timeout=2.0) as connection:
                connection.settimeout(2.0)
                packet = TCP_PACKET_HEADER.pack(
                    TCP_PACKET_TYPE_SIMULATOR_CONTROL, len(self.payload)
                ) + self.payload
                connection.sendall(packet)
                response = connection.recv(1)
            if response == b"\x00":
                self.completed.emit(
                    True, "Controls accepted by the simulator; cluster response is not verified."
                )
            elif response:
                self.completed.emit(
                    False, "Firmware rejected the controls. Gear, RPM, heartbeat and "
                    "outside-temperature tests require the updated firmware."
                )
            else:
                self.completed.emit(False, "ESP32 closed the control connection.")
        except OSError as error:
            self.completed.emit(False, f"Wi-Fi/TCP error: {error}")


class DiagnosticControlSender(QThread):
    completed = pyqtSignal(bool, str, object)

    def __init__(self, host: str, port: int, payload: bytes) -> None:
        super().__init__()
        self.host = host
        self.port = port
        self.payload = payload

    def run(self) -> None:
        try:
            with socket.create_connection((self.host, self.port), timeout=2.0) as connection:
                connection.settimeout(2.0)
                connection.sendall(
                    TCP_PACKET_HEADER.pack(TCP_PACKET_TYPE_SIMULATOR_DIAGNOSTICS,
                                           len(self.payload)) + self.payload
                )
                response = connection.recv(1)
                if response != b"\x00":
                    message = ("Firmware rejected diagnostics; flash the updated firmware."
                               if response else "ESP32 closed the diagnostic connection.")
                    self.completed.emit(False, message, None)
                    return
                data = bytearray()
                while len(data) < DIAGNOSTIC_STATUS.size:
                    chunk = connection.recv(DIAGNOSTIC_STATUS.size - len(data))
                    if not chunk:
                        self.completed.emit(False, "Incomplete diagnostic response.", None)
                        return
                    data.extend(chunk)
            self.completed.emit(True, "Diagnostic command accepted.",
                                DIAGNOSTIC_STATUS.unpack(data))
        except OSError as error:
            self.completed.emit(False, f"Wi-Fi/TCP error: {error}", None)


class DashboardGauge(QWidget):
    def __init__(self, title: str, unit: str, maximum: int, color: str) -> None:
        super().__init__()
        self.title = title
        self.unit = unit
        self.maximum = maximum
        self.value = 0
        self.color = QColor(color)
        self.setMinimumSize(180, 160)

    def setValue(self, value: int) -> None:
        self.value = value
        self.update()

    def paintEvent(self, _) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        side = min(self.width() - 24, self.height() - 20)
        bounds = QRectF((self.width() - side) / 2, 8, side, side)
        painter.setPen(QPen(QColor("#243349"), 9, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap))
        painter.drawArc(bounds, 225 * 16, -270 * 16)
        painter.setPen(QPen(self.color, 9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawArc(bounds, 225 * 16, -round(270 * 16 * min(self.value, self.maximum)
                                                 / self.maximum))
        painter.setPen(QColor("#90a5bc"))
        painter.setFont(QFont("Segoe UI", 9, QFont.Weight.DemiBold))
        painter.drawText(QRectF(0, bounds.top() + side * .25, self.width(), 22),
                         Qt.AlignmentFlag.AlignCenter, self.title.upper())
        painter.setPen(QColor("#f1f7ff"))
        painter.setFont(QFont("Segoe UI", 24, QFont.Weight.Bold))
        painter.drawText(QRectF(0, bounds.top() + side * .38, self.width(), 42),
                         Qt.AlignmentFlag.AlignCenter, str(self.value))
        painter.setPen(QColor("#90a5bc"))
        painter.setFont(QFont("Segoe UI", 9))
        painter.drawText(QRectF(0, bounds.top() + side * .62, self.width(), 20),
                         Qt.AlignmentFlag.AlignCenter, self.unit)


class TucsonSimulatorWindow(QMainWindow):
    def __init__(self, settings: QSettings | None = None) -> None:
        super().__init__()
        self._sender: SimulatorControlSender | DiagnosticControlSender | None = None
        self._diagnostic_queue: deque[bytes] = deque()
        self._diagnostic_timer = QTimer(self)
        self._diagnostic_timer.setInterval(1000)
        self._diagnostic_timer.timeout.connect(self._poll_diagnostics)
        self._automatic = True
        self._pending_update = False
        self._closing = False
        self._entry_timers: list[QTimer] = []
        self._update_timer = QTimer(self)
        self._update_timer.setSingleShot(True)
        self._update_timer.setInterval(CONTROL_UPDATE_DELAY_MS)
        self._update_timer.timeout.connect(self._flush_controls)
        self._settings = settings if settings is not None else QSettings(
            "TucsonBench", "Simulator"
        )
        self.setWindowTitle("Tucson Cluster Bench Dashboard")
        self.resize(1100, 900)

        central = QWidget()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(central)
        self.setCentralWidget(scroll)
        self.setStyleSheet("""
            QWidget { background: #0c1522; color: #e7f0fb; font-family: Segoe UI; font-size: 11pt; }
            QScrollArea { border: none; }
            QGroupBox { background: #131f30; border: 1px solid #293b52;
                        border-radius: 10px; margin-top: 16px; padding: 14px 10px 10px;
                        font-weight: 600; }
            QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 5px;
                               color: #9eb4cb; }
            QLabel, QCheckBox { background: transparent; }
            QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
                background: #0c1726; border: 1px solid #36506b; border-radius: 5px;
                padding: 5px; selection-background-color: #166e82; }
            QPushButton { background: #1d4058; border: 1px solid #34627c;
                          border-radius: 6px; padding: 8px; }
            QPushButton:hover { background: #285a70; }
            QPushButton:pressed { background: #123143; }
            QSlider::groove:horizontal { height: 5px; background: #344a61; border-radius: 2px; }
            QSlider::sub-page:horizontal { background: #30c6d3; border-radius: 2px; }
            QSlider::handle:horizontal { background: #e7faff; width: 16px;
                                         margin: -6px 0; border-radius: 8px; }
        """)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)

        title = QLabel("TUCSON  /  BENCH DASHBOARD")
        title.setWordWrap(True)
        title.setStyleSheet("font-size: 21pt; font-weight: 700; color: #eef7ff;")
        layout.addWidget(title)
        subtitle = QLabel("CAN 1  •  REQUESTED VALUES — NO CLUSTER FEEDBACK")
        subtitle.setWordWrap(True)
        subtitle.setStyleSheet("color: #77a6bf; font-size: 9pt; font-weight: bold;")
        layout.addWidget(subtitle)

        warning = QLabel(
            "BENCH ONLY — connect to an electrically isolated cluster setup, "
            "never to a vehicle bus."
        )
        warning.setWordWrap(True)
        warning.setStyleSheet(
            "background: #5b2c1f; color: #fff1e8; padding: 10px; font-weight: bold;"
        )
        layout.addWidget(warning)

        network_box = QGroupBox("ESP32 Wi-Fi connection")
        network_form = QFormLayout(network_box)
        self.host_input = QLineEdit()
        self.host_input.setPlaceholderText("ESP32 IP address")
        self.port_input = QSpinBox()
        self.port_input.setRange(1, 65535)
        self.port_input.setValue(DEFAULT_TCP_PORT)
        network_form.addRow("IP address:", self.host_input)
        network_form.addRow("TCP control port:", self.port_input)
        layout.addWidget(network_box)

        self.mode_label = QLabel("Requested mode: automatic demo (until a control changes)")
        self.mode_label.setWordWrap(True)
        layout.addWidget(self.mode_label)
        self.status_label = QLabel("Enter the ESP32 IP address to send controls.")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        gauges_layout = QHBoxLayout()
        layout.addLayout(gauges_layout)
        cards_layout = QGridLayout()
        cards_layout.setSpacing(12)
        layout.addLayout(cards_layout)

        sensor_box = QGroupBox("Simulator inputs")
        sensor_form = QFormLayout(sensor_box)
        self.speed_input = QSpinBox()
        self.speed_input.setRange(0, 255)
        self.speed_input.setSuffix(" km/h")
        self.speed_slider = QSlider(Qt.Orientation.Horizontal)
        self.speed_slider.setRange(0, 255)
        self.steering_input = QDoubleSpinBox()
        self.steering_input.setRange(-540.0, 540.0)
        self.steering_input.setDecimals(1)
        self.steering_input.setSingleStep(5.0)
        self.steering_input.setSuffix("°")
        self.accelerator_input = QSpinBox()
        self.accelerator_input.setRange(0, 100)
        self.accelerator_input.setSuffix("%")
        self.gear_input = QComboBox()
        for label, code in (("Park", 1), ("Reverse", 2), ("Neutral", 3), ("Drive", 4)):
            self.gear_input.addItem(label, code)
        self.gear_frames_input = QComboBox()
        for label, code in (
            ("Default: 0x035 + 0x130", 0),
            ("Only 0x035 (accelerator + gear)", 1),
            ("Only 0x130 (shifter)", 2),
            ("Only 0x040 (gear alt)", 3),
            ("Only 0x045 (gear)", 4),
            ("Only 0x070 (gear alt 2)", 5),
        ):
            self.gear_frames_input.addItem(label, code)
        self.gear_frames_input.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.gear_frames_input.setMinimumContentsLength(12)
        self.left_blinker_input = QCheckBox("On")
        self.right_blinker_input = QCheckBox("On")
        self.driver_door_input = QCheckBox("Open")
        self.driver_belt_input = QCheckBox("Latched")
        self.driver_belt_input.setChecked(True)

        speed_card = QGroupBox("VEHICLE SPEED")
        speed_card_layout = QVBoxLayout(speed_card)
        self.speed_gauge = DashboardGauge("Speed", "km/h", 255, "#31d3d5")
        self.speed_input.valueChanged.connect(self.speed_gauge.setValue)
        speed_card_layout.addWidget(self.speed_gauge)
        speed_card_layout.addWidget(self._slider_row(self.speed_input, self.speed_slider))
        gauges_layout.addWidget(speed_card, 1)

        sensor_form.addRow("Steering angle:", self.steering_input)
        sensor_form.addRow("Accelerator:", self.accelerator_input)
        sensor_form.addRow("Gear:", self.gear_input)
        sensor_form.addRow("Gear frame test:", self.gear_frames_input)
        sensor_form.addRow("Left blinker:", self.left_blinker_input)
        sensor_form.addRow("Right blinker:", self.right_blinker_input)
        sensor_form.addRow("Driver door:", self.driver_door_input)
        sensor_form.addRow("Driver seat belt:", self.driver_belt_input)
        cards_layout.addWidget(sensor_box, 0, 0, 2, 1)

        profile_box = QGroupBox("HEARTBEAT PROFILE")
        profile_form = QFormLayout(profile_box)
        self.heartbeat_profile_input = QCheckBox("Enable profile on CAN 1")
        profile_form.addRow(self.heartbeat_profile_input)
        profile_note = QLabel(
            "Off by default. This emulates safety and chassis statuses and may hide "
            "or introduce warnings. Only for an isolated bench. With this profile, "
            "the RPM and coolant controls use candidate 0x06A; the auto demo "
            "overrides them."
        )
        profile_note.setWordWrap(True)
        profile_form.addRow(profile_note)
        cards_layout.addWidget(profile_box, 0, 1)

        experiment_box = QGroupBox("COOLANT CANDIDATE")
        experiment_form = QFormLayout(experiment_box)
        self.coolant_enabled_input = QCheckBox("Transmit candidate engine frame")
        self.coolant_celsius_input = QSpinBox()
        self.coolant_celsius_input.setRange(-40, 250)
        self.coolant_celsius_input.setValue(90)
        self.coolant_celsius_input.setSuffix(" °C")
        self.coolant_celsius_input.setEnabled(False)
        self.coolant_enabled_input.toggled.connect(self.coolant_celsius_input.setEnabled)
        self.coolant_slider = QSlider(Qt.Orientation.Horizontal)
        self.coolant_slider.setRange(-40, 250)
        self.coolant_slider.setValue(90)
        self.coolant_slider.sliderPressed.connect(
            lambda: self.coolant_enabled_input.setChecked(True)
        )
        self.coolant_celsius_input.valueChanged.connect(
            lambda: self.coolant_enabled_input.setChecked(True)
        )
        experiment_form.addRow(self.coolant_enabled_input)
        experiment_form.addRow(
            "Coolant:", self._slider_row(self.coolant_celsius_input, self.coolant_slider)
        )
        experiment_note = QLabel(
            "Off by default. The supplied DBC also identifies 0x100 as an "
            "accelerator/brake frame. The raw = °C + 40 conversion is an "
            "unverified assumption; the gauge may not respond and warnings may appear."
        )
        experiment_note.setWordWrap(True)
        experiment_form.addRow(experiment_note)
        self.outside_enabled_input = QCheckBox("Set outside temperature in 0x145")
        self.outside_enabled_input.setEnabled(False)
        self.outside_celsius_input = QDoubleSpinBox()
        self.outside_celsius_input.setRange(-40, 87.5)
        self.outside_celsius_input.setDecimals(1)
        self.outside_celsius_input.setSingleStep(0.5)
        self.outside_celsius_input.setValue(22)
        self.outside_celsius_input.setSuffix(" °C")
        self.outside_celsius_input.setEnabled(False)
        self.outside_enabled_input.toggled.connect(self.outside_celsius_input.setEnabled)
        self.heartbeat_profile_input.toggled.connect(self.outside_enabled_input.setEnabled)
        self.heartbeat_profile_input.toggled.connect(
            lambda enabled: self.outside_enabled_input.setChecked(
                enabled and self.outside_enabled_input.isChecked()
            )
        )
        experiment_form.addRow(self.outside_enabled_input)
        experiment_form.addRow("Outside:", self.outside_celsius_input)
        outside_note = QLabel(
            "Requires the heartbeat profile and updated firmware. Uses 0x145 byte 21 "
            "at 0.5 °C per bit with a -40 °C offset. Cluster response is unverified."
        )
        outside_note.setWordWrap(True)
        experiment_form.addRow(outside_note)
        cards_layout.addWidget(experiment_box, 1, 1)

        rpm_box = QGroupBox("RPM CANDIDATE")
        rpm_form = QFormLayout(rpm_box)
        self.rpm_enabled_input = QCheckBox("Transmit candidate 0x0B5 frame")
        self.rpm_input = QSpinBox()
        self.rpm_input.setRange(0, 0xFFFFFF)
        self.rpm_input.setSingleStep(100)
        self.rpm_input.setSuffix(" RPM")
        self.rpm_slider = QSlider(Qt.Orientation.Horizontal)
        self.rpm_slider.setRange(0, 8000)
        self.rpm_slider.sliderPressed.connect(lambda: self.rpm_enabled_input.setChecked(True))
        self.rpm_input.valueChanged.connect(lambda: self.rpm_enabled_input.setChecked(True))
        rpm_card = QGroupBox("ENGINE SPEED")
        rpm_card_layout = QVBoxLayout(rpm_card)
        self.rpm_gauge = DashboardGauge("Engine", "RPM", 8000, "#f5b859")
        self.rpm_input.valueChanged.connect(self.rpm_gauge.setValue)
        rpm_card_layout.addWidget(self.rpm_gauge)
        rpm_card_layout.addWidget(self._slider_row(self.rpm_input, self.rpm_slider))
        self.rpm_calibration_input = QCheckBox("4× RPM correction")
        self.rpm_calibration_input.setEnabled(False)
        self.rpm_calibration_input.setToolTip(
            "Experimental correction for the reported 2000-to-500 RPM mismatch. "
            "Only applies to the heartbeat profile and needs cluster verification."
        )
        self.heartbeat_profile_input.toggled.connect(self.rpm_calibration_input.setEnabled)
        rpm_card_layout.addWidget(self.rpm_calibration_input)
        gauges_layout.addWidget(rpm_card, 1)
        rpm_form.addRow(self.rpm_enabled_input)
        rpm_slider_note = QLabel(
            "Moving the slider enables RPM control. The experimental 4× correction "
            "supports up to 4095 RPM."
        )
        rpm_slider_note.setWordWrap(True)
        rpm_form.addRow(rpm_slider_note)
        rpm_note = QLabel(
            "Off by default. Assumes 1 raw unit = 1 RPM, but scaling, frame length "
            "and compatibility are unverified. The gauge may not respond correctly; "
            "warnings may appear. Updated firmware is required."
        )
        rpm_note.setWordWrap(True)
        rpm_form.addRow(rpm_note)
        cards_layout.addWidget(rpm_box, 2, 0)

        diagnostics_box = QGroupBox("EPB & SCANNER  •  CAN 1")
        diagnostics_layout = QVBoxLayout(diagnostics_box)
        epb_row = QHBoxLayout()
        epb_row.addWidget(QLabel("EPB B3:"))
        self.epb_input = QComboBox()
        self.epb_input.addItem("Select a value", None)
        for value in range(3):
            self.epb_input.addItem(f"0x{value:02X}", value)
        epb_row.addWidget(self.epb_input, 1)
        diagnostics_layout.addLayout(epb_row)
        epb_note = QLabel("EPB affects 0x165 only when the heartbeat profile is enabled.")
        epb_note.setWordWrap(True)
        diagnostics_layout.addWidget(epb_note)
        self.sweep_payload_input = QComboBox()
        self.sweep_payload_input.addItem("All-zero payload", 2)
        self.sweep_payload_input.addItem("00 00 00 40 12 0C 00 00", 3)
        diagnostics_layout.addWidget(self.sweep_payload_input)
        sweep_buttons = QGridLayout()
        for index, (label, command) in enumerate(
            (("Start", None), ("Hold", 5), ("Resume", 6), ("Stop", 4))
        ):
            button = QPushButton(label)
            if command is None:
                button.clicked.connect(self._start_sweep)
            else:
                button.clicked.connect(lambda _=False, value=command:
                                       self._queue_diagnostic(value))
            sweep_buttons.addWidget(button, index // 2, index % 2)
        diagnostics_layout.addLayout(sweep_buttons)
        refresh_button = QPushButton("Refresh / monitor sweep")
        refresh_button.clicked.connect(lambda: self._queue_diagnostic(0))
        diagnostics_layout.addWidget(refresh_button)
        self.sweep_status_label = QLabel("Scanner: not queried")
        self.sweep_status_label.setWordWrap(True)
        diagnostics_layout.addWidget(self.sweep_status_label)
        sweep_note = QLabel("Unverified probes can conflict with other CAN traffic. Bench only.")
        sweep_note.setWordWrap(True)
        diagnostics_layout.addWidget(sweep_note)
        self.diagnostic_status_label = QLabel("Requires updated firmware; scan is off at boot.")
        self.diagnostic_status_label.setWordWrap(True)
        diagnostics_layout.addWidget(self.diagnostic_status_label)
        cards_layout.addWidget(diagnostics_box, 2, 1)
        self.epb_input.currentIndexChanged.connect(self._set_epb)
        self._cards_layout = cards_layout
        self._cards = (sensor_box, profile_box, experiment_box, rpm_box, diagnostics_box)
        self._responsive_forms = (network_form, sensor_form, profile_form,
                                  experiment_form, rpm_form)
        self._dashboard_columns = 0

        def update_experiment_labels(enabled: bool) -> None:
            if enabled:
                self.coolant_enabled_input.setText("Set coolant in candidate 0x06A")
                self.rpm_enabled_input.setText("Set RPM in candidate 0x06A")
                experiment_note.setText(
                    "Profile assumption: the 0x06A coolant byte equals degrees C. "
                    "Supported range: 0–250 °C. The gauge may stay centered from "
                    "80–100 °C. Unverified on this cluster."
                )
                rpm_note.setText(
                    "Profile assumption: 0x06A stores RPM × 4 in two fields; "
                    "0x040's engine-RPM-display field is also set to RPM × 4. "
                    "Supported range: 0–16383 RPM. Unverified on this cluster."
                )
            else:
                self.coolant_enabled_input.setText("Transmit candidate engine frame")
                self.rpm_enabled_input.setText("Transmit candidate 0x0B5 frame")
                experiment_note.setText(
                    "Off by default. The supplied DBC also identifies 0x100 as an "
                    "accelerator/brake frame. The raw = °C + 40 conversion is an "
                    "unverified assumption; the gauge may not respond and warnings may appear."
                )
                rpm_note.setText(
                    "Off by default. Assumes 1 raw unit = 1 RPM, but scaling, frame length "
                    "and compatibility are unverified. The gauge may not respond correctly; "
                    "warnings may appear. Updated firmware is required."
                )

        self.heartbeat_profile_input.toggled.connect(update_experiment_labels)

        note = QLabel(
            "Changes are sent automatically and switch to manual mode. Resume the "
            "built-in demo with the button below. Gear-frame tests are "
            "unverified; modes without 0x035 do not transmit the accelerator frame. "
            "Updated firmware is required for single-frame tests."
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        button_layout = QHBoxLayout()
        self.retry_button = QPushButton("Retry / send now")
        self.auto_button = QPushButton("Resume auto demo")
        self.retry_button.clicked.connect(self._retry_controls)
        self.auto_button.clicked.connect(self.resume_auto_demo)
        button_layout.addWidget(self.retry_button)
        button_layout.addWidget(self.auto_button)
        layout.addLayout(button_layout)

        layout.addStretch()

        self.host_input.setText(self._settings.value("network/host", "", type=str))
        if self._settings.status() != QSettings.Status.NoError:
            self.status_label.setText("Could not read saved connection settings.")
        self.host_input.editingFinished.connect(self._connection_changed)
        for control in (self.speed_input, self.steering_input, self.accelerator_input,
                        self.coolant_celsius_input, self.rpm_input, self.outside_celsius_input):
            control.setKeyboardTracking(False)
            control.valueChanged.connect(self._control_changed)
            entry_timer = QTimer(self)
            entry_timer.setSingleShot(True)
            entry_timer.setInterval(TYPED_VALUE_DELAY_MS)
            entry_timer.timeout.connect(control.interpretText)
            control.editingFinished.connect(entry_timer.stop)
            control.lineEdit().textEdited.connect(
                lambda _, timer=entry_timer: timer.start()
            )
            self._entry_timers.append(entry_timer)
        for control in (self.gear_input, self.gear_frames_input):
            control.currentIndexChanged.connect(self._control_changed)
        for control in (self.left_blinker_input, self.right_blinker_input,
                        self.driver_door_input, self.driver_belt_input,
                        self.coolant_enabled_input, self.rpm_enabled_input,
                        self.heartbeat_profile_input, self.rpm_calibration_input,
                        self.outside_enabled_input):
            control.toggled.connect(self._control_changed)
        self.port_input.valueChanged.connect(self._connection_changed)
        self._layout_dashboard()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "_cards"):
            self._layout_dashboard()

    def _layout_dashboard(self) -> None:
        narrow = self.width() < 800
        wrap = (QFormLayout.RowWrapPolicy.WrapAllRows if narrow
                else QFormLayout.RowWrapPolicy.DontWrapRows)
        for form in self._responsive_forms:
            form.setRowWrapPolicy(wrap)
        sensor, profile, coolant, rpm, diagnostics = self._cards
        threshold = max(
            sensor.minimumSizeHint().width() + max(profile.minimumSizeHint().width(),
                                                    coolant.minimumSizeHint().width()),
            rpm.minimumSizeHint().width() + diagnostics.minimumSizeHint().width(),
        ) + 64
        columns = 2 if self.width() >= threshold else 1
        if columns == self._dashboard_columns:
            return
        self._dashboard_columns = columns
        for card in self._cards:
            self._cards_layout.removeWidget(card)
        if columns == 1:
            for row, card in enumerate(self._cards):
                self._cards_layout.addWidget(card, row, 0)
        else:
            self._cards_layout.addWidget(sensor, 0, 0, 2, 1)
            self._cards_layout.addWidget(profile, 0, 1)
            self._cards_layout.addWidget(coolant, 1, 1)
            self._cards_layout.addWidget(rpm, 2, 0)
            self._cards_layout.addWidget(diagnostics, 2, 1)

    @staticmethod
    def _slider_row(spinbox: QSpinBox, slider: QSlider) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(slider, 1)
        layout.addWidget(spinbox)
        slider.valueChanged.connect(spinbox.setValue)

        def update_slider(value: int) -> None:
            with QSignalBlocker(slider):
                slider.setValue(value)

        spinbox.valueChanged.connect(update_slider)
        return row

    def _save_host(self) -> bool:
        self._settings.setValue("network/host", self.host_input.text().strip())
        self._settings.sync()
        if self._settings.status() != QSettings.Status.NoError:
            self.status_label.setText("Could not save the ESP32 IP address.")
            return False
        return True

    def _make_payload(self, automatic: bool) -> bytes:
        rpm = self.rpm_input.value()
        if (self.heartbeat_profile_input.isChecked() and self.rpm_enabled_input.isChecked()
                and self.rpm_calibration_input.isChecked()):
            if rpm > 4095:
                raise ValueError("The 4× RPM calibration supports at most 4095 RPM.")
            rpm *= 4
        coolant = self.coolant_celsius_input.value()
        coolant_raw = coolant + 40
        profile_coolant = None
        if coolant_raw > 255:
            if self.coolant_enabled_input.isChecked():
                if not self.heartbeat_profile_input.isChecked():
                    raise ValueError("Coolant above 215 °C requires the heartbeat profile.")
                profile_coolant = coolant
            coolant_raw = 255
        return encode_control_payload(
            automatic=automatic,
            speed_kph=self.speed_input.value(),
            steering_degrees=self.steering_input.value(),
            accelerator=self.accelerator_input.value(),
            gear=self.gear_input.currentData(),
            left_blinker=self.left_blinker_input.isChecked(),
            right_blinker=self.right_blinker_input.isChecked(),
            driver_door_open=self.driver_door_input.isChecked(),
            driver_belt_latched=self.driver_belt_input.isChecked(),
            experimental_coolant=self.coolant_enabled_input.isChecked(),
            coolant_raw=coolant_raw,
            gear_frames=self.gear_frames_input.currentData(),
            experimental_rpm=self.rpm_enabled_input.isChecked(),
            rpm_raw=rpm,
            heartbeat_profile=self.heartbeat_profile_input.isChecked(),
            experimental_outside=self.outside_enabled_input.isChecked(),
            outside_celsius=self.outside_celsius_input.value(),
            profile_coolant_celsius=profile_coolant,
        )

    def _connection_changed(self) -> None:
        if self._save_host() and self._pending_update:
            self._update_timer.start()

    def _set_epb(self) -> None:
        value = self.epb_input.currentData()
        if value is not None:
            self._queue_diagnostic(1, value)

    def _start_sweep(self) -> None:
        self._queue_diagnostic(self.sweep_payload_input.currentData())

    def _queue_diagnostic(self, command: int, value: int = 0) -> None:
        if self._closing:
            return
        if not self.host_input.text().strip():
            self.diagnostic_status_label.setText("Enter the ESP32 IP address first.")
            return
        if command == 4:
            self._diagnostic_queue = deque(
                item for item in self._diagnostic_queue if item[0] not in (2, 3, 4, 5, 6)
            )
            self._diagnostic_queue.appendleft(bytes((command, value)))
            self.diagnostic_status_label.setText("Stopping sweep; queued sweep actions canceled.")
            self._diagnostic_timer.start()
            self._send_next_diagnostic()
            return
        if len(self._diagnostic_queue) >= 16:
            self.diagnostic_status_label.setText("Diagnostic command queue full; retry.")
            return
        self._diagnostic_queue.append(bytes((command, value)))
        self.diagnostic_status_label.setText("Diagnostic command pending…")
        self._diagnostic_timer.start()
        self._send_next_diagnostic()

    def _poll_diagnostics(self) -> None:
        if (not self._closing and self._sender is None and not self._diagnostic_queue
                and not self._pending_update):
            self._queue_diagnostic(0)

    def _send_next_diagnostic(self) -> None:
        if self._closing or self._sender is not None or not self._diagnostic_queue:
            return
        host = self.host_input.text().strip()
        if not host:
            self._diagnostic_queue.clear()
            self._diagnostic_timer.stop()
            self.diagnostic_status_label.setText("Enter the ESP32 IP address first.")
            return
        payload = self._diagnostic_queue.popleft()
        self.diagnostic_status_label.setText("Sending diagnostic command…")
        self._sender = DiagnosticControlSender(host, self.port_input.value(), payload)
        self._sender.completed.connect(self._show_diagnostic_result)
        self._sender.finished.connect(self._sender_finished)
        self._sender.start()

    def _show_diagnostic_result(self, success: bool, message: str, status: object) -> None:
        if not self._diagnostic_queue or not success:
            self.diagnostic_status_label.setText(message)
        if not success or not isinstance(status, tuple) or len(status) != 4:
            self._diagnostic_timer.stop()
            return
        state, pattern, can_id, epb = status
        states = {
            0: "stopped",
            1: "listening for active IDs",
            2: "scanning",
            3: "held",
            4: "stopped: CAN transmit queue failed",
            5: "complete",
        }
        id_valid = (0x380 <= can_id <= 0x39F or 0x490 <= can_id <= 0x4FF)
        if (state not in states or pattern not in (0, 1) or epb not in (0, 1, 2)
                or (state in (2, 3) and not id_valid)):
            self._diagnostic_timer.stop()
            self.diagnostic_status_label.setText("Invalid diagnostic status from firmware.")
            return
        current = f" · ID 0x{can_id:03X}" if state in (2, 3) else ""
        payload = "pattern" if pattern else "zero"
        self.sweep_status_label.setText(
            f"Scanner [{QTime.currentTime().toString('HH:mm:ss')}]: {states[state]}"
            f"{current} · {payload} · EPB B3: 0x{epb:02X}"
        )

    def _control_changed(self) -> None:
        self._automatic = False
        self.mode_label.setText("Requested mode: manual")
        self._pending_update = True
        self.status_label.setStyleSheet("")
        self.status_label.setText("Changes pending…")
        if not self._update_timer.isActive():
            self._update_timer.start()

    def resume_auto_demo(self) -> None:
        self._automatic = True
        self.mode_label.setText("Requested mode: automatic demo")
        self._retry_controls()

    def _retry_controls(self) -> None:
        self._pending_update = True
        self._update_timer.stop()
        self._flush_controls()

    def _flush_controls(self) -> None:
        if self._closing or not self._pending_update or self._sender is not None:
            return
        if self._diagnostic_queue:
            self._send_next_diagnostic()
            return
        host = self.host_input.text().strip()
        if not host:
            self.status_label.setText("Enter the ESP32 IP address first.")
            return

        try:
            payload = self._make_payload(self._automatic)
        except ValueError as error:
            self.status_label.setText(str(error))
            self.status_label.setStyleSheet("color: #b4232f; font-weight: bold;")
            return

        self._pending_update = False
        self.status_label.setStyleSheet("")
        self.status_label.setText("Sending controls…")
        self._sender = SimulatorControlSender(
            host, self.port_input.value(), payload
        )
        self._sender.completed.connect(self._show_result)
        self._sender.finished.connect(self._sender_finished)
        self._sender.start()

    def _show_result(self, success: bool, message: str) -> None:
        if self._pending_update:
            return
        self.status_label.setText(message)
        color = "#238636" if success else "#b4232f"
        self.status_label.setStyleSheet(f"color: {color}; font-weight: bold;")

    def _sender_finished(self) -> None:
        if self._sender is not None:
            self._sender.deleteLater()
            self._sender = None
        if self._diagnostic_queue:
            self._send_next_diagnostic()
        elif self._pending_update and not self._update_timer.isActive():
            self._flush_controls()

    def closeEvent(self, event) -> None:
        self._closing = True
        self._update_timer.stop()
        self._diagnostic_timer.stop()
        self._diagnostic_queue.clear()
        for timer in self._entry_timers:
            timer.stop()
        if self._sender is not None and self._sender.isRunning():
            self._sender.wait(4500)
        if not self._save_host():
            QMessageBox.warning(self, "Settings error", "Could not save the ESP32 IP address.")
        event.accept()


def main() -> int:
    application = QApplication(sys.argv)
    window = TucsonSimulatorWindow()
    window.show()
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
