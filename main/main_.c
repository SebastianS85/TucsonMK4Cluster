#ifdef TUCSON_SIMULATOR_MAIN

#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"

#include "app_setup.h"
#include "app_stats_ui.h"
#include "can_services.h"
#include "driver/uart.h"
#include "esp_err.h"
#include "esp_log.h"
#include "nvs_flash.h"
#include "secrets.h"
#include "tcp_service.h"
#include "tucson_heartbeat_data.h"

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#define TUCSON_SIM_PERIOD_MS 10
#define TUCSON_CRC16_POLYNOMIAL 0x1021U
#define TUCSON_CRC16_INITIAL 0x0000U
#define TUCSON_CONTROL_PAYLOAD_SIZE 8U
#define TUCSON_CONTROL_EXTENDED_PAYLOAD_SIZE 10U
#define TUCSON_CONTROL_GEAR_PAYLOAD_SIZE 11U
#define TUCSON_CONTROL_RPM_PAYLOAD_SIZE 15U
#define TUCSON_CONTROL_HEARTBEAT_PAYLOAD_SIZE 16U
#define TUCSON_CONTROL_OUTSIDE_PAYLOAD_SIZE 18U
#define TUCSON_CONTROL_OUTSIDE_FD_PAYLOAD_SIZE 19U
#define TUCSON_CONTROL_COOLANT_FD_PAYLOAD_SIZE 20U

typedef enum {
    GEAR_FRAMES_DEFAULT = 0,
    GEAR_FRAME_ACCELERATOR = 1,
    GEAR_FRAME_SHIFTER = 2,
    GEAR_FRAME_ALT = 3,
    GEAR_FRAME_GEAR = 4,
    GEAR_FRAME_ALT_2 = 5,
} tucson_gear_frames_t;

static const char *TAG = "tucson_sim";

static const app_setup_can_config_t can_config = {
    .node1 = {
        .arbitration_bitrate = 500000,
        .data_bitrate = 2000000,
        .mode = CAN_MODE_FD,
        .listen_only = false,
    },
    .node2 = {
        .arbitration_bitrate = 500000,
        .data_bitrate = 2000000,
        .mode = CAN_MODE_FD,
        .listen_only = false,
    },
};

typedef struct {
    uint32_t speed_kph;
    int16_t steering_tenths_degrees;
    uint8_t gear;
    uint8_t accelerator;
    uint8_t cycle;
    bool automatic;
    bool left_blinker;
    bool right_blinker;
    bool driver_door_open;
    bool driver_belt_latched;
    bool experimental_coolant;
    uint8_t coolant_raw;
    bool coolant_direct;
    uint8_t coolant_celsius;
    bool experimental_rpm;
    uint32_t rpm_raw;
    tucson_gear_frames_t gear_frames;
    bool heartbeat_profile;
    bool experimental_outside;
    bool outside_fd;
    uint8_t outside_value;
    uint8_t epb_byte3;
} tucson_sim_state_t;

static tucson_sim_state_t s_sim_state = {
    .gear = 1,
    .automatic = true,
    .driver_belt_latched = true,
};
static portMUX_TYPE s_sim_state_mux = portMUX_INITIALIZER_UNLOCKED;
static bool s_transmit_profile;

typedef enum {
    SWEEP_START_ZERO,
    SWEEP_START_PATTERN,
    SWEEP_STOP,
    SWEEP_HOLD,
    SWEEP_RESUME,
    SWEEP_STATUS,
} sweep_command_t;

static QueueHandle_t s_sweep_commands;
static uint8_t s_sweep_status[4] = {0, 0, 0xFF, 0xFF};
static portMUX_TYPE s_sweep_status_mux = portMUX_INITIALIZER_UNLOCKED;

static uint8_t tucson_dlc_code(size_t payload_length)
{
    switch (payload_length) {
        case 0:
        case 1:
        case 2:
        case 3:
        case 4:
        case 5:
        case 6:
        case 7:
        case 8:
            return (uint8_t)payload_length;
        case 12:
            return 9;
        case 16:
            return 10;
        case 20:
            return 11;
        case 24:
            return 12;
        case 32:
            return 13;
        case 48:
            return 14;
        case 64:
            return 15;
        default:
            return 0;
    }
}

static void set_little_endian(uint8_t *data, uint32_t start_bit,
                              uint8_t bit_length, uint32_t value)
{
    for (uint8_t bit = 0; bit < bit_length; ++bit) {
        if (value & (1U << bit)) {
            data[(start_bit + bit) / 8] |= (uint8_t)(1U << ((start_bit + bit) % 8));
        }
    }
}

static void update_common_fields(uint8_t *data, uint8_t counter)
{
    set_little_endian(data, 16, 8, counter);
}

static uint16_t tucson_crc16_byte(uint16_t crc, uint8_t value)
{
    crc ^= (uint16_t)((uint16_t)value << 8);
    for (uint8_t bit = 0; bit < 8; ++bit) {
        crc = (crc & 0x8000U)
                  ? (uint16_t)((crc << 1) ^ TUCSON_CRC16_POLYNOMIAL)
                  : (uint16_t)(crc << 1);
    }
    return crc;
}

static void update_checksum(uint32_t can_id, uint8_t *data, size_t length)
{
    uint16_t crc = TUCSON_CRC16_INITIAL;
    for (size_t index = 2; index < length; ++index) {
        crc = tucson_crc16_byte(crc, data[index]);
    }
    crc = tucson_crc16_byte(crc, (uint8_t)can_id);
    crc = tucson_crc16_byte(crc, (uint8_t)(can_id >> 8));
    if (length == 8U) {
        crc ^= 0x5F29U;
    } else if (length == 16U) {
        crc ^= 0x041DU;
    } else if (length == 24U) {
        crc ^= 0x819DU;
    } else if (length == 32U) {
        crc ^= 0x9F5BU;
    }
    set_little_endian(data, 0, 16, crc);
}

static esp_err_t tucson_transmit_frame(uint32_t can_id, uint8_t *payload,
                                       size_t payload_length, bool can_fd,
                                       TickType_t timeout)
{
    const twai_frame_t frame = {
        .header = {
            .id = can_id,
            .ide = 0,
            .fdf = can_fd,
            .brs = can_fd,
            .esi = 0,
            .dlc = tucson_dlc_code(payload_length),
        },
        .buffer = payload,
        .buffer_len = payload_length,
    };

    esp_err_t result = twai_mgr_async_transmit(
        can_services_get_node(1), &frame, timeout);
    if (result == ESP_OK) {
        app_stats_inc_tx_node1();
        app_stats_inc_gen_tx_ok();
    }
    return result;
}

static esp_err_t tucson_transmit(uint32_t can_id, uint8_t *payload,
                                 size_t payload_length)
{
    return tucson_transmit_frame(can_id, payload, payload_length,
                                 payload_length > 8,
                                 s_transmit_profile ? 0 : pdMS_TO_TICKS(20));
}

static uint8_t alternate_gear_code(uint8_t gear)
{
    switch (gear) {
        case 1: return 0;
        case 2: return 7;
        case 3: return 6;
        case 4: return 5;
        default: return gear;
    }
}

static esp_err_t send_accelerator(const tucson_sim_state_t *state)
{
    uint8_t data[32] = {0};
    update_common_fields(data, state->cycle);
    set_little_endian(data, 40, 8, state->accelerator);
    set_little_endian(data, 192, 3, alternate_gear_code(state->gear));
    update_checksum(0x035, data, sizeof(data));
    return tucson_transmit(0x035, data, sizeof(data));
}

static esp_err_t send_wheel_speeds(const tucson_sim_state_t *state)
{
    uint8_t data[24] = {0};
    uint32_t raw_speed = state->speed_kph * 32U;
    update_common_fields(data, state->cycle);
    if (state->heartbeat_profile) {
        data[3] = 0x35;
        data[4] = 0x34;
        data[5] = 0x29;
        data[6] = 0x30;
        data[7] = state->speed_kph == 0 ? 0 : 0x05;
    } else {
        data[7] |= 0x01;
    }
    set_little_endian(data, 64, 14, raw_speed);
    set_little_endian(data, 80, 14, raw_speed);
    set_little_endian(data, 96, 14, raw_speed);
    set_little_endian(data, 112, 14, raw_speed);
    update_checksum(0x0A0, data, sizeof(data));
    return tucson_transmit(0x0A0, data, sizeof(data));
}

static esp_err_t send_steering(const tucson_sim_state_t *state)
{
    uint8_t data[16] = {0};
    update_common_fields(data, state->cycle);
    set_little_endian(data, 24, 16, (uint16_t)state->steering_tenths_degrees);
    set_little_endian(data, 40, 8, state->heartbeat_profile ? 0 : 32);
    if (state->heartbeat_profile) {
        data[6] = 0x07;
    }
    update_checksum(0x125, data, sizeof(data));
    return tucson_transmit(0x125, data, sizeof(data));
}

static esp_err_t send_gear_shifter(const tucson_sim_state_t *state)
{
    uint8_t data[16] = {0};
    update_common_fields(data, state->cycle);
    set_little_endian(data, 64, 3, state->gear);
    update_checksum(0x130, data, sizeof(data));
    return tucson_transmit(0x130, data, sizeof(data));
}

static esp_err_t send_alternate_gear(const tucson_sim_state_t *state)
{
    uint8_t data[32] = {0};
    uint32_t can_id;
    uint32_t gear_bit;
    size_t length = sizeof(data);

    switch (state->gear_frames) {
        case GEAR_FRAME_ALT:
            can_id = 0x040;
            gear_bit = 32;
            break;
        case GEAR_FRAME_GEAR:
            can_id = 0x045;
            gear_bit = 44;
            length = 24;
            break;
        case GEAR_FRAME_ALT_2:
            can_id = 0x070;
            gear_bit = 60;
            break;
        default:
            return ESP_ERR_INVALID_ARG;
    }
    update_common_fields(data, state->cycle);
    set_little_endian(data, gear_bit, 3, alternate_gear_code(state->gear));
    update_checksum(can_id, data, length);
    return tucson_transmit(can_id, data, length);
}

static esp_err_t send_experimental_coolant(const tucson_sim_state_t *state)
{
    uint8_t data[32] = {0};
    update_common_fields(data, state->cycle);
    set_little_endian(data, 40, 8, state->coolant_raw);
    update_checksum(0x100, data, sizeof(data));
    return tucson_transmit(0x100, data, sizeof(data));
}

static esp_err_t send_experimental_rpm(const tucson_sim_state_t *state)
{
    uint8_t data[32] = {0};
    update_common_fields(data, state->cycle);
    set_little_endian(data, 176, 24, state->rpm_raw);
    update_checksum(0x0B5, data, sizeof(data));
    return tucson_transmit(0x0B5, data, sizeof(data));
}

static esp_err_t send_profile_engine(const tucson_sim_state_t *state, uint8_t counter)
{
    uint8_t data[32] = {
        0, 0, 0, 0x70, 0x0A, 0x52, 0x70, 0x0A, 0, 0, 0, 0, 0,
        0x9F, 0x02,
    };
    data[2] = counter;
    if (state->experimental_rpm) {
        uint16_t rpm = (uint16_t)(state->rpm_raw * 4U);
        data[3] = data[6] = (uint8_t)rpm;
        data[4] = data[7] = (uint8_t)(rpm >> 8);
    }
    if (state->experimental_coolant) {
        data[5] = state->coolant_direct
                      ? state->coolant_celsius
                      : (uint8_t)(state->coolant_raw - 40U);
    }
    if (state->speed_kph != 0) {
        data[8] = 0x50;
        data[10] = 0x10;
        data[13] = 0x7D;
        data[14] = 0x05;
    }
    update_checksum(0x06A, data, sizeof(data));
    return tucson_transmit_frame(0x06A, data, sizeof(data), true, 0);
}

static esp_err_t send_profile_gear(const tucson_sim_state_t *state, uint8_t counter)
{
    uint8_t data[32] = {
        0, 0, 0, 0x00, 0x10, 0xFF, 0x07, 0x08, 0x00, 0x00, 0xFF,
        0x07, 0x00, 0x00, 0xFF, 0x01, 0xC4, 0x0A, 0x17, 0x00, 0x40,
        0xFF, 0x04, 0xFF,
    };
    if (state->gear == 4) {
        const uint8_t drive[] = {
            0, 0, 0, 0x00, 0x15, 0xFF, 0x07, 0x48, 0x55, 0x55, 0xFF,
            0x07, 0x32, 0x4D, 0xFF, 0x01, 0x88, 0x15, 0x22, 0x00, 0x40,
            0xFF, 0x00, 0xFF,
        };
        memcpy(data, drive, sizeof(drive));
        if (state->automatic) {
            if (state->speed_kph <= 30U) {
                data[8] = data[9] = 0x11;
            } else if (state->speed_kph <= 60U) {
                data[8] = data[9] = 0x22;
            } else if (state->speed_kph > 110U) {
                data[8] = 0x65;
                data[9] = 0x56;
            }
        }
    }
    data[2] = counter;
    data[4] = (uint8_t)(0x10U | alternate_gear_code(state->gear));
    if (state->experimental_rpm) {
        uint16_t rpm = (uint16_t)(state->rpm_raw * 4U);
        data[16] = (uint8_t)rpm;
        data[17] = (uint8_t)(rpm >> 8);
    }
    update_checksum(0x040, data, sizeof(data));
    return tucson_transmit_frame(0x040, data, sizeof(data), true, 0);
}

static void send_heartbeat_profile(uint32_t tick, const tucson_sim_state_t *state)
{
    static uint8_t counters[sizeof(tucson_heartbeat_templates) /
                            sizeof(tucson_heartbeat_templates[0])];
    static uint32_t dropped;
    const size_t count = sizeof(tucson_heartbeat_templates) /
                         sizeof(tucson_heartbeat_templates[0]);
    for (size_t i = 0; i < count; ++i) {
        const tucson_heartbeat_template_t *frame = &tucson_heartbeat_templates[i];
        if (tick % frame->period_ticks != i % frame->period_ticks) {
            continue;
        }
        uint8_t data[32] = {0};
        if (frame->protected_frame) {
            data[2] = counters[i]++;
            memcpy(data + 3, frame->data, frame->length - 3U);
            if (frame->id == 0x165) {
                data[3] = state->epb_byte3;
            }
            if (frame->id == 0x145 && state->experimental_outside &&
                state->outside_fd) {
                data[21] = state->outside_value;
            }
            update_checksum(frame->id, data, frame->length);
        } else {
            memcpy(data, frame->data, frame->length);
            if (frame->id == 0x434 && state->experimental_outside &&
                !state->outside_fd) {
                data[3] = state->outside_value;
            }
        }
        if (tucson_transmit_frame(frame->id, data, frame->length,
                                  frame->protected_frame, 0) != ESP_OK) {
            ++dropped;
        }
    }
    if (tick % 100U == 0U && dropped != 0U) {
        ESP_LOGW(TAG, "Heartbeat profile frames not queued: %lu",
                 (unsigned long)dropped);
        dropped = 0;
    }
}

static bool sweep_reserved_id(uint16_t id)
{
    if (id == 0x4D8) {
        return true;
    }
    for (size_t i = 0; i < sizeof(tucson_heartbeat_templates) /
                            sizeof(tucson_heartbeat_templates[0]); ++i) {
        if (tucson_heartbeat_templates[i].id == id) {
            return true;
        }
    }
    return can_services_node1_has_received_sweep_id(id);
}

static bool sweep_next_id(uint16_t previous, uint16_t *next)
{
    uint16_t id = previous + 1U;
    if (id > 0x39F && id < 0x490) {
        id = 0x490;
    }
    while (id <= 0x4FF) {
        if (!sweep_reserved_id(id)) {
            *next = id;
            return true;
        }
        ++id;
        if (id == 0x3A0) {
            id = 0x490;
        }
    }
    return false;
}

static bool sweep_due(TickType_t now, TickType_t deadline)
{
    return (int32_t)(now - deadline) >= 0;
}

static void publish_sweep_status(bool active, bool listening, bool held,
                                 unsigned pattern, uint16_t id, uint8_t stopped_reason)
{
    uint8_t state = active ? (listening ? 1U : (held ? 3U : 2U)) : stopped_reason;
    uint16_t shown_id = active && !listening ? id : 0xFFFFU;
    portENTER_CRITICAL(&s_sweep_status_mux);
    s_sweep_status[0] = state;
    s_sweep_status[1] = (uint8_t)pattern;
    s_sweep_status[2] = (uint8_t)shown_id;
    s_sweep_status[3] = (uint8_t)(shown_id >> 8);
    portEXIT_CRITICAL(&s_sweep_status_mux);
}

static void tucson_sweep_task(void *argument)
{
    (void)argument;
    static const uint8_t payloads[2][8] = {
        {0},
        {0x00, 0x00, 0x00, 0x40, 0x12, 0x0C, 0x00, 0x00},
    };
    bool active = false;
    bool listening = false;
    bool held = false;
    unsigned pattern = 0;
    uint16_t id = 0x37F;
    TickType_t next_frame = 0;
    TickType_t next_step = 0;
    uint8_t stopped_reason = 0;

    while (true) {
        sweep_command_t command;
        if (xQueueReceive(s_sweep_commands, &command, pdMS_TO_TICKS(20)) == pdTRUE) {
            TickType_t now = xTaskGetTickCount();
            if (command == SWEEP_START_ZERO || command == SWEEP_START_PATTERN) {
                active = true;
                listening = true;
                held = false;
                stopped_reason = 0;
                pattern = command == SWEEP_START_PATTERN ? 1U : 0U;
                id = 0x37F;
                next_step = now + pdMS_TO_TICKS(2000);
                ESP_LOGI(TAG, "Sweep listening for active CAN 1 IDs for 2 seconds");
            } else if (command == SWEEP_STOP) {
                active = false;
                stopped_reason = 0;
                ESP_LOGI(TAG, "Sweep stopped");
            } else if (command == SWEEP_HOLD) {
                if (active && !listening) {
                    held = true;
                    next_step = now + pdMS_TO_TICKS(2000);
                    ESP_LOGI(TAG, "Sweep holding ID 0x%03X", (unsigned)id);
                } else {
                    ESP_LOGW(TAG, "Sweep is not testing an ID");
                }
            } else if (command == SWEEP_RESUME) {
                if (active && !listening && held) {
                    held = false;
                    next_step = now + pdMS_TO_TICKS(2000);
                    ESP_LOGI(TAG, "Sweep resumed at ID 0x%03X", (unsigned)id);
                } else {
                    ESP_LOGW(TAG, "Sweep is not held");
                }
            } else if (!active) {
                ESP_LOGI(TAG, "Sweep is stopped");
            } else if (listening) {
                ESP_LOGI(TAG, "Sweep is listening for active CAN 1 IDs");
            } else {
                ESP_LOGI(TAG, "Sweep ID 0x%03X, payload %s%s", (unsigned)id,
                         pattern ? "pattern" : "zero", held ? ", held" : "");
            }
        }

        if (!active) {
            publish_sweep_status(active, listening, held, pattern, id, stopped_reason);
            continue;
        }
        TickType_t now = xTaskGetTickCount();
        if (listening) {
            if (!sweep_due(now, next_step)) {
                publish_sweep_status(active, listening, held, pattern, id, stopped_reason);
                continue;
            }
            listening = false;
            next_frame = now;
        }

        if (id == 0x37F || can_services_node1_has_received_sweep_id(id) ||
            (!held && sweep_due(now, next_step))) {
            if (id != 0x37F && can_services_node1_has_received_sweep_id(id)) {
                ESP_LOGW(TAG, "ID 0x%03X received from CAN 1; skipping it", (unsigned)id);
            }
            if (!sweep_next_id(id, &id)) {
                active = false;
                stopped_reason = 5;
                ESP_LOGI(TAG, "Sweep complete");
                publish_sweep_status(active, listening, held, pattern, id, stopped_reason);
                continue;
            }
            held = false;
            next_frame = now;
            next_step = now + pdMS_TO_TICKS(2000);
            ESP_LOGI(TAG, "Sweep testing ID 0x%03X, payload %s",
                     (unsigned)id, pattern ? "pattern" : "zero");
        } else if (held && sweep_due(now, next_step)) {
            next_step = now + pdMS_TO_TICKS(2000);
            ESP_LOGI(TAG, "Sweep holding ID 0x%03X, payload %s",
                     (unsigned)id, pattern ? "pattern" : "zero");
        }

        if (sweep_due(now, next_frame)) {
            uint8_t data[8];
            memcpy(data, payloads[pattern], sizeof(data));
            esp_err_t result = tucson_transmit_frame(id, data, sizeof(data), false, 0);
            if (result != ESP_OK) {
                active = false;
                stopped_reason = 4;
                ESP_LOGW(TAG, "Sweep stopped: ID 0x%03X not queued: %s",
                         (unsigned)id, esp_err_to_name(result));
            } else {
                next_frame = now + pdMS_TO_TICKS(200);
            }
        }
        publish_sweep_status(active, listening, held, pattern, id, stopped_reason);
    }
}

static esp_err_t tucson_diagnostics_control(const uint8_t *payload, size_t size,
                                             uint8_t *status)
{
    if (!payload || !status || size != 2 || payload[0] > 6 ||
        (payload[0] == 1 ? payload[1] > 2 : payload[1] != 0)) {
        return ESP_ERR_INVALID_ARG;
    }
    if (payload[0] == 1) {
        portENTER_CRITICAL(&s_sim_state_mux);
        s_sim_state.epb_byte3 = payload[1];
        portEXIT_CRITICAL(&s_sim_state_mux);
    } else if (payload[0] >= 2) {
        static const sweep_command_t commands[] = {
            SWEEP_START_ZERO, SWEEP_START_PATTERN, SWEEP_STOP, SWEEP_HOLD, SWEEP_RESUME,
        };
        sweep_command_t command = commands[payload[0] - 2U];
        if (!s_sweep_commands || xQueueSend(s_sweep_commands, &command, 0) != pdTRUE) {
            return ESP_ERR_INVALID_STATE;
        }
    }
    portENTER_CRITICAL(&s_sweep_status_mux);
    memcpy(status, s_sweep_status, sizeof(s_sweep_status));
    portEXIT_CRITICAL(&s_sweep_status_mux);
    portENTER_CRITICAL(&s_sim_state_mux);
    status[4] = s_sim_state.epb_byte3;
    portEXIT_CRITICAL(&s_sim_state_mux);
    return ESP_OK;
}

static void handle_serial_command(const char *line)
{
    if (strncmp(line, "epb ", 4) == 0 && line[4] >= '0' && line[4] <= '2' &&
        line[5] == '\0') {
        uint8_t value = (uint8_t)(line[4] - '0');
        portENTER_CRITICAL(&s_sim_state_mux);
        s_sim_state.epb_byte3 = value;
        portEXIT_CRITICAL(&s_sim_state_mux);
        ESP_LOGI(TAG, "EPB B3 set to 0x%02X (heartbeat profile only)", (unsigned)value);
        return;
    }

    sweep_command_t command;
    if (strcmp(line, "sweep start zero") == 0) {
        command = SWEEP_START_ZERO;
    } else if (strcmp(line, "sweep start pattern") == 0) {
        command = SWEEP_START_PATTERN;
    } else if (strcmp(line, "sweep stop") == 0) {
        command = SWEEP_STOP;
    } else if (strcmp(line, "sweep hold") == 0) {
        command = SWEEP_HOLD;
    } else if (strcmp(line, "sweep resume") == 0) {
        command = SWEEP_RESUME;
    } else if (strcmp(line, "sweep status") == 0) {
        command = SWEEP_STATUS;
    } else {
        ESP_LOGW(TAG, "Commands: epb 0|1|2; sweep start zero|pattern; "
                 "sweep hold|resume|status|stop");
        return;
    }
    if (xQueueSend(s_sweep_commands, &command, 0) != pdTRUE) {
        ESP_LOGE(TAG, "Sweep command queue full; command not accepted");
    }
}

static void tucson_serial_task(void *argument)
{
    (void)argument;
#if defined(CONFIG_ESP_CONSOLE_UART)
    const uart_port_t port = CONFIG_ESP_CONSOLE_UART_NUM;
    if (!uart_is_driver_installed(port)) {
        esp_err_t result = uart_driver_install(port, 256, 0, 0, NULL, 0);
        if (result != ESP_OK) {
            ESP_LOGE(TAG, "Serial commands unavailable: %s", esp_err_to_name(result));
            vTaskDelete(NULL);
            return;
        }
    }
    ESP_LOGI(TAG, "Bench commands on UART%d: epb 0|1|2; sweep start zero|pattern; "
             "sweep hold|resume|status|stop", (int)port);
    char line[64];
    size_t length = 0;
    bool overflow = false;
    while (true) {
        uint8_t bytes[64];
        int count = uart_read_bytes(port, bytes, sizeof(bytes), pdMS_TO_TICKS(100));
        if (count < 0) {
            ESP_LOGE(TAG, "Serial read failed; bench commands disabled");
            vTaskDelete(NULL);
            return;
        }
        for (int i = 0; i < count; ++i) {
            char ch = (char)bytes[i];
            if (ch == '\r' || ch == '\n') {
                if (overflow) {
                    ESP_LOGW(TAG, "Serial command too long");
                } else if (length != 0) {
                    line[length] = '\0';
                    handle_serial_command(line);
                }
                length = 0;
                overflow = false;
            } else if ((ch == '\b' || ch == 127) && !overflow && length != 0) {
                --length;
            } else if (ch >= ' ' && ch <= '~' && !overflow) {
                if (length < sizeof(line) - 1U) {
                    line[length++] = ch;
                } else {
                    overflow = true;
                }
            }
        }
    }
#else
    ESP_LOGE(TAG, "Serial commands require the primary console to use UART");
    vTaskDelete(NULL);
#endif
}

static esp_err_t send_esp_status(const tucson_sim_state_t *state)
{
    uint8_t data[32] = {0};
    update_common_fields(data, state->cycle);
    set_little_endian(data, 42, 3, 0);
    set_little_endian(data, 128, 10, 0);
    set_little_endian(data, 148, 1, 0);
    update_checksum(0x060, data, sizeof(data));
    return tucson_transmit(0x060, data, sizeof(data));
}

static esp_err_t send_scc_control(const tucson_sim_state_t *state)
{
    uint8_t data[32] = {0};
    update_common_fields(data, state->cycle);
    set_little_endian(data, 24, 11, 80);
    set_little_endian(data, 35, 9, 164);
    set_little_endian(data, 64, 2, 0);
    set_little_endian(data, 66, 1, 1);
    set_little_endian(data, 68, 3, 1);
    set_little_endian(data, 88, 3, 2);
    data[12] = (uint8_t)state->speed_kph;
    set_little_endian(data, 108, 3, 0);
    set_little_endian(data, 128, 11, 1023);
    set_little_endian(data, 176, 3, 0);
    update_checksum(0x1A0, data, sizeof(data));
    return tucson_transmit(0x1A0, data, sizeof(data));
}

static esp_err_t send_blinkers(const tucson_sim_state_t *state)
{
    uint8_t stalk_data[8] = {0};
    uint8_t lamps_data[8] = {0};

    stalk_data[1] = (uint8_t)(state->cycle & 0x0F);
    if (state->left_blinker) {
        stalk_data[3] |= 0x40;
        lamps_data[2] |= 0x10;
        lamps_data[7] |= 0x08;
    }
    if (state->right_blinker) {
        stalk_data[4] |= 0x01;
        lamps_data[2] |= 0x40;
        lamps_data[7] |= 0x20;
    }

    esp_err_t result = tucson_transmit(0x3C1, stalk_data, sizeof(stalk_data));
    esp_err_t lamps_result = tucson_transmit(
        0x413, lamps_data, sizeof(lamps_data));
    return result == ESP_OK ? lamps_result : result;
}

static esp_err_t send_doors(const tucson_sim_state_t *state)
{
    uint8_t data[8] = {0};
    data[1] = (uint8_t)(state->cycle & 0x0F);
    if (state->driver_door_open) {
        data[3] |= 0x01;
    }
    if (state->driver_belt_latched) {
        data[5] |= 0x04;
    }
    return tucson_transmit(0x411, data, sizeof(data));
}

static esp_err_t send_drive_mode(const tucson_sim_state_t *state)
{
    uint8_t data[8] = {0};
    set_little_endian(data, 0, 16, 61611U);
    set_little_endian(data, 28, 3, 1);
    (void)state;
    return tucson_transmit(0x478, data, sizeof(data));
}

static esp_err_t send_cluster_info(const tucson_sim_state_t *state)
{
    uint8_t data[8] = {0};
    set_little_endian(data, 0, 1, 0);
    (void)state;
    return tucson_transmit(0x4D8, data, sizeof(data));
}

static void advance_simulation(tucson_sim_state_t *state, uint32_t tick)
{
    uint32_t speed_phase = tick % 1200;
    state->speed_kph = speed_phase <= 600 ? speed_phase / 10U
                                          : (1200U - speed_phase) / 10U;
    uint32_t steering_degrees = (tick % 360) < 180
                                    ? (tick % 180) / 6U
                                    : (180U - (tick % 180)) / 6U;
    state->steering_tenths_degrees = (int16_t)(steering_degrees * 10U);
    state->accelerator = (uint8_t)(30U + state->speed_kph);
    state->gear = state->speed_kph == 0 ? 1 : 4;
    state->cycle = (uint8_t)(state->cycle + 1U);
    state->left_blinker = (tick / 70U) % 4U == 1U && (tick % 70U) < 50U;
    state->right_blinker = (tick / 70U) % 4U == 3U && (tick % 70U) < 50U;
    state->driver_door_open = state->speed_kph == 0 && (tick % 600U) < 80U;
    state->driver_belt_latched = state->speed_kph != 0 || (tick % 600U) >= 40U;
}

static void advance_profile_demo(tucson_sim_state_t *state, uint32_t tick)
{
    uint32_t phase = tick % 1500U;
    uint32_t ramp = 0;
    if (phase >= 300U) {
        uint32_t drive_phase = phase - 300U;
        ramp = drive_phase <= 600U ? drive_phase : 1200U - drive_phase;
    }
    state->speed_kph = ramp * 140U / 600U;
    state->gear = phase < 300U ? 1U : 4U;
    state->rpm_raw = 800U + ramp * 3700U / 600U;
    state->coolant_raw = 130U;
    state->coolant_direct = false;
    state->experimental_rpm = true;
    state->experimental_coolant = true;
    state->steering_tenths_degrees = 0;
    state->accelerator = (uint8_t)(ramp * 100U / 600U);
    state->left_blinker = false;
    state->right_blinker = false;
    state->driver_door_open = false;
    state->driver_belt_latched = true;
    state->cycle = (uint8_t)(state->cycle + 1U);
}

static esp_err_t tucson_apply_control(const uint8_t *payload, size_t payload_size)
{
    if (!payload ||
        (payload_size != TUCSON_CONTROL_PAYLOAD_SIZE &&
         payload_size != TUCSON_CONTROL_EXTENDED_PAYLOAD_SIZE &&
         payload_size != TUCSON_CONTROL_GEAR_PAYLOAD_SIZE &&
         payload_size != TUCSON_CONTROL_RPM_PAYLOAD_SIZE &&
         payload_size != TUCSON_CONTROL_HEARTBEAT_PAYLOAD_SIZE &&
         payload_size != TUCSON_CONTROL_OUTSIDE_PAYLOAD_SIZE &&
         payload_size != TUCSON_CONTROL_OUTSIDE_FD_PAYLOAD_SIZE &&
         payload_size != TUCSON_CONTROL_COOLANT_FD_PAYLOAD_SIZE) ||
        payload[0] > 1 || payload[5] > 100 || payload[6] > 7 ||
        (payload[7] & 0xF0U) != 0 ||
        (payload_size >= TUCSON_CONTROL_EXTENDED_PAYLOAD_SIZE && payload[8] > 1) ||
        (payload_size >= TUCSON_CONTROL_GEAR_PAYLOAD_SIZE &&
         (payload[10] > GEAR_FRAME_ALT_2 ||
          (payload[10] != GEAR_FRAMES_DEFAULT &&
           (payload[6] < 1 || payload[6] > 4)))) ||
        (payload_size >= TUCSON_CONTROL_RPM_PAYLOAD_SIZE && payload[11] > 1) ||
        (payload_size >= TUCSON_CONTROL_HEARTBEAT_PAYLOAD_SIZE && payload[15] > 1) ||
        (payload_size == TUCSON_CONTROL_OUTSIDE_PAYLOAD_SIZE &&
         (payload[15] != 1 || payload[16] != 1 || payload[17] > 100)) ||
        (payload_size == TUCSON_CONTROL_OUTSIDE_FD_PAYLOAD_SIZE &&
         (payload[15] != 1 || payload[16] != 1 || payload[18] != 1)) ||
        (payload_size == TUCSON_CONTROL_COOLANT_FD_PAYLOAD_SIZE &&
         (payload[15] != 1 || payload[16] > 1 || payload[18] != 1 ||
          payload[8] != 1 || payload[19] < 216 || payload[19] > 250))) {
        return ESP_ERR_INVALID_ARG;
    }

    uint16_t speed_kph = (uint16_t)payload[1] | ((uint16_t)payload[2] << 8);
    uint16_t steering_bits = (uint16_t)payload[3] | ((uint16_t)payload[4] << 8);
    int16_t steering_tenths_degrees = (int16_t)steering_bits;
    if (speed_kph > 255 || steering_tenths_degrees < -5400 ||
        steering_tenths_degrees > 5400) {
        return ESP_ERR_INVALID_ARG;
    }

    uint32_t rpm_raw = payload_size >= TUCSON_CONTROL_RPM_PAYLOAD_SIZE
                           ? (uint32_t)payload[12] |
                                 ((uint32_t)payload[13] << 8) |
                                 ((uint32_t)payload[14] << 16)
                           : 0U;
    bool heartbeat_profile = payload_size >= TUCSON_CONTROL_HEARTBEAT_PAYLOAD_SIZE &&
                             payload[15] != 0;
    if (heartbeat_profile &&
        ((payload[11] != 0 && rpm_raw > 16383U) ||
         (payload[8] != 0 && payload[9] < 40U))) {
        return ESP_ERR_INVALID_ARG;
    }

    portENTER_CRITICAL(&s_sim_state_mux);
    s_sim_state.automatic = payload[0] != 0;
    s_sim_state.experimental_coolant =
        payload_size >= TUCSON_CONTROL_EXTENDED_PAYLOAD_SIZE && payload[8] != 0;
    s_sim_state.gear_frames = payload_size >= TUCSON_CONTROL_GEAR_PAYLOAD_SIZE
                                  ? (tucson_gear_frames_t)payload[10]
                                  : GEAR_FRAMES_DEFAULT;
    s_sim_state.experimental_rpm =
        payload_size >= TUCSON_CONTROL_RPM_PAYLOAD_SIZE && payload[11] != 0;
    s_sim_state.heartbeat_profile = heartbeat_profile;
    s_sim_state.experimental_outside =
        payload_size == TUCSON_CONTROL_OUTSIDE_PAYLOAD_SIZE ||
        payload_size == TUCSON_CONTROL_OUTSIDE_FD_PAYLOAD_SIZE ||
        (payload_size == TUCSON_CONTROL_COOLANT_FD_PAYLOAD_SIZE && payload[16] != 0);
    s_sim_state.outside_fd = payload_size >= TUCSON_CONTROL_OUTSIDE_FD_PAYLOAD_SIZE;
    if (s_sim_state.experimental_outside) {
        s_sim_state.outside_value = payload[17];
    }
    if (s_sim_state.experimental_rpm) {
        s_sim_state.rpm_raw = rpm_raw;
    }
    if (s_sim_state.experimental_coolant) {
        s_sim_state.coolant_raw = payload[9];
    }
    s_sim_state.coolant_direct = payload_size == TUCSON_CONTROL_COOLANT_FD_PAYLOAD_SIZE;
    if (s_sim_state.coolant_direct) {
        s_sim_state.coolant_celsius = payload[19];
    }
    if (!s_sim_state.automatic) {
        s_sim_state.speed_kph = speed_kph;
        s_sim_state.steering_tenths_degrees = steering_tenths_degrees;
        s_sim_state.accelerator = payload[5];
        s_sim_state.gear = payload[6];
        s_sim_state.left_blinker = (payload[7] & 0x01U) != 0;
        s_sim_state.right_blinker = (payload[7] & 0x02U) != 0;
        s_sim_state.driver_door_open = (payload[7] & 0x04U) != 0;
        s_sim_state.driver_belt_latched = (payload[7] & 0x08U) != 0;
    }
    portEXIT_CRITICAL(&s_sim_state_mux);

    ESP_LOGI(TAG, "Remote simulator controls %s",
             payload[0] ? "returned to automatic mode" : "updated");
    return ESP_OK;
}

static void tucson_simulation_task(void *argument)
{
    (void)argument;
    uint32_t tick = 0;
    uint8_t engine_counter = 0;
    uint8_t profile_gear_counter = 0;
    uint32_t demo_tick = 0;
    bool demo_active = false;

    vTaskDelay(pdMS_TO_TICKS(1000));
    ESP_LOGI(TAG, "Hyundai Tucson R130 CAN-FD simulation started");
    TickType_t last_wake = xTaskGetTickCount();

    while (true) {
        tucson_sim_state_t state;
        portENTER_CRITICAL(&s_sim_state_mux);
        if (s_sim_state.automatic && s_sim_state.heartbeat_profile) {
            if (!demo_active) {
                demo_tick = 0;
            }
            demo_active = true;
            advance_profile_demo(&s_sim_state, demo_tick++);
        } else if (s_sim_state.automatic) {
            demo_active = false;
            advance_simulation(&s_sim_state, tick);
        } else {
            demo_active = false;
            s_sim_state.cycle = (uint8_t)(s_sim_state.cycle + 1U);
        }
        state = s_sim_state;
        portEXIT_CRITICAL(&s_sim_state_mux);
        s_transmit_profile = state.heartbeat_profile;

        esp_err_t wheel_result = send_wheel_speeds(&state);
        esp_err_t steering_result = send_steering(&state);
        esp_err_t accelerator_result = ESP_OK;
        esp_err_t gear_result = ESP_OK;
        if (state.gear_frames == GEAR_FRAMES_DEFAULT ||
            state.gear_frames == GEAR_FRAME_ACCELERATOR) {
            accelerator_result = send_accelerator(&state);
        }
        if (state.gear_frames == GEAR_FRAMES_DEFAULT ||
            state.gear_frames == GEAR_FRAME_SHIFTER) {
            gear_result = send_gear_shifter(&state);
        } else if (state.gear_frames >= GEAR_FRAME_ALT &&
                   !(state.heartbeat_profile && state.gear_frames == GEAR_FRAME_ALT)) {
            gear_result = send_alternate_gear(&state);
        }
        if (state.gear_frames != GEAR_FRAMES_DEFAULT &&
            (accelerator_result != ESP_OK || gear_result != ESP_OK) &&
            tick % 100U == 0U) {
            ESP_LOGW(TAG, "Gear test frame not queued (accelerator: %s, gear: %s)",
                     esp_err_to_name(accelerator_result), esp_err_to_name(gear_result));
        }
        esp_err_t coolant_result = state.experimental_coolant && !state.heartbeat_profile
                                       ? send_experimental_coolant(&state)
                                       : ESP_OK;
        esp_err_t rpm_result = state.experimental_rpm && !state.heartbeat_profile
                                   ? send_experimental_rpm(&state)
                                   : ESP_OK;
        if (state.heartbeat_profile) {
            esp_err_t engine_result = send_profile_engine(&state, engine_counter++);
            if (engine_result != ESP_OK && tick % 100U == 0U) {
                ESP_LOGW(TAG, "Profile engine frame not queued: %s",
                         esp_err_to_name(engine_result));
            }
            esp_err_t profile_gear_result = send_profile_gear(&state, profile_gear_counter++);
            if (profile_gear_result != ESP_OK && tick % 100U == 0U) {
                ESP_LOGW(TAG, "Profile gear frame not queued: %s",
                         esp_err_to_name(profile_gear_result));
            }
            send_heartbeat_profile(tick, &state);
        }
        if ((coolant_result != ESP_OK || rpm_result != ESP_OK) && tick % 100U == 0U) {
            ESP_LOGW(TAG, "Experimental frame not queued (coolant: %s, RPM: %s)",
                     esp_err_to_name(coolant_result), esp_err_to_name(rpm_result));
        }
        if (wheel_result != ESP_OK || steering_result != ESP_OK ||
            accelerator_result != ESP_OK || gear_result != ESP_OK ||
            coolant_result != ESP_OK || rpm_result != ESP_OK) {
            ESP_LOGD(TAG, "One or more fast simulation frames were not queued");
            if (state.heartbeat_profile && tick % 100U == 0U) {
                ESP_LOGW(TAG, "One or more profile control frames were not queued");
            }
        }

        if (!state.heartbeat_profile && tick % 2U == 0U) {
            state.cycle = (uint8_t)(tick / 2U + 1U);
            send_esp_status(&state);
            send_scc_control(&state);
        }
        if (tick % 5U == 0U) {
            state.cycle = (uint8_t)(tick + 1U);
            send_blinkers(&state);
            send_doors(&state);
            send_drive_mode(&state);
        }
        if (tick % 100U == 0U) {
            send_cluster_info(&state);
        }

        ++tick;
        vTaskDelayUntil(&last_wake, pdMS_TO_TICKS(TUCSON_SIM_PERIOD_MS));
    }
}

void app_main(void)
{
    vTaskDelay(pdMS_TO_TICKS(1000));
    ESP_ERROR_CHECK(nvs_flash_init());
    esp_log_level_set("esp_twai", ESP_LOG_WARN);
    tcp_service_set_simulator_control_handler(tucson_apply_control);
    ESP_ERROR_CHECK(app_setup_init(WIFI_SSID, WIFI_PASS, &can_config));
    ESP_ERROR_CHECK(can_services_reconfigure_node(
        1, 500000, 2000000, false));

    BaseType_t created = xTaskCreate(
        tucson_simulation_task,
        "tucson_sim",
        4096,
        NULL,
        3,
        NULL);
    ESP_ERROR_CHECK(created == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);

    s_sweep_commands = xQueueCreate(8, sizeof(sweep_command_t));
    if (s_sweep_commands == NULL) {
        ESP_LOGE(TAG, "Bench serial controls unavailable: command queue allocation failed");
        return;
    }
    if (xTaskCreate(tucson_sweep_task, "tucson_sweep", 3072, NULL, 2, NULL) != pdPASS) {
        ESP_LOGE(TAG, "Bench serial controls unavailable: sweep task creation failed");
        vQueueDelete(s_sweep_commands);
        s_sweep_commands = NULL;
        return;
    }
    tcp_service_set_simulator_diagnostics_handler(tucson_diagnostics_control);
    if (xTaskCreate(tucson_serial_task, "tucson_serial", 3072, NULL, 2, NULL) != pdPASS) {
        ESP_LOGE(TAG, "Bench serial controls unavailable: serial task creation failed");
    }
}

#endif
