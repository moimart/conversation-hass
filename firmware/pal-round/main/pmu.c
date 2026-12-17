// AXP2101 power management: battery level, charging, VBUS and the PWR key.
// The PMU's IRQ line isn't wired to the ESP32, so a small task polls the
// latched IRQ status for short/long key presses.
#include "app.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "esp_heap_caps.h"
#include "bsp/esp-bsp.h"
#include "driver/i2c_master.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#ifndef PAL_BOARD_185B
static const char *TAG = "pmu";
static i2c_master_dev_handle_t s_dev;
static bool s_ok;

#define REG_STATUS1 0x00
#define REG_STATUS2 0x01
#define REG_PWROFF 0x10
#define REG_ADC_CTRL 0x30
#define REG_INTEN1 0x40
#define REG_INTSTS1 0x48
#define REG_BAT_PCT 0xA4
#define IRQ2_PKEY_LONG (1 << 2)   // bit 10
#define IRQ2_PKEY_SHORT (1 << 3)  // bit 11

static esp_err_t rd(uint8_t reg, uint8_t *v)
{
    return i2c_master_transmit_receive(s_dev, &reg, 1, v, 1, 100);
}

static esp_err_t wr(uint8_t reg, uint8_t v)
{
    uint8_t b[2] = {reg, v};
    return i2c_master_transmit(s_dev, b, 2, 100);
}

static void pmu_task(void *arg)
{
    while (true) {
        uint8_t st = 0;
        if (rd(REG_INTSTS1 + 1, &st) == ESP_OK && st) {
            wr(REG_INTSTS1 + 1, st);  // write-1-to-clear
            if (st & IRQ2_PKEY_SHORT) app_post(EV_PWR_SHORT);
            if (st & IRQ2_PKEY_LONG) app_post(EV_PWR_LONG);
        }
        vTaskDelay(pdMS_TO_TICKS(60));   // fast enough to see both presses of a double press
    }
}

void pmu_init(void)
{
    i2c_master_bus_handle_t bus = bsp_i2c_get_handle();
    i2c_device_config_t cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7, .device_address = 0x34, .scl_speed_hz = 400000,
    };
    if (i2c_master_bus_add_device(bus, &cfg, &s_dev) != ESP_OK) {
        ESP_LOGE(TAG, "no AXP2101");
        return;
    }
    uint8_t v;
    if (rd(REG_STATUS1, &v) != ESP_OK) {
        ESP_LOGE(TAG, "AXP2101 not responding");
        return;
    }
    s_ok = true;
    // ADCs: battery voltage, VBUS, system voltage, temperature (fuel gauge input)
    if (rd(REG_ADC_CTRL, &v) == ESP_OK) wr(REG_ADC_CTRL, v | 0x1D);
    // only the key IRQs; clear anything latched
    wr(REG_INTEN1, 0x00);
    wr(REG_INTEN1 + 1, IRQ2_PKEY_LONG | IRQ2_PKEY_SHORT);
    wr(REG_INTEN1 + 2, 0x00);
    for (int i = 0; i < 3; i++) wr(REG_INTSTS1 + i, 0xFF);
    ESP_LOGI(TAG, "battery %d%% charging=%d vbus=%d", pmu_battery_pct(), pmu_charging(), pmu_vbus());
    xTaskCreateWithCaps(pmu_task, "pmu", 3072, NULL, 3, NULL, MALLOC_CAP_SPIRAM);
}

int pmu_battery_pct(void)
{
    uint8_t s1, pct;
    if (!s_ok || rd(REG_STATUS1, &s1) != ESP_OK || !(s1 & (1 << 3))) return -1;
    return rd(REG_BAT_PCT, &pct) == ESP_OK ? (pct > 100 ? 100 : pct) : -1;
}

int pmu_battery_mv(void)
{
    uint8_t hi, lo;
    if (!s_ok || rd(0x34, &hi) != ESP_OK || rd(0x35, &lo) != ESP_OK) return -1;
    return ((hi & 0x3F) << 8) | lo;
}

bool pmu_charging(void)
{
    uint8_t s2;
    return s_ok && rd(REG_STATUS2, &s2) == ESP_OK && ((s2 >> 5) & 0x3) == 0x1;
}

bool pmu_vbus(void)
{
    uint8_t s1, s2;
    return s_ok && rd(REG_STATUS1, &s1) == ESP_OK && (s1 & (1 << 5)) && rd(REG_STATUS2, &s2) == ESP_OK &&
           !(s2 & (1 << 3));
}

void pmu_power_off(void)
{
    uint8_t v;
    if (s_ok && rd(REG_PWROFF, &v) == ESP_OK) {
        ESP_LOGW(TAG, "power off");
        wr(REG_PWROFF, v | 0x01);
    }
}

#else  // PAL_BOARD_185B ----------------------------------------------------------------------

// The 1.85B has no PMU: a BQ27220 fuel gauge reports the battery, and the PWR
// button is wired to the power circuit (hold it to switch off), so there are
// no key events and no software power-off.
static const char *TAG = "gauge";
static i2c_master_dev_handle_t s_dev;
static bool s_ok;

#define BQ_VOLTAGE 0x08      // mV
#define BQ_CURRENT 0x0C      // mA, signed: > 0 = charging
#define BQ_FLAGS 0x0A        // BatteryStatus
#define BQ_SOC 0x2C          // %

static esp_err_t rd16(uint8_t reg, uint16_t *v)
{
    uint8_t b[2];
    esp_err_t err = i2c_master_transmit_receive(s_dev, &reg, 1, b, 2, 100);
    if (err == ESP_OK) *v = (uint16_t)(b[0] | b[1] << 8);
    return err;
}

void pmu_init(void)
{
    i2c_device_config_t cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7, .device_address = 0x55, .scl_speed_hz = 400000,
    };
    if (i2c_master_bus_add_device(bsp_i2c_get_handle(), &cfg, &s_dev) != ESP_OK) {
        ESP_LOGE(TAG, "no BQ27220");
        return;
    }
    uint16_t mv;
    if (rd16(BQ_VOLTAGE, &mv) != ESP_OK) {
        ESP_LOGE(TAG, "BQ27220 not responding");
        return;
    }
    s_ok = true;
    ESP_LOGI(TAG, "battery %d%% (%u mV) charging=%d", pmu_battery_pct(), mv, pmu_charging());
}

int pmu_battery_pct(void)
{
    uint16_t mv, soc;
    // No cell (USB only): the gauge reads a few hundred mV at most.
    if (!s_ok || rd16(BQ_VOLTAGE, &mv) != ESP_OK || mv < 2500) return -1;
    return rd16(BQ_SOC, &soc) == ESP_OK ? (soc > 100 ? 100 : soc) : -1;
}

int pmu_battery_mv(void)
{
    uint16_t mv;
    return s_ok && rd16(BQ_VOLTAGE, &mv) == ESP_OK ? mv : -1;
}

bool pmu_charging(void)
{
    uint16_t cur;
    return pmu_battery_pct() >= 0 && rd16(BQ_CURRENT, &cur) == ESP_OK && (int16_t)cur > 5;
}

bool pmu_vbus(void)
{
    // No VBUS sense on this board. On USB the board runs from VBUS (diode-ORed),
    // so the cell is charging or idle (full); on battery it carries the whole load.
    uint16_t cur;
    return pmu_battery_pct() >= 0 && rd16(BQ_CURRENT, &cur) == ESP_OK && (int16_t)cur > -15;
}

void pmu_power_off(void) {}

#endif
