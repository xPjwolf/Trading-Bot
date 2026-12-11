"""Starts one guarded Python target (Phase 7, PR B1). Standard library only at top level. NOT an entry point by hand.

    [python, tests/_guard/bootstrap.py, <absolute target.py>, <target args...>]

In order: (1) check its own arguments; (2) make sys.argv / sys.path[0] look exactly like a normal start of the target;
(3) load tests/_isolation.py by its fixed path next to this folder and activate the guard (token + synthetic root,
live_guard says DEV, audit hook installed and self-tested, proof file written). Any failure, including the guard
module failing to load, prints one line "test guard failed to activate: <reason>" and ends the process with exit
97 BEFORE the target is read. (4) Only then is the target run as __main__."""
import os
import sys


def _fail(reason):
    try:
        sys.stderr.write(f"test guard failed to activate: {reason}\n")
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(97)


def main():
    argv = sys.argv[1:]
    if not argv:
        _fail("no target script given")
    target = argv[0]
    if not os.path.isabs(target):
        _fail("the target script path is not absolute")
    if not os.path.normcase(target).endswith(".py"):
        _fail("the target is not a .py file")
    sys.argv = [target] + argv[1:]
    sys.path[0] = os.path.dirname(target)
    try:
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        spec = importlib.util.spec_from_file_location("_isolation", os.path.join(os.path.dirname(here),
                                                                                 "_isolation.py"))
        if spec is None or spec.loader is None:
            raise ImportError("the guard module could not be found")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_isolation"] = mod
        spec.loader.exec_module(mod)
        mod.activate_child(target, argv[1:])
    except BaseException as e:                       # includes ImportError, SyntaxError and SystemExit
        _fail(f"{type(e).__name__}: {e}")
    import runpy
    runpy.run_path(target, run_name="__main__")


main()
