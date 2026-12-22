# Build Xiaomi 4C openwrt breed firmware using GitHub server

=> Fork or [Click this Templates](https://github.com/xiv3r/Xiaomi-Router-4C-OpenWRT-Image-Builder/generate)

=> Go to your fork repository e.g: `github.com/(Your github Username)/Xiaomi-Router-4C-OpenWRT-Image-Builder/settings/actions`
  > From the bottom check this
  - ✓ Read and write permissions
  - ✓ Allow GitHub Actions to create and approve pull requests
  - save
  
=> Go to Actions => build =>
 > Build consist of 2 patches option the official patch and imagebuilder select only one.
   
   - ### option 1 using image builder (stable rebuild)
   - select the version e.g: `25.12.7`
 
   - add full packages build e.g: `apk-mbedtls base-files ca-bundle dnsmasq dropbear firewall4 fstools kmod-gpio-button-hotplug kmod-leds-gpio kmod-mt7603 kmod-nft-offload libc libgcc libustream-mbedtls logd mtd netifd nftables odhcp6c odhcpd-ipv6only ppp ppp-mod-pppoe swconfig uci uclient-fetch urandom-seed urngd wpad-basic-mbedtls uboot-envtools luci luci-app-attendedsysupgrade`
   
   - run

   - ### option 2 using official patch (stable fast)
   - select the version e.g: `25.12.7`
   
   - select the `official-patch`
  
   - run

=> The firmware will be uploaded to repo release section.

## Installation
- Use OpenwrtInvasion to install the breed bootloader
  > `Termux`
  - https://github.com/xiv3r/termux-openwrt-invasion

  > `PC`
  - https://github.com/acecilia/OpenWRTInvasion
    
- Flash the openwrt breed firmware in FW Update => Firmware
