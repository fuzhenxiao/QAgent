from __future__ import annotations

import os
import inspect
import json
import re
from typing import Dict, List, Tuple, Optional
import traceback

from LLM import LLM_model
from tools import RAG
from ToolsAgent import Tools_Agent
from GuidedAgent import Guided_Agent
from CalibrateAgent import Calibrate_Agent
from PlanAgent import Plan_Agent


class Orchestrator:
    def __init__(self, llm_choice=None, llm_key=None, strategy=None,
                 provider=None, base_url=None, config=None):
        from config import QAgentConfig

        settings = config if config is not None else QAgentConfig(llm_provider="nebius")
        llm_choice = settings.llm_model if llm_choice is None else llm_choice
        llm_key = settings.llm_api_key if llm_key is None else llm_key
        provider = settings.llm_provider if provider is None else provider
        base_url = settings.llm_base_url if base_url is None else base_url
        self.config = settings
        options = dict(provider=provider, base_url=base_url, temp=settings.temperature)
        self.llm = LLM_model(llm_choice, llm_key, **options)
        try:
            self.rag = RAG(root_folder=os.path.join(os.path.dirname(__file__), "kernels"))
        except ImportError:
            self.rag = None
        self.tools = Tools_Agent(llm_choice, llm_key, **options)
        self.tools.reviewer.sandbox_timeout = settings.sandbox_timeout
        self.tools.reviewer.sandbox_memory_mb = settings.sandbox_memory_mb
        self.guided = Guided_Agent(llm_choice, llm_key, **options)
        self.calibrator = Calibrate_Agent(llm_choice, llm_key, **options)
        self.planner = Plan_Agent(self.llm, self.rag, strategy=strategy)

    @staticmethod
    def _call_solver(agent, algo, qubits, params=None):
        for name in ("solve_standard", "solve", "__call__"):
            m = getattr(agent, name, None)
            if callable(m):
                arguments = dict(algo=algo, qubit_num=qubits)
                try:
                    signature = inspect.signature(m)
                except (TypeError, ValueError):
                    signature = None
                if signature is not None:
                    parameter = signature.parameters.get("params")
                    if (parameter is not None and parameter.kind in (
                            inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)) or any(
                            item.kind == inspect.Parameter.VAR_KEYWORD for item in signature.parameters.values()):
                        arguments["params"] = params
                return m(**arguments)
        print(f"Agent {agent.__class__.__name__} has no callable solver")

    @staticmethod
    def _is_qasm(text):
        if not isinstance(text, str):
            return False
        t = text.strip()
        return ("openqasm" in t.lower()) or ("qelib1.inc" in t)

    @staticmethod
    def _fmt_bool(b):
        return "Success" if b else "Failed"

    def _build_final_report(self,user_request,enriched_plan,results,resource_summary,calibration = None, stitched=None, hardware=None):
        node_success = all(v.get("success") for v in results.values()) if results else True
        calib_success = (calibration.get("success") if calibration else True)
        overall_success = bool(node_success and calib_success and (stitched is None or stitched.get("success")) and (hardware is None or hardware.get("success")))


        node_lines = []
        for n in enriched_plan.get("nodes", []):
            nid = n.get("id"); algo = n.get("name")
            lp  = n.get("logical_parameter"); rp = n.get("resource_parameter", lp)
            reason = n.get("parameter_reason", "")
            node_lines.append(f"- **{nid}** ({algo}): logical={lp}, resource={rp}" + (f" — _{reason}_" if reason else ""))

        total_qubits = resource_summary.get("total_resource_qubits", 0)

        edge_lines = []
        for e in enriched_plan.get("edges", []):
            src = e.get("source"); tgt = e.get("target")
            desc = e.get("description", "")
            inq = e.get("in_qubit_number", "")
            outq = e.get("out_qubit_number", "")
            io = []
            if inq: io.append(f"in={inq}")
            if outq: io.append(f"out={outq}")
            io_str = (f" ({', '.join(io)})" if io else "")
            edge_lines.append(f"- {src} → {tgt}{io_str}: {desc}")

        qasm_blocks = []
        for n in enriched_plan.get("nodes", []):
            nid = n.get("id"); algo = n.get("name")
            r = results.get(nid, {})
            artifact = r.get("code", "")
            if self._is_qasm(artifact):
                qasm_blocks.append(f"### Node {nid} ({algo})\n```qasm\n{artifact.strip()}\n```")
            else:
                msg = r.get("report", "")
                qasm_blocks.append(
                    f"### Node {nid} ({algo})\n"
                    f"_No OpenQASM detected in artifact; showing raw output for debugging._\n\n"
                    f"```text\n{(artifact or '').strip()}\n```\n"
                    + (f"> Report note: {msg}\n" if msg else "")
                )

        calib_section = ""
        if calibration:
            cdesc = calibration.get("description", "")
            crep = calibration.get("report", "")
            calib_section = (
                "## Calibration\n"
                f"- Request: {cdesc}\n"
                f"- Status: {self._fmt_bool(calibration.get('success'))}\n"
                + (f"```text\n{crep.strip()}\n```\n" if crep else "")
            )


        report = [
            "# Quantum Workflow Report",
            f"**Overall Status:** {self._fmt_bool(overall_success)}",
            "",
            "## User Request",
            f"> " + user_request.replace("\n", "\n> "),
            "",
            calib_section if calib_section else "",
            "## Qubit Usage",
            *(node_lines or ["(no nodes)"]),
            f"\n**Total resource qubits:** {total_qubits}",
            "",
            "## Data Transfers (Edges)",
            *(edge_lines or ["(no edges)"]),
            "",
            "## QASM Artifacts",
            *(qasm_blocks or ["(no artifacts)"]),
        ]

        if stitched is not None:
            verification = stitched.get("verification", {})
            report.extend([
                "",
                "## Naive vs Stitched Qubits (Saved)",
                f"{stitched.get('naive_total_qubits', 0)} vs {stitched.get('stitched_total_qubits', 0)} ({stitched.get('qubits_saved', 0)} saved)",
                "",
                "## Stitched End-to-End OpenQASM 3.0",
                f"```qasm\n{stitched.get('stitched_qasm', '').strip()}\n```",
                "",
                "## End-to-End Verification",
                f"- Status: {self._fmt_bool(verification.get('passed'))}",
                f"- Round-trip: {self._fmt_bool(verification.get('roundtrip_ok'))}",
                f"- Simulation: {verification.get('simulation_mode') or 'unavailable'}",
                f"- Depth: {verification.get('depth', 0)}; gates: {verification.get('gate_count', 0)}",
                f"- Top counts: {json.dumps(verification.get('top_counts', {}))}",
            ])
            if stitched.get("error"):
                report.append(f"- Error: {stitched['error']}")

        if hardware is not None:
            metrics = hardware.get('metrics', {})
            before = hardware.get('before_calibration', {}).get('estimated_fidelity')
            after = hardware.get('after_calibration', {}).get('estimated_fidelity')
            report.extend([
                '',
                '## Hardware Compilation & Calibration',
                f"- Status: {self._fmt_bool(hardware.get('success'))}",
                f"- Backend: {hardware.get('backend_name')}",
                f"- Depth: {metrics.get('logical_depth')} → {metrics.get('transpiled_depth')}",
                f"- 2Q gates: {metrics.get('two_qubit_gates')}",
                f"- Active physical qubits: {hardware.get('active_physical_qubits', [])}",
                f"- Before fidelity: {before}; after fidelity: {after}",
                f"- Fidelity gain: {hardware.get('fidelity_gain')}",
            ])
            if hardware.get('error'):
                report.append(f"- Error: {hardware['error']}")

        return "\n".join([line for line in report if line is not None])


    def run(self, user_request, stitch=True, reuse_qubits=True, backend_name=None, constraint_file=None, optimization_level=2, max_readout_error=None):


        print('generating plan')
        plan = self.planner.decompose(user_request)
        print('reviewing plan')
        enriched = self.planner.enrich(plan, user_request)
        print('assigning tasks')
        dispatch = self.planner.build_dispatch_plan(enriched)


        calib_desc = (plan.get("calibration") or "").strip()
        calib_payload = None
        if calib_desc and calib_desc.lower() != "no calibration needed.":
            _, calib_report, calib_ok = self.calibrator.solve_standard(calib_desc)

            calib_payload = {"description": calib_desc, "report": calib_report, "success": bool(calib_ok)}


        results = {}
        total_resource = 0
        for n in enriched.get("nodes", []):
            nid = n.get("id"); algo = (n.get("name") or "").strip().lower()
            lp  = int(n.get("logical_parameter", 0) or 0)
            rp  = int(n.get("resource_parameter", lp) or lp)
            total_resource += rp

            route = dispatch.get(nid, {}).get("route", "guided")
            agent = self.guided if route == "guided" else self.tools

            try:
                code, report, ok = self._call_solver(agent, algo=algo, qubits=lp, params=n.get("params"))
            except Exception as e:
                code, report, ok = "", f"Execution error: {e}", False

            results[nid] = {
                "algo": algo, "route": route,
                "logical_parameter": lp, "resource_parameter": rp,
                "code": code, "report": report, "success": bool(ok)
            }

        payload = {
            "plan": plan,
            "enriched_plan": enriched,
            "dispatch_plan": dispatch,
            "calibration": calib_payload,
            "results": results,
            "resource_summary": {"total_resource_qubits": total_resource}
        }

        if stitch and results and all(self._is_qasm(result.get("code")) for result in results.values()):
            from stitcher import stitch_workflow

            stitched = stitch_workflow(enriched, results, reuse_qubits=reuse_qubits)
            payload["stitched"] = {key: value for key, value in vars(stitched).items() if key != "circuit"}

        if backend_name and payload.get('stitched', {}).get('success'):
            from dataclasses import asdict
            from hardware import compile_and_evaluate

            payload['hardware'] = asdict(compile_and_evaluate(
                payload['stitched']['stitched_qasm'], backend_name=backend_name,
                constraint_file=constraint_file, optimization_level=optimization_level,
                max_readout_error=max_readout_error,
            ))

        payload["final_report"] = self._build_final_report(
            user_request=user_request,
            enriched_plan=enriched,
            results=results,
            resource_summary=payload["resource_summary"],
            calibration=calib_payload,
            stitched=payload.get("stitched"),
            hardware=payload.get("hardware")
        )

        return payload


if __name__ == "__main__":
    pass
