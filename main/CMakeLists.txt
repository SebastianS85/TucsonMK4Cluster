set(CAN_APP_MAIN_SOURCE "main_tucson.c" CACHE STRING
    "Application entry point (main.c or main_tucson.c)")

if(NOT CAN_APP_MAIN_SOURCE)
    set(CAN_APP_MAIN_SOURCE "main_tucson.c")
endif()

if(CAN_APP_MAIN_SOURCE STREQUAL "main_tucson.c")
    set(CAN_APP_SOURCE "main_.c")
elseif(CAN_APP_MAIN_SOURCE STREQUAL "main.c")
    set(CAN_APP_SOURCE "main_org.c")
else()
    message(FATAL_ERROR
        "CAN_APP_MAIN_SOURCE must be main.c or main_tucson.c, got '${CAN_APP_MAIN_SOURCE}'")
endif()

idf_component_register(SRCS "${CAN_APP_SOURCE}"
                    INCLUDE_DIRS "."
                    REQUIRES app_setup can_services c_oled nvs_flash tcp_service esp_driver_uart)

if(CAN_APP_MAIN_SOURCE STREQUAL "main_tucson.c")
    target_compile_definitions(${COMPONENT_LIB} PRIVATE TUCSON_SIMULATOR_MAIN)
endif()
