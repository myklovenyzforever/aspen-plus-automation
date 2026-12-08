# Third-party notices / 第三方声明

## Package boundary / 包边界

The public `v2.0.0` package contains original Python source, documentation,
tests, and sanitized text/JSON/XLSX examples. It contains **no course `.bkp`
binary, Aspen case, databank, activation material, or other proprietary asset**.
The historical course template `Optimization-Example-1.bkp` is deliberately not
redistributed. Users who need the optional strict golden backend must supply a
locally authorized template themselves; otherwise `rplug_backend: "auto"`
selects the native text INP RPLUG path.

## ChemKB bundle / 离线知识包

`chem_kb_bundle.json` contains original chemical-process simulation rules,
property-method selection heuristics, and anonymized unit-operation metadata
summaries. It contains no AspenTech proprietary property library, third-party
course material, or simulation binary. Internal group labels and local case
paths are deterministically mapped to neutral public categories and catalog
identifiers at compile time.

## Academic literature attribution / 公开学术文献引用说明

`references/li-ruijiang-rplug-kinetics-validation.md` and the textbook reference
guide cite publicly published chemical-engineering papers and textbook formulas
only to explain Aspen input mapping. No third-party paper PDF, textbook source
text, or case binary is distributed with this package.

## Dependencies / 依赖

- Build, verification, installation, and offline tests use only the Python
  standard library (Python >= 3.10). Python is not vendored.
- Real Aspen COM automation requires separately installed `pywin32` and a
  separately licensed Aspen Plus on Windows. Neither is downloaded, bundled,
  or relicensed here.
- Optional diagnostic YAML support may use PyYAML; it is not required by the
  offline package. XLSX generation uses the project's standard-library writer.

## Upstream architecture references / 上游架构参考

The following projects informed architecture or design discussions. No upstream
source snapshot is asserted to be vendored. If code is adopted later, its exact
revision, copyright notice, license, and modifications must be recorded.

| Project | Recorded license | Reference boundary |
| --- | --- | --- |
| https://github.com/EPEL-SNU/Aspen_Plus_MCP | MIT | Spec-to-plan and build/reopen verification structure only. |
| https://github.com/ddtlxc001/aspen-mcp | MIT | V15 node and base-model semantics reference only. |
| https://github.com/zwang1995/BayesCAMPD | MIT | Sampling, failure records, checkpoints, and candidate rechecks. |
| https://github.com/zwang1995/Aspen-Plus-Automation | MIT | Grid and result-row design reference only. |
| https://github.com/NicolasHong/ASBO | MIT per project record | Possible future optimization reference; not a dependency. |

## Trademarks / 商标

Aspen Plus and AspenTech are names of their respective owner. This project is
not affiliated with, endorsed by, sponsored by, or approved by AspenTech.
No AspenTech license or redistribution right is granted by the MIT License.
