#ifndef TCP_SERVICE_H
#define TCP_SERVICE_H

#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"
#include "freertos/ringbuf.h"
#include "twai_manager.h"

typedef esp_err_t (*tcp_simulator_control_handler_t)(const uint8_t *payload,
                                                     size_t payload_size);
typedef esp_err_t (*tcp_simulator_diagnostics_handler_t)(const uint8_t *payload,
                                                          size_t payload_size,
                                                          uint8_t *status);

typedef struct {
    uint16_t tx_port;
    uint16_t rx_port;
    RingbufHandle_t ringbuf;
    twai_mgr_inst_t *node1;
    twai_mgr_inst_t *node2;
    bool use_fd_frames;
    volatile uint32_t *tx_frames_node1;
    volatile uint32_t *tx_frames_node2;
    volatile uint32_t *ringbuf_out;
} tcp_service_config_t;

void tcp_service_set_simulator_control_handler(
    tcp_simulator_control_handler_t handler);
void tcp_service_set_simulator_diagnostics_handler(
    tcp_simulator_diagnostics_handler_t handler);
esp_err_t tcp_service_start(const tcp_service_config_t *config);

#endif