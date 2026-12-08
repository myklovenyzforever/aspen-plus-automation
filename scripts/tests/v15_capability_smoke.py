"""Aspen Plus V15 COM capability smoke test.

Drives a locally installed Aspen Plus through the ``Apwn.Document`` COM
interface and checks every capability the aspen-plus-automation workflow
relies on. Uses a public four-component syngas heater example
(100.0 kmol/h at 40.0 C and 2.0 bar, heated to 80.0 C with a 0.2 bar
pressure drop) so component databank names, the PENG-ROB method and stream
input conventions are validated without using any private process data.

Artifacts go to %TEMP%\\aspen_v15_smoke\\<timestamp>; nothing is written
into the project task workspace. Not collected by pytest (no test_ prefix
on functions); run directly:

    python scripts/tests/v15_capability_smoke.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime
from pathlib import Path

CASE_INP = """TITLE 'V15 COM capability smoke test - syngas heater'

IN-UNITS SI TEMP=C PRES=BAR MOLE-FLOW='KMOL/HR' MASS-FLOW='KG/HR'
OUT-UNITS SI TEMP=C PRES=BAR MOLE-FLOW='KMOL/HR' MASS-FLOW='KG/HR'

DEF-STREAMS CONVEN ALL

COMPONENTS
    N2 NITROGEN /
    CH4 METHANE /
    H2 HYDROGEN /
    CO CARBON-MONOXIDE

PROPERTIES PENG-ROB

FLOWSHEET
    BLOCK HEATER IN=FEED OUT=PRODUCT

STREAM FEED
    SUBSTREAM MIXED TEMP=40.0 PRES=2.0 MOLE-FLOW=100.0
    MOLE-FRAC N2 0.10 / CH4 0.10 / H2 0.60 / CO 0.20

BLOCK HEATER HEATER
    PARAM TEMP=80.0 PRES=-0.2
"""

COMPONENTS = ("N2", "CH4", "H2", "CO")
FEED_KMOL_H = 100.0
FEED_KG_H = 1121.714
EXPECT_PRODUCT_T = 80.0
EXPECT_PRODUCT_P = 1.8  # 2.0 bar feed - 0.2 bar heater pressure drop

RESULTS: list[dict] = []


def record(name: str, ok: bool | None, detail: str, value=None) -> bool:
    status = "PASS" if ok is True else ("FAIL" if ok is False else "INFO")
    RESULTS.append({"name": name, "status": status, "detail": detail, "value": value})
    print(f"{status:4}  {name:28} {detail}", flush=True)
    return ok is True


def aspen_process_pids() -> set[int]:
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-Process aspenplus -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id"],
        capture_output=True, text=True, timeout=60,
    )
    pids = set()
    for token in out.stdout.split():
        try:
            pids.add(int(token))
        except ValueError:
            continue
    return pids


def aspen_process_path() -> str | None:
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-Process aspenplus -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Path"],
        capture_output=True, text=True, timeout=60,
    )
    path = out.stdout.strip()
    return path or None


def dispatch():
    import win32com.client

    app = win32com.client.Dispatch("Apwn.Document")
    for attr, value in (("Visible", False), ("SuppressDialogs", True)):
        try:
            setattr(app, attr, value)
        except Exception:
            pass
    return app


def node(app, path: str):
    found = app.Tree.FindNode(path)
    if found is None:
        raise RuntimeError(f"node not found: {path}")
    return found


def get_value(app, path: str):
    n = node(app, path)
    return n.Value, n.UnitString


def reinitialize(app) -> str:
    for name in ("Reinitialize", "Reinit"):
        func = getattr(app, name, None)
        if callable(func):
            func()
            return name
    raise RuntimeError("no Reinitialize/Reinit method")


def next_incomplete(app) -> int | None:
    data = app.Tree.FindNode(r"\Data")
    value = data.NextIncomplete("")
    if isinstance(value, (tuple, list)):
        numeric = [v for v in value if isinstance(v, (int, float)) and not isinstance(v, bool)]
        value = numeric[0] if numeric else (value[0] if value else None)
    if value is None:
        return None
    return int(value)


def newest_his(folder: Path, since: float) -> Path | None:
    candidates = [p for p in folder.rglob("*.his") if p.is_file()]
    if not candidates:
        return None
    fresh = [p for p in candidates if p.stat().st_mtime >= since - 30]
    pool = fresh or candidates
    return max(pool, key=lambda p: p.stat().st_mtime)


def scan_his(path: Path) -> dict:
    raw = path.read_bytes()
    for enc in ("utf-16", "utf-8", "gbk", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("latin-1", errors="replace")
    upper = text.upper()
    errors = upper.count("SEVERE ERROR") + upper.count("\nERROR")
    warnings = upper.count("WARNING")
    return {"chars": len(text), "error_markers": errors, "warning_markers": warnings}


def close_app(app) -> None:
    try:
        app.Quit()
    except Exception:
        pass
    time.sleep(3)


def check_run_results(app, label: str) -> bool:
    ok = True
    temp, t_unit = get_value(app, r"\Data\Streams\PRODUCT\Output\RES_TEMP")
    pres, p_unit = get_value(app, r"\Data\Streams\PRODUCT\Output\RES_PRES")
    moleflow, f_unit = get_value(app, r"\Data\Streams\PRODUCT\Output\RES_MOLEFLOW")
    massflow, m_unit = get_value(app, r"\Data\Streams\PRODUCT\Output\RES_MASSFLOW")
    ok &= record(f"{label}_product_state", abs(temp - EXPECT_PRODUCT_T) < 0.01
                 and abs(pres - EXPECT_PRODUCT_P) < 0.01,
                 f"T={temp} {t_unit} (期望{EXPECT_PRODUCT_T} C), P={pres} {p_unit} (期望{EXPECT_PRODUCT_P} bar)",
                 {"T": temp, "P": pres, "T_unit": t_unit, "P_unit": p_unit})
    ok &= record(f"{label}_product_flow", abs(moleflow - FEED_KMOL_H) < 0.01
                 and abs(massflow - FEED_KG_H) / FEED_KG_H < 0.005,
                 f"摩尔流量={moleflow} {f_unit} (期望{FEED_KMOL_H}), 质量流量={massflow} {m_unit} (基准{FEED_KG_H})",
                 {"kmol_h": moleflow, "kg_h": massflow})

    feed_mass, _ = get_value(app, r"\Data\Streams\FEED\Output\RES_MASSFLOW")
    ok &= record(f"{label}_mass_balance", abs(feed_mass - massflow) / max(massflow, 1e-9) < 0.001,
                 f"FEED={feed_mass} kg/h vs PRODUCT={massflow} kg/h, 偏差 {abs(feed_mass - massflow) / massflow * 100:.4f}%")

    comp_sum = 0.0
    comp_values = {}
    for comp in COMPONENTS:
        value, _ = get_value(app, rf"\Data\Streams\PRODUCT\Output\MOLEFLOW\MIXED\{comp}")
        comp_values[comp] = value
        comp_sum += value
    ok &= record(f"{label}_component_readback", abs(comp_sum - FEED_KMOL_H) / FEED_KMOL_H < 1e-6
                 and abs(comp_values["H2"] - 60.0000) < 0.01,
                 f"4组分逐一读取, 合计={comp_sum:.4f} kmol/h, H2={comp_values['H2']:.4f} (基准60.0000)",
                 comp_values)
    return ok


def main() -> int:
    workdir = Path(tempfile.gettempdir()) / "aspen_v15_smoke" / datetime.now().strftime("%Y%m%d_%H%M%S")
    main_dir = workdir / "main"
    bkp_verify_dir = workdir / "bkp_verify"
    main_dir.mkdir(parents=True)
    bkp_verify_dir.mkdir(parents=True)
    print(f"workdir: {workdir}", flush=True)

    preexisting_pids = aspen_process_pids()

    inp_path = main_dir / "v15_smoke.inp"
    inp_path.write_text(CASE_INP, encoding="utf-8")
    record("write_inp", True, f"最小案例输入已生成: {inp_path.name} (4组分+PR+Heater)")
    apwz_path = main_dir / "v15_smoke_result.apwz"
    bkp_path: Path | None = None

    # ---- Session 1: build from .inp, edit, run, read, export, save ----
    app = None
    try:
        t0 = time.time()
        app = dispatch()
        record("com_dispatch", True, f"Apwn.Document 已连接 ({time.time() - t0:.1f}s)")

        version_info = {}
        for attr in ("Version", "Name"):
            try:
                version_info[attr] = getattr(app, attr)
            except Exception as exc:
                version_info[attr] = f"不可用 ({type(exc).__name__})"
        exe_path = None
        for _ in range(10):
            exe_path = aspen_process_path()
            if exe_path:
                break
            time.sleep(3)
        record("version_identify", bool(exe_path) or version_info.get("Version") not in (None, ""),
               f"COM属性: {version_info}; 进程路径: {exe_path}",
               {"com": version_info, "exe": exe_path})

        t0 = time.time()
        app.InitFromFile2(str(inp_path), True)
        record("init_from_inp", True, f"InitFromFile2(.inp) 成功 ({time.time() - t0:.1f}s)")

        value, unit = get_value(app, r"\Data\Streams\FEED\Input\TEMP\MIXED")
        record("tree_read_input", abs(value - 40.0) < 1e-9, f"FEED Input TEMP = {value} {unit} (期望40.0 C)")

        temp_node = node(app, r"\Data\Streams\FEED\Input\TEMP\MIXED")
        temp_node.Value = 45.0
        readback = temp_node.Value
        temp_node.Value = 40.0
        record("write_readback", readback == 45.0 and temp_node.Value == 40.0,
               f"写入45.0读回{readback}, 还原40.0读回{temp_node.Value}")

        comp_path = r"\Data\Streams\FEED\Input\FLOW\MIXED\H2"
        try:
            comp_node = node(app, comp_path)
            before = comp_node.Value
            comp_node.Value = 0.60
            after = comp_node.Value
            record("composition_write", abs(before - 0.60) < 1e-9 and abs(after - 0.60) < 1e-9,
                   f"组分叶节点 {comp_path} 写入/读回成功 (原值{before}; V15 组成路径为 FLOW\\MIXED)")
        except Exception as exc:
            record("composition_write", False, f"组分叶节点写入失败: {exc}")

        streams_node = node(app, r"\Data\Streams")
        # V15 的 Elements 是 0 基索引（V14 桥接代码的 1 基循环在 V15 会漏掉首元素）
        names = []
        for i in range(streams_node.Elements.Count):
            try:
                item = streams_node.Elements.Item(i)
                if item is not None and item.Name:
                    names.append(item.Name)
            except Exception:
                continue
        record("tree_enumerate", "FEED" in names and "PRODUCT" in names,
               f"流股枚举(0基): {names}", names)

        inc = next_incomplete(app)
        record("input_completeness", inc == 0, f"NextIncomplete = {inc} (0=输入完整)", inc)

        used = reinitialize(app)
        record("reinitialize", True, f"调用了 {used}()")

        run_start = time.time()
        app.Run2(False)
        record("run2_sync", True, f"Run2(False) 同步运行完成 ({time.time() - run_start:.1f}s)")

        check_run_results(app, "s1")

        outputs_node = node(app, r"\Data\Blocks\HEATER\Output")
        duty_leaves = {}
        for i in range(outputs_node.Elements.Count):
            try:
                child = outputs_node.Elements.Item(i)
            except Exception:
                continue
            if child is None:
                continue
            try:
                duty_leaves[child.Name] = (child.Value, getattr(child, "UnitString", ""))
            except Exception:
                duty_leaves[child.Name] = ("<不可读>", "")
        duty_like = {k: v for k, v in duty_leaves.items()
                     if any(tok in k.upper() for tok in ("Q", "DUTY", "HEAT"))}
        duty_ok = any(isinstance(v[0], (int, float)) and v[0] > 0 for v in duty_like.values())
        record("block_output_enumerate", duty_ok,
               f"HEATER Output 子节点 {len(duty_leaves)} 个, 含负荷类 {list(duty_like)}", duty_leaves)

        his = newest_his(main_dir, run_start)
        if his:
            scan = scan_his(his)
            record("his_scan", scan["error_markers"] == 0,
                   f"{his.name}: 错误标记={scan['error_markers']}, 警告标记={scan['warning_markers']}", scan)
        else:
            record("his_scan", False, "未找到 .his 文件")

        rep_path = main_dir / "v15_smoke.rep"
        app.Export(2, str(rep_path))
        record("export_report", rep_path.is_file() and rep_path.stat().st_size > 1000,
               f"Export(2) 报告 {rep_path.stat().st_size if rep_path.is_file() else 0} 字节")

        app.SaveAs2(str(apwz_path), True)
        record("save_apwz", apwz_path.is_file() and apwz_path.stat().st_size > 10000,
               f"SaveAs2 .apwz {apwz_path.stat().st_size if apwz_path.is_file() else 0} 字节")
    except Exception as exc:
        record("session1", False, f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        if app is not None:
            close_app(app)

    # ---- Session 2: cold reopen the saved .apwz, rerun, export inp/bkp ----
    app = None
    try:
        app = dispatch()
        t0 = time.time()
        app.InitFromFile2(str(apwz_path), True)
        record("cold_reopen_apwz", True, f"冷重开 .apwz 成功 ({time.time() - t0:.1f}s)")

        reinitialize(app)
        run_start = time.time()
        app.Run2(False)
        record("cold_rerun", True, f"冷重开后复跑完成 ({time.time() - run_start:.1f}s)")
        check_run_results(app, "s2")

        inp2_path = main_dir / "v15_smoke_roundtrip.inp"
        bkp_path = main_dir / "v15_smoke_roundtrip.bkp"
        app.Export(4, str(inp2_path))
        app.Export(1, str(bkp_path))
        record("export_inp_bkp",
               inp2_path.is_file() and bkp_path.is_file() and bkp_path.stat().st_size > 10000,
               f"Export(4) .inp {inp2_path.stat().st_size if inp2_path.is_file() else 0} 字节; "
               f"Export(1) .bkp {bkp_path.stat().st_size if bkp_path.is_file() else 0} 字节")
    except Exception as exc:
        record("session2", False, f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        bkp_path = None
    finally:
        if app is not None:
            close_app(app)

    # ---- Session 3: verify .bkp from a scratch copy (never open in-place) ----
    app = None
    try:
        if bkp_path and Path(bkp_path).is_file():
            bkp_copy = bkp_verify_dir / "v15_smoke_verify.bkp"
            shutil.copy2(bkp_path, bkp_copy)
            app = dispatch()
            app.InitFromFile2(str(bkp_copy), True)
            reinitialize(app)
            app.Run2(False)
            temp, unit = get_value(app, r"\Data\Streams\PRODUCT\Output\RES_TEMP")
            record("bkp_scratch_verify", abs(temp - EXPECT_PRODUCT_T) < 0.01,
                   f"独立目录打开 .bkp 副本并复跑, PRODUCT T={temp} {unit}")
        else:
            record("bkp_scratch_verify", False, "没有可验证的 .bkp")
    except Exception as exc:
        record("bkp_scratch_verify", False, f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        if app is not None:
            close_app(app)

    # ---- Process hygiene ----
    leftover = aspen_process_pids() - preexisting_pids
    for pid in leftover:
        subprocess.run(["powershell", "-NoProfile", "-Command", f"Stop-Process -Id {pid} -Force"],
                       capture_output=True, timeout=60)
    record("clean_quit", not leftover, f"新增残留 aspenplus 进程: {sorted(leftover) or '无'}"
           + (" (已终止)" if leftover else ""))

    failed = [r for r in RESULTS if r["status"] == "FAIL"]
    passed = [r for r in RESULTS if r["status"] == "PASS"]
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "workdir": str(workdir),
        "pass": len(passed),
        "fail": len(failed),
        "results": RESULTS,
    }
    (workdir / "v15_capability_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    lines = ["# Aspen Plus V15 COM 能力冒烟测试报告", "",
             f"- 时间: {report['generated_at']}", f"- 工作目录: {workdir}",
             f"- 通过 {len(passed)} 项, 失败 {len(failed)} 项", "",
             "| 检查项 | 状态 | 说明 |", "|---|---|---|"]
    for r in RESULTS:
        lines.append(f"| {r['name']} | {r['status']} | {str(r['detail']).replace('|', '/')} |")
    (workdir / "v15_capability_report.md").write_text("\n".join(lines), encoding="utf-8")

    print(f"\n== 通过 {len(passed)} / 失败 {len(failed)} ==")
    print(f"报告: {workdir / 'v15_capability_report.md'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
