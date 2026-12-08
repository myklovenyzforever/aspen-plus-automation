# Changelog

## [2.0.0] - 2026-12-08

### Added / 新增

- Clean-room MIT repository with bilingual documentation and Windows CI.
- Optional Golden BKP decoupling: `has_golden_bkp()`, explicit-backend errors,
  and automatic native text INP fallback when no local template exists.
- Sanitized methanol dehydration to DME end-to-end example and 7-sheet,
  328-formula TEA/LCA sample workbook.
- `antigravity` and `agents` host aliases for `.agents/skills` installation.
- Recursive clean-room security/copyright audit, including XLSX/ZIP XML parts.
- Deterministic release ZIP, installer, SHA-256 manifest, and bilingual notes.

### Changed / 变更

- Default package version is `2.0.0`; public builds use `--exclude-golden-bkp`.
- Manifest declares `golden_rplug_bkp_bundled`; verifier and installer enforce
  exact declaration/file/dependency consistency.
- Knowledge bundle compilation deterministically removes personal attribution.

### Removed / 移除

- All course BKP binaries and proprietary Aspen assets from public artifacts.
- Private research, benchmark, manuscript, resource, and local-path content.
- Historical private directories from exported source and Git history.
