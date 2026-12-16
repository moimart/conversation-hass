cmake_minimum_required(VERSION 3.16)
# Which board (build.sh passes it): 175c = ESP32-S3-Touch-AMOLED-1.75C (default),
# 185b = ESP32-S3-Touch-LCD-1.85B. Only that board's BSP component is built.
# (An environment variable, not a cache one: component CMakeLists are also read
# in script mode, where only the environment is visible.)
if("$ENV{PAL_BOARD}" STREQUAL "185b")
    set(EXCLUDE_COMPONENTS esp32_s3_touch_amoled_1_75c)
else()
    set(EXCLUDE_COMPONENTS esp32_s3_touch_lcd_1_85b)
endif()
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(pal-round)
