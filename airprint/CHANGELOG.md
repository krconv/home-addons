# Changelog

## 1.2.0

- Print color jobs in Canon's automatic color mode, so pages without color use black toner only. Before, black text in a color job printed with all four toners and showed color fringes when they were misaligned.

## 1.1.3

- Match the printer when it reports itself as "Canon MF8050" over SNMP. The old default model pattern needed a "C" after the number, so the add-on reported an awake printer as asleep. If you changed `printer_model`, update it to `MF8000|MF80[0-9]0`.

## 1.1.2

- Log each printer check at the debug log level.

## 1.1.1

- Point AirSane at the scanner each time the printer wakes, so the scanner shows up when the add-on starts while the printer is asleep.

## 1.1.0

- Build SANE's pixma backend from source, which knows the MF8000 Series network scanner, so AirScan finds the scanner.

## 1.0.2

- Take the printer's MAC address from its first ARP answer when none is saved yet, so a sleeping printer shows as asleep.

## 1.0.1

- Record the printer's MAC address when discovery finds it, so a sleeping printer shows as asleep rather than offline after a fresh install.

## 1.0.0

- Replace the CUPS print server add-on with Home Printer, an AirPrint and AirScan bridge for the Canon MF8050Cn: automatic discovery, asleep and offline status without pausing the queue, Letter as the loaded paper, Black & White and toner-save presets, and AirSane scanning.
