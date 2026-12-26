[PcdsFixedAtBuild.common]
  gArmTokenSpaceGuid.PcdSystemMemorySize|0x300000000        # 12GB baseline (RamPartitionDxe probes full RAM)

  # Xiaomi 14 (houji) 1200x2670 LTPO CMD-Mode OLED
  gAndromedaPkgTokenSpaceGuid.PcdMipiFrameBufferWidth|1200
  gAndromedaPkgTokenSpaceGuid.PcdMipiFrameBufferHeight|2670

  # SMBIOS Info (Xiaomi 14 / houji)
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosSystemBrand|"Xiaomi"
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosSystemRetailSku|"23127PN0CC"
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosSystemRetailModel|"Xiaomi 14"
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosSystemModel|"Xiaomi 14"
  gAndromedaPkgTokenSpaceGuid.PcdSmbiosBoardModel|"houji"

  gAndromedaPkgTokenSpaceGuid.PcdABLProduct|"houji"
  gAndromedaPkgTokenSpaceGuid.PcdBootHwWdogGuard|TRUE

  # houji bring-up: early verbose screen log — cyan bar from ArmPlatformLib init
  # plus PrePi DEBUG lines drawn on screen so boot death points are visible
  # without logfs/fetch support (stock Xiaomi fastboot lacks `fastboot fetch`)
  gAndromedaPkgTokenSpaceGuid.PcdPablEarlyVerboseScreenLog|TRUE

[PcdsDynamicDefault.common]
  gEfiMdeModulePkgTokenSpaceGuid.PcdVideoHorizontalResolution|1200
  gEfiMdeModulePkgTokenSpaceGuid.PcdVideoVerticalResolution|2670
  gEfiMdeModulePkgTokenSpaceGuid.PcdSetupVideoHorizontalResolution|1200
  gEfiMdeModulePkgTokenSpaceGuid.PcdSetupVideoVerticalResolution|2670
  gEfiMdeModulePkgTokenSpaceGuid.PcdSetupConOutColumn|150  # 1200 / 8
  gEfiMdeModulePkgTokenSpaceGuid.PcdSetupConOutRow|140     # 2670 / 19
  gEfiMdeModulePkgTokenSpaceGuid.PcdConOutColumn|150       # 1200 / 8
  gEfiMdeModulePkgTokenSpaceGuid.PcdConOutRow|140          # 2670 / 19
