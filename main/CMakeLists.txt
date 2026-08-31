idf_component_register(
	SRCS
		"main.c"
		"ayb_resource.c"
		"ayb_assets.c"
		"ayb_compositor.c"
		"ayb_timeline.c"
		"ayb_audio.c"
		"ayb_fs.c"
	PRIV_REQUIRES
		esp_lcd
		esp_driver_jpeg
		nvs_flash
		badge-bsp
		esp_audio_codec
		fatfs
		esp_driver_sdmmc
		wear_levelling
	INCLUDE_DIRS
		"."
)

# ayb.bin is NOT embedded: the app binary plus a 1.6 MB resource overflows the
# 2 MB OTA partition the size check enforces. It ships as an installed asset
# next to the executable instead (see metadata/metadata.json).

idf_build_set_property(COMPILE_OPTIONS "-Wno-error=unused-variable" APPEND)
idf_build_set_property(COMPILE_OPTIONS "-Wno-error=unused-const-variable" APPEND)
