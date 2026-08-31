#include "ayb_fs.h"

#include "driver/sdmmc_host.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_vfs_fat.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "sd_pwr_ctrl.h"
#include "sd_pwr_ctrl_by_on_chip_ldo.h"
#include "sdmmc_cmd.h"
#include "wear_levelling.h"

static const char TAG[] = "ayb_fs";

// Bounce buffer for SDMMC transfers from buffers that are not DMA-aligned.
// It must come from the heap: the driver recovers its length by calling
// heap_caps_get_allocated_size() on the pointer, which only resolves for heap
// blocks.  ESP-IDF 6 honours host.dma_aligned_buffer (5.5 ignored it), so a
// static array here trips an assert on the first sector read.
#define SD_DMA_BUF_SIZE (512 * 4)

static sd_pwr_ctrl_handle_t pwr_ctrl = NULL;
static uint8_t*             dma_buf = NULL;
static bool                 sd_mounted = false;

esp_err_t ayb_fs_mount_sd(void) {
    if (sd_mounted) return ESP_OK;

    sd_pwr_ctrl_ldo_config_t ldo_config = {.ldo_chan_id = 4};
    esp_err_t                res = sd_pwr_ctrl_new_on_chip_ldo(&ldo_config, &pwr_ctrl);
    if (res != ESP_OK) {
        ESP_LOGE(TAG, "SD LDO power control: %s", esp_err_to_name(res));
        return res;
    }

    // Power cycle so a card left in SDMMC mode by a previous session re-enumerates.
    sd_pwr_ctrl_set_io_voltage(pwr_ctrl, 0);
    vTaskDelay(pdMS_TO_TICKS(150));
    sd_pwr_ctrl_set_io_voltage(pwr_ctrl, 3300);
    vTaskDelay(pdMS_TO_TICKS(150));

    if (!dma_buf) {
        dma_buf = heap_caps_aligned_alloc(64, SD_DMA_BUF_SIZE,
                                          MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL);
        if (!dma_buf) {
            ESP_LOGE(TAG, "no memory for the %d byte SDMMC bounce buffer", SD_DMA_BUF_SIZE);
            return ESP_ERR_NO_MEM;
        }
    }

    sdmmc_host_t host = SDMMC_HOST_DEFAULT();
    host.slot = SDMMC_HOST_SLOT_0;
    host.max_freq_khz = SDMMC_FREQ_HIGHSPEED;
    host.pwr_ctrl_handle = pwr_ctrl;
    host.dma_aligned_buffer = dma_buf;

    sdmmc_slot_config_t slot = SDMMC_SLOT_CONFIG_DEFAULT();
    slot.clk = GPIO_NUM_43;
    slot.cmd = GPIO_NUM_44;
    slot.d0 = GPIO_NUM_39;
    slot.d1 = GPIO_NUM_40;
    slot.d2 = GPIO_NUM_41;
    slot.d3 = GPIO_NUM_42;
    slot.width = 4;
    slot.flags |= SDMMC_SLOT_FLAG_INTERNAL_PULLUP;

    const esp_vfs_fat_sdmmc_mount_config_t cfg = {
        .format_if_mount_failed = false,
        .max_files = 5,
        .allocation_unit_size = 16 * 1024,
    };
    sdmmc_card_t* card = NULL;
    res = esp_vfs_fat_sdmmc_mount("/sd", &host, &slot, &cfg, &card);
    if (res != ESP_OK) {
        ESP_LOGW(TAG, "mount /sd failed: %s", esp_err_to_name(res));
        return res;
    }
    sd_mounted = true;
    ESP_LOGI(TAG, "/sd mounted");
    return ESP_OK;
}

esp_err_t ayb_fs_mount_int(void) {
    static wl_handle_t wl = WL_INVALID_HANDLE;
    if (wl != WL_INVALID_HANDLE) return ESP_OK;

    const esp_vfs_fat_mount_config_t cfg = {
        .format_if_mount_failed = false,
        .max_files = 5,
        .allocation_unit_size = CONFIG_WL_SECTOR_SIZE,
    };
    esp_err_t res = esp_vfs_fat_spiflash_mount_rw_wl("/int", "locfd", &cfg, &wl);
    if (res != ESP_OK) {
        ESP_LOGW(TAG, "mount /int failed: %s", esp_err_to_name(res));
        return res;
    }
    ESP_LOGI(TAG, "/int mounted");
    return ESP_OK;
}
