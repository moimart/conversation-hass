# BSP: Waveshare ESP32-S3-Touch-LCD-1.85B (PAL Round)

PAL's board support for the 1.85B, written against the same API as the 1.75C BSP next to it
(`bsp_display_start`, `bsp_display_power`, `bsp_display_panel`, `bsp_audio_idle`, …) so the
firmware in `main/` runs on either board. Differences from the 1.75C:

- 360x360 ST77916 LCD over QSPI (two panel revisions; the id read at start picks the init
  table, `st77916_init.h`, copied from Waveshare's demo, Apache-2.0).
- Brightness is a PWM backlight on GPIO5 (LEDC), not a panel command.
- CST816S touch; ES8311 + ES7210 as on the 1.75C; the speaker amplifier is GPIO9.
- No AXP2101: the battery is a BQ27220 fuel gauge (see `main/pmu.c`) and the PWR button is
  wired to the power circuit only (the firmware can't see it).
