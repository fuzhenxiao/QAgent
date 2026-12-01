from __future__ import annotations


from sandbox import run_python_in_sandbox
import os
import traceback


# The reviewer within Tools-Augmented Coding Agent
class T_Reviewer(object):
    def __init__(self, llm, max_history=10, sandbox_timeout: float = 30.0, sandbox_memory_mb: int = 512):
        self.sandbox_timeout = sandbox_timeout
        self.sandbox_memory_mb = sandbox_memory_mb
        self.llm = llm
        self.qasm_tester = None 
        self.max_history = max_history
        self.system_prompt = ''
        self.history = [] 


    def _kernel_tools_path(self, algo):
        if not isinstance(algo, str) or not algo.isidentifier():
            raise ValueError(f"Invalid kernel name: {algo!r}")
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "kernels", "kernel_tools", f"{algo}_tools.py")
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Kernel tools not found: {algo}")
        return path

    def _summarize_exception(self, err):
        etype = type(err).__name__
        tb = traceback.format_exc()

        if isinstance(err, SyntaxError):
            return (
                f"SyntaxError: {err.msg} at line {getattr(err, 'lineno', '?')}, "
                f"offset {getattr(err, 'offset', '?')}. "
                "Fix the syntax at the indicated location. Common issues: missing colons, unmatched parentheses, "
                "bad indentation, or stray characters."
            )
        if isinstance(err, NameError):
            return (
                f"NameError: {err}. You referenced a name that isn't defined in the script. "
                "Make sure you imported it from the kernel tools or defined it before use."
            )
        if isinstance(err, AttributeError):
            return (
                f"AttributeError: {err}. You likely used a function/attribute that doesn't exist. "
                "Check the available functions in the kernel tools and their signatures."
            )
        if isinstance(err, ImportError) or isinstance(err, ModuleNotFoundError):
            return (
                f"{etype}: {err}. Ensure the module path and package structure are correct "
                "(no file paths in imports; use dotted paths) and that required dependencies are installed."
            )
        if isinstance(err, TypeError):
            return (
                f"TypeError: {err}. You may be passing wrong argument types/counts. "
                "Verify the function signatures from the kernel tools."
            )
        if isinstance(err, ValueError):
            return (
                f"ValueError: {err}. Check the values and constraints you're passing into the functions "
                "(e.g., qubit indices within range, non-empty circuit, etc.)."
            )

        last_lines = "".join(tb.strip().splitlines()[-3:])
        return f"{etype}: {err}. Traceback (last lines): {last_lines}"

    def _trim_history(self):
        if len(self.history) > self.max_history:
            self.history = self.history[-self.max_history:]

    def generate_reflection(self, pythoncode, algo, qubit_num):
        try:
            tools_path = self._kernel_tools_path(algo)
        except (ValueError, OSError) as exc:
            stage = "load_kernel_tools"
            reflection = str(exc)
            report = "Failed to locate kernel tools."
        else:
            result = run_python_in_sandbox(
                pythoncode, tools_path=tools_path,
                timeout_seconds=self.sandbox_timeout, memory_limit_mb=self.sandbox_memory_mb,
            )
            if result.success:
                stage = None
            elif result.blocked_reason:
                stage = "sandbox_blocked"
            elif result.timed_out:
                stage = "timeout"
            elif result.error_message.startswith("load_kernel_tools:"):
                stage = "load_kernel_tools"
            elif result.error_type == "SyntaxError":
                stage = "syntax_check"
            else:
                stage = "execute"
            reflection = f"{result.error_type}: {result.error_message}"
            report = f"Sandbox {stage}: {result.error_message}"
            if result.stderr:
                report += "\n" + result.stderr
        if stage is not None:
            self.history.append({
                "algo": algo, "qubit_num": qubit_num, "pythoncode": pythoncode,
                "success": False, "qasm": None, "report": report,
                "reflection": reflection, "stage": stage,
            })
            self._trim_history()
            return False, reflection, report
        output = result.stdout.strip()

        # 3) Validate QASM output presence
        if not output:
            reflection = (
                "No QASM was printed. Ensure your script prints the final QASM to stdout, "
                "for example:\n\n"
                "    qasm = build_my_qasm(...)\n"
                "    print(qasm)\n\n"
                "Also verify that functions from the kernel tools return QASM or that you convert the circuit to QASM."
            )
            report = "Script ran without errors, but produced no output."
            record = {
                "algo": algo,
                "qubit_num": qubit_num,
                "pythoncode": pythoncode,
                "success": False,
                "qasm": None,
                "report": report,
                "reflection": reflection,
                "stage": "no_qasm_output",
            }
            self.history.append(record)
            self._trim_history()
            return False, reflection, report

        qasm_text = output

        looks_like_qasm = ("OPENQASM" in qasm_text) or ("qreg " in qasm_text) or ("creg " in qasm_text)
        if not looks_like_qasm:
            qasm_warning = (
                "Warning: Output does not resemble standard OpenQASM (missing 'OPENQASM', 'qreg', or 'creg'). "
                "If your tester expects OpenQASM, make sure you export/print in that format."
            )
        else:
            qasm_warning = None

        # 4) Test QASM
        if self.qasm_tester is None:
            reflection = (
                "QASM generated, but no qasm_tester is configured. "
                "Set `self.qasm_tester` to an object that implements `test(qasm, qubit_num)`."
            )
            report = "Tester missing; cannot validate QASM."
            record = {
                "algo": algo,
                "qubit_num": qubit_num,
                "pythoncode": pythoncode,
                "success": False,
                "qasm": qasm_text,
                "report": report,
                "reflection": reflection,
                "stage": "tester_missing",
            }
            self.history.append(record)
            self._trim_history()
            return False, reflection, report

        try:

            #print('!!!!!!\n',qasm_text)
            issuccess, successrate, reportdetail = self.qasm_tester.test(qasm_text, qubit_num)
        except Exception as e:
            reflection = (
                "QASM was produced, but the tester raised an error. "
                "Ensure the QASM matches the tester's expected dialect and qubit count. "
                + self._summarize_exception(e)
            )
            report = "Tester threw an exception."
            record = {
                "algo": algo,
                "qubit_num": qubit_num,
                "pythoncode": pythoncode,
                "success": False,
                "qasm": qasm_text,
                "report": report,
                "reflection": reflection,
                "stage": "tester_exception",
            }
            self.history.append(record)
            self._trim_history()
            return False, reflection, report

        # Construct final report string with optional warning
        full_report = f"success={issuccess}, success_rate={successrate}\n{reportdetail}"
        if qasm_warning:
            full_report = qasm_warning + "\n\n" + full_report

        if issuccess:
            record = {
                "algo": algo,
                "qubit_num": qubit_num,
                "pythoncode": pythoncode,
                "success": True,
                "qasm": qasm_text,
                "report": full_report,
                "reflection": "Verified",
                "stage": "verified",
            }
            self.history.append(record)
            self._trim_history()
            return True, qasm_text, full_report

        else:
            # Generate a reflection via LLM if available, otherwise fall back to a heuristic suggestion
            reflection_prompt = (
                "You are a reviewer. Given the algorithm name, the number of qubits, the user code, and the tester "
                "report, provide a short, actionable suggestion (reflection) to fix the code so it passes.\n\n"
                f"Algorithm: {algo}\n"
                f"Qubits: {qubit_num}\n"
                "User code:\n"
                "```\n" + pythoncode + "\n```\n\n"
                "Tester report:\n"
                + full_report
            )
            try:
                reflection = self.llm.generate(reflection_prompt, self.system_prompt, max_tokens=10240)
                if not isinstance(reflection, str) or not reflection.strip():
                    raise ValueError("Empty reflection from LLM.")
            except Exception:
                # Fallback heuristic reflection
                reflection = (
                    "Tester indicates failure. Verify that gates match the expected algorithm, "
                    "register sizes equal the provided qubit count, and measurement order matches the tester. "
                    "Print the final circuit as valid OpenQASM 2.0."
                )

            record = {
                "algo": algo,
                "qubit_num": qubit_num,
                "pythoncode": pythoncode,
                "success": False,
                "qasm": qasm_text,
                "report": full_report,
                "reflection": reflection,
                "stage": "tested_failed",
            }
            self.history.append(record)
            self._trim_history()
            return False, reflection, full_report

# === Test Code ===
if __name__ == "__main__":
    pass


