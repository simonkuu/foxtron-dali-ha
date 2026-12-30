# Brand images

- `foxtron-logo.svg`: Foxtron's logo in curves, as Foxtron supplied it (2026-11-28).
- `foxtron-icon.svg`: the square icon, cut from the logo (the two arcs and the red F).

Home Assistant 2026.3 and later shows the PNG files in
`custom_components/foxtron_dali/brand/`: `icon.png` 256×256 and `icon@2x.png` 512×512 from the
icon, `logo.png` and `logo@2x.png` (shortest side 256 and 512) from the logo, transparent and
trimmed. They were rendered on macOS with AppKit (`NSImage` reads SVG). "Foxtron" and the logo are
Foxtron's; the licence of this repository gives no rights to them.
