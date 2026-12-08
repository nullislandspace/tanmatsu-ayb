#include "ayb_fs.h"

#include "bsp/storage.h"
#include "esp_log.h"

static const char TAG[] = "ayb_fs";

// Mounting goes through the BSP rather than a private SDMMC setup.  Since BSP
// 2.0 bsp_device_initialize() already owns the SD card LDO power control
// (channel 4) and the card reset, a private sd_pwr_ctrl_new_on_chip_ldo() fails
// with the channel already acquired and the card never mounts.  This is also
// what the launcher does.
static bool sd_mounted  = false;
static bool int_mounted = false;

esp_err_t ayb_fs_mount_sd(void) {
    if (sd_mounted) return ESP_OK;

    esp_err_t res = bsp_storage_mount_advanced(BSP_STORAGE_TYPE_SDCARD, "/sd", 5, false);
    if (res != ESP_OK) {
        ESP_LOGW(TAG, "mount /sd failed: %s", esp_err_to_name(res));
        return res;
    }
    sd_mounted = true;
    ESP_LOGI(TAG, "/sd mounted");
    return ESP_OK;
}

esp_err_t ayb_fs_mount_int(void) {
    if (int_mounted) return ESP_OK;

    esp_err_t res = bsp_storage_mount_advanced(BSP_STORAGE_TYPE_INTERNAL, "/int", 5, false);
    if (res != ESP_OK) {
        ESP_LOGW(TAG, "mount /int failed: %s", esp_err_to_name(res));
        return res;
    }
    int_mounted = true;
    ESP_LOGI(TAG, "/int mounted");
    return ESP_OK;
}
