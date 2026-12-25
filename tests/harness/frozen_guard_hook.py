"""PyInstaller runtime hook for test builds of the SpinDoctor EXEs (never a release).

A frozen EXE ignores ``PYTHONPATH``, so the harness's ``sitecustomize`` guard
(no network, no programs, no ``os.startfile``) can't load the way it does for
``python -m``. Built with ``SPINDOCTOR_BUILD_RUNTIME_HOOK`` pointing here, the
EXE runs the guard file named by ``SPINDOCTOR_HARNESS_GUARD`` before SpinDoctor
starts; without that variable it does nothing.
"""
import os

_guard = os.environ.get("SPINDOCTOR_HARNESS_GUARD", "")
if _guard and os.path.isfile(_guard):
    with open(_guard, encoding="utf-8") as _fh:
        exec(compile(_fh.read(), _guard, "exec"), {"__name__": "sitecustomize"})
