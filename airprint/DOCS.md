# Home Printer

Shares a Canon UFRII network printer with iPhones, iPads and Macs as an AirPrint printer, and its scanner as an AirScan scanner. It's set up for the Canon Color imageCLASS MF8050Cn, which has neither AirPrint nor IPP of its own.

## How it works

- **Finding the printer.** The add-on browses mDNS for a printer whose name or model matches `printer_model`, then falls back to an SNMP sweep. It never matches its own advertisement. When the printer stops answering it looks again after a minute, then every five minutes, so a new DHCP address is picked up without changing any settings.
- **Printing.** CUPS runs Canon's UFRII driver and shares the queue over Bonjour with the records iOS expects. iOS's Black & White switch and draft quality map to the driver's color mode and toner save. Color jobs use the driver's automatic color mode, so a page with no color on it prints with black toner only. Black text on a page that also has color still prints with all four toners.
- **Asleep and offline.** Every 30 seconds the add-on checks that the printer answers SNMP with its model name, or its LPD or web port. When those close in sleep mode but its network card still answers ARP with the same MAC address, devices show it as asleep; a print job wakes it. When nothing answers for a minute, devices and Home Assistant show it as offline. The queue never pauses either way: jobs go to the printer, and while it's off CUPS keeps retrying until it's back.
- **Paper.** iPhones choose paper from what the queue reports as loaded, which is `paper_size`.
- **Updates.** The queue and its TLS certificate are kept in the add-on's data, so after an update iPhones still see the same printer instead of warning that it changed.
- **Scanning.** AirSane serves the scanner over eSCL (AirScan) through SANE's pixma backend, using Canon's MFNP network protocol. The add-on builds the pixma backend from SANE's source, because Debian's release doesn't know the "MF8000 Series" network scanner. Image Capture, Preview, Windows 10 and 11, and the Mopria Scan app on Android can use it.

## Options

- `printer_host`: the printer's address. Leave this blank to have the add-on find the printer itself.
- `printer_model`: a regular expression matched against mDNS names and TXT records, and SNMP model strings.
- `ppd`: the Canon PPD file from `/usr/share/cups/model`.
- `queue_name`, `display_name`, `location`: the queue's name and how it appears on devices.
- `paper_size`: the paper in the tray, offered to devices as the default.
- `scanner`: turns AirScan on or off.
- `interface`: the network interface to advertise on. Blank means the one with the default route.

## Limits

- The MF8050Cn drops off the network when its DHCP lease runs out in sleep mode. Give it a fixed address on its panel (Network Settings, TCP/IP Settings, IPv4 Settings).
- The MF8050Cn has no automatic two-sided printing (only the MF8350Cdn does), so devices don't offer duplex.
- The CUPS web interface is at port 631 on the Home Assistant host. Anyone on the LAN can view the queue and cancel jobs; printer settings only change through the add-on options.
