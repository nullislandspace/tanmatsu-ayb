// Filesystem mounts.  Nothing under /sd or /int can be opened until these run.
#pragma once

#include "esp_err.h"

// Mount the SD card at /sd through the BSP storage layer.  This is where `make install` puts
// the app and its resource.
esp_err_t ayb_fs_mount_sd(void);

// Mount the wear-levelled internal FAT partition ("locfd") at /int, used as a
// fallback location for the resource.
esp_err_t ayb_fs_mount_int(void);
