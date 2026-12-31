# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.

"""The v1 Session enters an Environment with a Step's ``ENV_PARAMS`` values.

The values travel in the symbol table given as ``resolved_symtab``, as the
Step's ``environment_parameters_for(...)``'s ``environment_symbol_table``
writes them: ``Env.RawParam.<name>`` for every value and ``Env.Param.<name>`` for
every value that is not a PATH or LIST[PATH]. The Rust session binds
``Env.Param.<name>`` of a PATH value path-mapped, until the Environment is
exited. The pure-Python ``openjd.sessions.Session`` has no ENV_PARAMS.
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import pytest

from openjd.expr import SerializedSymbolTable
from openjd.model._v1 import create_job, decode_environment_template, decode_job_template
from openjd.model._v1.job import Document
from openjd.model._v1.template import AttachedEnvironmentTemplate
from openjd.sessions._v1 import (
    ActionState,
    ActionStatus,
    PathFormat,
    PathMappingRule,
    Session,
    SessionCallbackType,
    SessionRuntimeError,
    SessionState,
)

_EXTS = ["EXPR", "ENV_PARAMS"]


def _writer(out: Path, *fields: str) -> dict[str, Any]:
    """An action that appends ``fields``, joined by ``|``, as a line of ``out``."""
    code = "import sys; open(sys.argv[1], 'a').write('|'.join(sys.argv[2:]) + '\\n')"
    return {"command": sys.executable, "args": ["-c", code, str(out), *fields]}


def _run_until_ready(session: Session, timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    while session.state == SessionState.RUNNING and time.time() < deadline:
        time.sleep(0.05)
    assert session.state != SessionState.RUNNING, "action did not finish in time"


def _assert_succeeded(session: Session) -> None:
    status = session.action_status
    assert status is not None
    assert (status.state, status.fail_message) == (ActionState.SUCCESS, None)


def _job(out: Path, environment_templates: Any = None) -> Any:
    template = {
        "specificationVersion": "jobtemplate-2023-09",
        "extensions": _EXTS,
        "name": "J",
        "jobEnvironments": [
            {
                "name": "Lic",
                "activation": "ON_REQUEST",
                "envParameterDefinitions": [
                    {"name": "Seats", "type": "INT", "default": 1},
                    {"name": "Dir", "type": "PATH", "default": "/src/a"},
                    {"name": "Dirs", "type": "LIST[PATH]", "default": ["/src/b", "/other/c"]},
                ],
                "script": {
                    "actions": {
                        "onEnter": _writer(
                            out,
                            "enter",
                            "{{Env.Param.Seats}}",
                            "{{Env.Param.Dir}}",
                            "{{Env.RawParam.Dir}}",
                            "{{Env.Param.Dirs.join(',')}}",
                            "{{Env.RawParam.Dirs.join(',')}}",
                        ),
                        "onExit": _writer(out, "exit", "{{Env.Param.Seats}}"),
                    }
                },
            },
            {"name": "Other", "variables": {"A": "b"}},
        ],
        "steps": [
            {
                "name": n,
                "dependencies": [{"environment": "Lic", "parameters": {"Seats": seats}}],
                "script": {"actions": {"onRun": {"command": sys.executable, "args": ["-c", ""]}}},
            }
            for n, seats in [("A", 4), ("B", 4), ("C", 8)]
        ],
    }
    return create_job(
        job_template=decode_job_template(template=template, supported_extensions=_EXTS),
        job_parameter_values={},
        environment_templates=environment_templates,
    )


def _session(tmp_path: Path, callback: Optional[SessionCallbackType] = None) -> Session:
    return Session(
        session_id=uuid.uuid4().hex,
        job_parameter_values={},
        session_root_directory=tmp_path,
        callback=callback,
        path_mapping_rules=[
            PathMappingRule(
                source_path_format=PathFormat.POSIX, source_path="/src", destination_path="/dst"
            )
        ],
    )


def _entered_table(job: Any, document: Document, environment: int) -> SerializedSymbolTable:
    """The symbol table the first Step enters Job Environment ``environment`` with."""
    env = job.job_environments[environment]
    values = job.steps[0].environment_parameters_for(document=document, environment=env.name)
    assert values is not None
    return values.environment_symbol_table(base=env.resolved_symtab)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX source paths map to POSIX paths")
def test_the_values_are_bound_until_the_environment_is_exited(tmp_path: Path) -> None:
    out = tmp_path / "out.txt"
    job = _job(out)
    table = _entered_table(job, Document.job_template(), 0)
    with _session(tmp_path) as session:
        identifier = session.enter_environment(
            environment=job.job_environments[0], resolved_symtab=table
        )
        _run_until_ready(session)
        _assert_succeeded(session)
        session.exit_environment(identifier=identifier)
        _run_until_ready(session)
        _assert_succeeded(session)
    # Env.Param maps the PATH value and each LIST[PATH] element and
    # Env.RawParam does not, and onExit sees the values the Environment was
    # entered with.
    assert out.read_text() == ("enter|4|/dst/a|/src/a|/dst/b,/other/c|/src/b,/other/c\nexit|4\n")


def test_path_values_are_mapped_to_the_hosts_path_format(tmp_path: Path) -> None:
    # The test above maps to a POSIX destination, so it skips on Windows.
    # Here the destination is in the host's format, as openjd-sessions' own
    # portable tests choose it, so the same mapping of Env.Param and the raw
    # Env.RawParam run on every platform.
    windows = sys.platform == "win32"
    destination = "C:\\dst" if windows else "/dst"
    mapped_a, mapped_b = ("C:\\dst\\a", "C:\\dst\\b") if windows else ("/dst/a", "/dst/b")
    out = tmp_path / "out.txt"
    job = _job(out)
    table = SerializedSymbolTable.from_json_str(
        json.dumps(
            [
                {"name": "Env.Param.Seats", "type": "int", "value": "4"},
                {"name": "Env.RawParam.Dir", "type": "string", "value": "/src/a"},
                {"name": "Env.RawParam.Dirs", "type": "list[string]", "value": ["/src/b"]},
                {"name": "Env.RawParam.Seats", "type": "int", "value": "4"},
            ]
        )
    )
    with Session(
        session_id=uuid.uuid4().hex,
        job_parameter_values={},
        session_root_directory=tmp_path,
        path_mapping_rules=[
            PathMappingRule(
                source_path_format=PathFormat.POSIX,
                source_path="/src",
                destination_path=destination,
            )
        ],
    ) as session:
        session.enter_environment(environment=job.job_environments[0], resolved_symtab=table)
        _run_until_ready(session)
        _assert_succeeded(session)
    assert out.read_text() == f"enter|4|{mapped_a}|/src/a|{mapped_b}|/src/b\n"


def test_exit_ignores_the_values_in_its_own_symbol_table(tmp_path: Path) -> None:
    out = tmp_path / "out.txt"
    job = _job(out)
    table = _entered_table(job, Document.job_template(), 0)
    exit_table = SerializedSymbolTable.from_json_str(
        json.dumps(
            [
                {"name": "Env.Param.Seats", "type": "int", "value": "99"},
                {"name": "Env.RawParam.Seats", "type": "int", "value": "99"},
            ]
        )
    )
    with _session(tmp_path) as session:
        identifier = session.enter_environment(
            environment=job.job_environments[0], resolved_symtab=table
        )
        _run_until_ready(session)
        _assert_succeeded(session)
        session.exit_environment(identifier=identifier, resolved_symtab=exit_table)
        _run_until_ready(session)
        _assert_succeeded(session)
    assert out.read_text().splitlines()[-1] == "exit|4"


def test_exit_resolves_against_its_own_symbol_table(tmp_path: Path) -> None:
    # exit_environment forwards its resolved_symtab: onExit resolves against
    # it when one is given, and against the enter-time symbol table otherwise.
    out = tmp_path / "out.txt"
    template = {
        "specificationVersion": "jobtemplate-2023-09",
        "name": "J",
        "parameterDefinitions": [{"name": "P", "type": "STRING", "default": "J"}],
        "jobEnvironments": [
            {
                "name": "E",
                "script": {
                    "actions": {
                        "onEnter": _writer(out, "enter", "{{Param.P}}"),
                        "onExit": _writer(out, "exit", "{{Param.P}}"),
                    }
                },
            }
        ],
        "steps": [
            {
                "name": "S",
                "script": {"actions": {"onRun": {"command": sys.executable, "args": ["-c", ""]}}},
            }
        ],
    }
    job = create_job(job_template=decode_job_template(template=template), job_parameter_values={})
    [environment] = job.job_environments
    exit_table = SerializedSymbolTable.from_json_str(
        json.dumps([{"name": "Param.P", "type": "string", "value": "K"}])
    )
    with _session(tmp_path) as session:
        for symtab in (exit_table, None):
            identifier = session.enter_environment(
                environment=environment, resolved_symtab=environment.resolved_symtab
            )
            _run_until_ready(session)
            _assert_succeeded(session)
            session.exit_environment(identifier=identifier, resolved_symtab=symtab)
            _run_until_ready(session)
            _assert_succeeded(session)
    assert out.read_text() == "enter|J\nexit|K\nenter|J\nexit|J\n"


def test_steps_that_can_share_a_session_and_one_that_cannot(tmp_path: Path) -> None:
    """A scheduler runs Tasks of two Steps in one Session without exiting and
    entering the Job Environments between them only when both checks hold."""
    a, b, c = _job(tmp_path / "out.txt").steps
    assert a.enters_same_job_environments(b) and a.environment_parameters_equal(b)
    assert a.enters_same_job_environments(c) and not a.environment_parameters_equal(c)


def test_an_attached_environment_is_entered_with_its_values(tmp_path: Path) -> None:
    out = tmp_path / "out.txt"
    conda = decode_environment_template(
        template={
            "specificationVersion": "environment-2023-09",
            "extensions": _EXTS,
            "environment": {
                "name": "Conda",
                "envParameterDefinitions": [
                    {"name": "Pkgs", "type": "LIST[STRING]", "default": ["numpy", "scipy"]}
                ],
                "script": {
                    "actions": {"onEnter": _writer(out, "conda", "{{ Env.Param.Pkgs.join(' ') }}")}
                },
            },
        },
        supported_extensions=_EXTS,
    )
    job = _job(
        out, environment_templates=[AttachedEnvironmentTemplate(template=conda, label="conda.yaml")]
    )
    document = Document.environment_template(index=0, label="conda.yaml")
    assert job.job_environment_documents[0] == document
    table = _entered_table(job, document, 0)
    with _session(tmp_path) as session:
        session.enter_environment(environment=job.job_environments[0], resolved_symtab=table)
        _run_until_ready(session)
        _assert_succeeded(session)
    assert out.read_text() == "conda|numpy scipy\n"


def test_without_values_an_action_that_reads_one_fails(tmp_path: Path) -> None:
    job = _job(tmp_path / "out.txt")
    with _session(tmp_path) as session:
        session.enter_environment(
            environment=job.job_environments[0],
            resolved_symtab=job.job_environments[0].resolved_symtab,
        )
        _run_until_ready(session)
        status = session.action_status
        assert status is not None
        assert status.state == ActionState.FAILED
        assert status.fail_message == (
            "Failed to resolve argument: Undefined variable: 'Env.Param.Seats'.\n"
            "  Env.Param.Seats\n"
            "  ~~~~~~~~~~^~~~~"
        )


def test_enter_environment_and_run_task_require_a_symbol_table(tmp_path: Path) -> None:
    job = _job(tmp_path / "out.txt")
    with _session(tmp_path) as session:
        with pytest.raises(TypeError) as excinfo:
            session.enter_environment(environment=job.job_environments[0])  # type: ignore[call-arg]
        assert str(excinfo.value) == (
            "Session.enter_environment() missing 1 required keyword-only argument: "
            "'resolved_symtab'"
        )
        with pytest.raises(TypeError) as excinfo:
            session.run_task(  # type: ignore[call-arg]
                step_script=job.steps[0].script, task_parameter_values={}
            )
        assert str(excinfo.value) == (
            "Session.run_task() missing 1 required keyword-only argument: 'resolved_symtab'"
        )
        assert session.environments_entered == ()


def test_run_task_refuses_a_symbol_table_with_environment_parameter_entries(
    tmp_path: Path,
) -> None:
    # An Environment's entered symbol table passed in place of the Step's:
    # openjd-sessions refuses it before the action starts, naming the first
    # Env.* entry, and nothing changes: no callback fires and the status is
    # still the previous Task's.
    out = tmp_path / "out.txt"
    job = _job(out)
    table = _entered_table(job, Document.job_template(), 0)
    script = job.steps[0].script
    callbacks: list[ActionStatus] = []
    with _session(tmp_path, lambda _id, status: callbacks.append(status)) as session:
        session.run_task(
            step_script=script,
            task_parameter_values={},
            resolved_symtab=job.steps[0].resolved_symtab,
        )
        _run_until_ready(session)
        _assert_succeeded(session)
        # The wrapper reports the action's end from its own polling thread,
        # which can run after the session is READY and can report SUCCESS
        # twice when the action ends between its two reads. Wait for a
        # SUCCESS, then for no new callback over several of its 50 ms poll
        # periods, before taking `before`.
        deadline = time.time() + 30
        while not (callbacks and callbacks[-1].state == ActionState.SUCCESS):
            assert time.time() < deadline, "no SUCCESS callback within 30s"
            time.sleep(0.01)
        seen = len(callbacks)
        quiet_since = time.time()
        while time.time() - quiet_since < 0.3:
            assert time.time() < deadline, "callbacks did not settle within 30s"
            if len(callbacks) != seen:
                seen, quiet_since = len(callbacks), time.time()
            time.sleep(0.01)
        before = (session.action_status, len(callbacks))
        with pytest.raises(SessionRuntimeError) as excinfo:
            session.run_task(step_script=script, task_parameter_values={}, resolved_symtab=table)
        assert str(excinfo.value) == (
            "The symbol table for a Task contains the Environment parameter symbol "
            "'Env.Param.Seats'; a Task's symbol table must not contain Env.Param.* or "
            "Env.RawParam.* entries."
        )
        assert session.state == SessionState.READY
        assert (session.action_status, len(callbacks)) == before


def _entry(prefix: str, name: str, type_: str, value: Any) -> dict[str, Any]:
    return {"name": f"Env.{prefix}.{name}", "type": type_, "value": value}


@pytest.mark.parametrize(
    "entries, message",
    [
        pytest.param(
            [
                _entry("RawParam", "Seats", "int", "1"),
                _entry("RawParam", "Seats", "int", "2"),
                _entry("Param", "Seats", "int", "1"),
            ],
            "Environment 'Lic': invalid Environment parameter values: 'Env.RawParam.Seats' "
            "appears more than once.",
            id="repeated",
        ),
        pytest.param(
            [_entry("RawParam", "Seats", "int", "four"), _entry("Param", "Seats", "int", "four")],
            "Environment 'Lic': invalid Environment parameter values: 'Env.RawParam.Seats': "
            "Cannot convert 'four' to int: invalid digit found in string.",
            id="value-not-of-its-type",
        ),
        pytest.param(
            [_entry("RawParam", "Dir", "string", "/src/a"), _entry("Param", "Dir", "path", "/a")],
            "Environment 'Lic': invalid Environment parameter values: 'Env.Param.Dir' has type "
            "'path'; a PATH or LIST[PATH] value is sent only as 'Env.RawParam.Dir', a string or "
            "a list[string], and the Session path-maps it.",
            id="param-typed-path",
        ),
        pytest.param(
            [_entry("RawParam", "Dir", "string", "/src/" + "a" * 32_769)],
            "Failed to apply path mapping to Env.Param.Dir: the path is 32774 bytes long, more "
            "than the limit of 32768 bytes",
            id="path-too-long",
        ),
    ],
)
def test_entries_that_cannot_be_bound_are_refused(
    tmp_path: Path, entries: Any, message: str
) -> None:
    # openjd-sessions checks the form of the entries, not the values against
    # the parameter definitions, and refuses before anything is recorded:
    # no Environment is entered, no action starts and no callback fires.
    job = _job(tmp_path / "out.txt")
    table = SerializedSymbolTable.from_json_str(json.dumps(entries))
    callbacks: list[ActionStatus] = []
    with _session(tmp_path, lambda _id, status: callbacks.append(status)) as session:
        with pytest.raises(SessionRuntimeError) as excinfo:
            session.enter_environment(environment=job.job_environments[0], resolved_symtab=table)
        assert str(excinfo.value) == message
        assert session.environments_entered == ()
        assert session.state == SessionState.READY
        assert session.action_status is None
        assert callbacks == []


def test_enter_environment_takes_no_parameters_argument(tmp_path: Path) -> None:
    job = _job(tmp_path / "out.txt")
    with _session(tmp_path) as session:
        with pytest.raises(TypeError) as excinfo:
            session.enter_environment(  # type: ignore[call-arg]
                environment=job.job_environments[0],
                parameters=None,
                resolved_symtab=job.job_environments[0].resolved_symtab,
            )
        assert str(excinfo.value) == (
            "Session.enter_environment() got an unexpected keyword argument 'parameters'"
        )
        assert not hasattr(session, "environment_parameters")
