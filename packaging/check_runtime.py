"""
Checks that a Java runtime made with jlink can run the interpreter through JPype and that
the bundled antlr-impl JAR satisfies the full bridge and analyzer contract used by the UI.

    python packaging/check_runtime.py <runtime folder> <interpreter.jar>

The build workflow runs it before packaging, so a missing Java module or an incompatible
antlr-impl release fails the build instead of breaking on a user's computer.
"""
import importlib.util
import os
import sys
import threading

import jpype

LIBRARIES = (
    ("bin", "server", "jvm.dll"),
    ("lib", "server", "libjvm.so"),
    ("lib", "server", "libjvm.dylib"),
)

NATIVE_ACCESS_VERSION = 22

IJVM_STEP_PROGRAM = """.constant
.end-constant

.main
    BIPUSH 65
    OUT
    HALT
.end-main
"""

IJVM_INPUT_PROGRAM = """.main
    IN
    OUT
    HALT
.end-main
"""

IJVM_INVALID_PROGRAM = """.main
    GOTO missing_label
    HALT
.end-main
"""

ASM8088_STEP_PROGRAM = """! check_runtime 8088 contract check
_PRINTF = 127
_EXIT = 1

.SECT .TEXT
main:
    MOV AX, 42
    PUSH AX
    PUSH fmt
    PUSH _PRINTF
    SYS
    PUSH 0
    PUSH _EXIT
    SYS

.SECT .DATA
    fmt: .ASCII "%d\\0"
"""

ASM8088_INVALID_PROGRAM = """.SECT .TEXT
    POP
"""


def _jvm_arguments(runtime: str) -> list[str]:
    arguments = ["-Xmx256m"]
    release = os.path.join(runtime, "release")
    try:
        with open(release, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("JAVA_VERSION="):
                    major = int(line.split("=")[1].strip().strip('"').split(".")[0])
                    if major >= NATIVE_ACCESS_VERSION:
                        arguments.append("--enable-native-access=ALL-UNNAMED")
                    break
    except (OSError, ValueError):
        pass
    return arguments


def _load_parse_diagnostics():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
    module_path = os.path.join(root, "source", "interpreter", "Diagnostics.py")
    spec = importlib.util.spec_from_file_location("_check_runtime_diagnostics", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load Diagnostics module from {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.parseDiagnostics


def _decode_delta(delta) -> tuple[dict[str, tuple[int, int, int]], list[str]]:
    """Mirrors the StateDelta binary decoding in source/interpreter/Interpreter.py."""
    keys_str = str(delta.getChangedKeys())
    changed: dict[str, tuple[int, int, int]] = {}
    if keys_str:
        keys = keys_str.split("\n")
        kinds = memoryview(delta.getChangedKinds()).cast("B").tolist()
        values = memoryview(delta.getChangedValues()).cast("B").cast("i").tolist()
        orders = memoryview(delta.getChangedOrders()).cast("B").cast("i").tolist()
        if not (len(keys) == len(kinds) == len(values) == len(orders)):
            raise RuntimeError(
                f"StateDelta array length mismatch: keys={len(keys)}, kinds={len(kinds)}, "
                f"values={len(values)}, orders={len(orders)}"
            )
        for key, kind, value, order in zip(keys, kinds, values, orders):
            changed[key] = (kind, value, order)

    removed_str = str(delta.getRemovedKeys())
    removed = removed_str.split("\n") if removed_str else []
    return changed, removed


def _await_state(session, target_state: str, output_chunks: list[str], merged_delta: dict):
    for _ in range(50):
        update = session.awaitUpdate(200)
        if update is None:
            continue
        state = str(update.getState())
        output_chunks.append(str(update.getOutput()))
        changed, _ = _decode_delta(update.getDelta())
        merged_delta.update(changed)
        # Touch all StateUpdate getters used by Interpreter.py so signature drift fails here.
        _ = (
            int(update.getExitCode()),
            update.getMessage(),
            update.getWarnings(),
            int(update.getProgramCounter()),
            int(update.getLine()),
            update.getInstruction(),
            update.getScope(),
        )
        if state == target_state:
            return update
        if bool(update.isTerminal()):
            raise RuntimeError(
                f"Session ended early in state {state} (expected {target_state}): {update.getMessage()}"
            )
    raise RuntimeError(f"Session did not reach state {target_state}")


def _check_thread_detach() -> None:
    # InterpreterWorker detaches its thread through a Java package import, which needs jdk.zipfs.
    errors = []

    def detach():
        try:
            jpype.java.lang.Thread.detach()
        except Exception as error:
            errors.append(error)

    worker = threading.Thread(target=detach)
    worker.start()
    worker.join()
    if errors:
        raise RuntimeError(f"A Python thread cannot use the Java packages: {errors[0]!r}")


def _check_ijvm_session(session_class) -> None:
    if int(session_class.MAX_INPUT_VALUE) < 127:
        raise RuntimeError(f"Unexpected MAX_INPUT_VALUE: {session_class.MAX_INPUT_VALUE}")

    # 1. Step execution + StateDelta decoding + output
    session = session_class.create("ijvm", IJVM_STEP_PROGRAM)
    contexts = [str(c) for c in session.getContexts()]
    if "STACK" not in contexts:
        raise RuntimeError(f"IJVM contexts missing STACK: {contexts}")

    output: list[str] = []
    delta: dict = {}
    session.start(True)
    paused = _await_state(session, "PAUSED", output, delta)
    if int(paused.getLine()) <= 0:
        raise RuntimeError(f"Expected positive source line on PAUSED update, got {paused.getLine()}")

    if not bool(session.step(1)):
        raise RuntimeError("IJVM session.step(1) returned False")
    _await_state(session, "PAUSED", output, delta)
    if "STACK:main().0x8000" not in delta or delta["STACK:main().0x8000"][1] != 65:
        raise RuntimeError(f"Expected STACK:main().0x8000 == 65 in IJVM delta, got: {delta}")

    if not bool(session.step(10)):
        raise RuntimeError("IJVM session.step(10) returned False")
    finished = _await_state(session, "FINISHED", output, delta)
    full_output = "".join(output)
    if int(finished.getExitCode()) != 0 or "A" not in full_output:
        raise RuntimeError(f"IJVM step run failed: exit={finished.getExitCode()}, output={full_output!r}")
    print(f"IJVM step check passed: exit={finished.getExitCode()}, output={full_output!r}")

    # 2. Interactive input (WAITING_INPUT -> feed -> FINISHED)
    in_session = session_class.create("ijvm", IJVM_INPUT_PROGRAM)
    in_output: list[str] = []
    in_session.start(False)
    _await_state(in_session, "WAITING_INPUT", in_output, {})
    if not bool(in_session.feed("Z")):
        raise RuntimeError("IJVM session.feed('Z') returned False")
    in_finished = _await_state(in_session, "FINISHED", in_output, {})
    in_text = "".join(in_output)
    if int(in_finished.getExitCode()) != 0 or "Z" not in in_text:
        raise RuntimeError(f"IJVM input run failed: exit={in_finished.getExitCode()}, output={in_text!r}")
    print("IJVM input check passed")

    # 3. Stop while paused
    stop_session = session_class.create("ijvm", IJVM_STEP_PROGRAM)
    stop_session.start(True)
    _await_state(stop_session, "PAUSED", [], {})
    stop_session.stop()
    _await_state(stop_session, "STOPPED", [], {})
    print("IJVM stop check passed")


def _check_8088_session(session_class) -> None:
    session = session_class.create("8088", ASM8088_STEP_PROGRAM)
    contexts = [str(c) for c in session.getContexts()]
    for expected in ("REGISTERS", "STACK", "MEMORY"):
        if expected not in contexts:
            raise RuntimeError(f"8088 contexts missing {expected}: {contexts}")

    output: list[str] = []
    delta: dict = {}
    session.start(True)
    _await_state(session, "PAUSED", output, delta)

    if not bool(session.step(1)):
        raise RuntimeError("8088 session.step(1) returned False")
    _await_state(session, "PAUSED", output, delta)
    if "REGISTERS:AX.AL" not in delta or delta["REGISTERS:AX.AL"][1] != 42:
        raise RuntimeError(f"Expected REGISTERS:AX.AL == 42 in 8088 delta, got: {delta}")

    if not bool(session.step(20)):
        raise RuntimeError("8088 session.step(20) returned False")
    finished = _await_state(session, "FINISHED", output, delta)
    full_output = "".join(output)
    if int(finished.getExitCode()) != 0 or "42" not in full_output:
        raise RuntimeError(f"8088 step run failed: exit={finished.getExitCode()}, output={full_output!r}")
    print(f"8088 check passed: exit={finished.getExitCode()}, output={full_output!r}")


def _check_analyzers() -> None:
    parse_diagnostics = _load_parse_diagnostics()
    checks = (
        ("ijvm", "xyz.atom7.parser.ijvm.IJVMParserHelper", IJVM_STEP_PROGRAM, IJVM_INVALID_PROGRAM),
        ("8088", "xyz.atom7.parser.asm8088.ASM8088ParserHelper", ASM8088_STEP_PROGRAM, ASM8088_INVALID_PROGRAM),
    )
    for language, class_name, valid_code, invalid_code in checks:
        helper = jpype.JClass(class_name)()

        ok = helper.parseString(valid_code)
        ok_problems = [
            str(p.getFormattedMessage())
            for group in (ok.getParserErrors(), ok.getSemanticErrors(), ok.getSemanticWarnings())
            for p in group
        ]
        if ok_problems:
            raise RuntimeError(f"{language} analyzer reported problems on valid program: {ok_problems}")

        bad = helper.parseString(invalid_code)
        bad_problems = [
            str(p.getFormattedMessage())
            for group in (bad.getParserErrors(), bad.getSemanticErrors())
            for p in group
        ]
        if not bad_problems:
            raise RuntimeError(f"{language} analyzer reported no errors on invalid program")
        formatted = "\n".join(bad_problems)
        diagnostics = parse_diagnostics(formatted)
        if not diagnostics:
            raise RuntimeError(
                f"{language} diagnostic message no longer matches Diagnostics.py format: {formatted!r}"
            )
        print(f"{language} analyzer check passed: {diagnostics[0].message}")


def main() -> int:
    runtime, jar = sys.argv[1], sys.argv[2]
    jvm = next((os.path.join(runtime, *lib) for lib in LIBRARIES if os.path.isfile(os.path.join(runtime, *lib))), None)
    if jvm is None:
        print(f"No JVM library in {runtime}")
        return 1
    os.environ["PATH"] = os.path.join(runtime, "bin") + os.pathsep + os.environ.get("PATH", "")

    jpype.startJVM(*_jvm_arguments(runtime), jvmpath=jvm, classpath=[jar], convertStrings=False)
    version = jpype.JClass("java.lang.System").getProperty("java.version")
    print(f"JVM {version} started from {jvm}")

    try:
        _check_thread_detach()
        session_class = jpype.JClass("xyz.atom7.bridge.DebugSession")
        _check_ijvm_session(session_class)
        _check_8088_session(session_class)
        _check_analyzers()
    except Exception as error:
        print(f"Runtime check failed: {error}", file=sys.stderr)
        return 1

    print("Runtime check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
