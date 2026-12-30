"""Verify runner helpers, env prefixes and PostgreSQL container context."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from quoin_devtools import verify
from quoin_devtools.verify import (
    PostgresDatabase,
    Step,
    StepResult,
    docker_available,
    docker_command,
    extract_postgres_image,
    logical_lines,
    mapped_port,
    parse_env_prefix,
    parse_steps,
    postgres_database,
    read_postgres_image,
    redact_command,
    resolve_executable,
    run_step,
    run_steps,
    validate_digest_pinned_image,
    wait_until_ready,
)

IMAGE = "postgres:19-alpine@sha256:" + "a" * 64


def test_logical_lines_join_continuations_and_drop_blanks() -> None:
    assert logical_lines("one \\\n  two\n\nthree\r\n") == ["one    two", "three"]
    assert logical_lines("one \\\r\n two\r\n") == ["one   two"]
    assert logical_lines("   \n") == []


def test_parse_env_prefix_and_errors() -> None:
    env, argv = parse_env_prefix("A=1 B='two words' C=x=y cmd --flag")
    assert env == {"A": "1", "B": "two words", "C": "x=y"}
    assert argv == ["cmd", "--flag"]
    env, argv = parse_env_prefix('cmd "A=not-prefix"')
    assert env == {}
    assert argv == ["cmd", "A=not-prefix"]
    with pytest.raises(ValueError, match="no executable") as exc:
        parse_env_prefix("API_TOKEN=supersecret")
    assert "supersecret" not in str(exc.value)
    with pytest.raises(ValueError, match="could not parse") as exc:
        parse_env_prefix("API_TOKEN=supersecret 'unterminated")
    assert "supersecret" not in str(exc.value)


def test_redact_command_hides_env_values() -> None:
    assert redact_command("A=secret B='two words' tool --x 1") == "A=*** B=*** tool --x 1"
    assert redact_command("plain cmd --flag") == "plain cmd --flag"
    assert redact_command("bad 'unterminated") == "<unparseable command>"


def test_resolve_executable(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_which(name: str) -> str | None:
        calls.append(name)
        return "/resolved/tool" if name == "tool" else None

    monkeypatch.setattr(verify.shutil, "which", fake_which)
    assert resolve_executable(["tool", "arg"]) == ["/resolved/tool", "arg"]
    assert resolve_executable(["absent"]) == ["absent"]
    assert calls == ["tool", "absent"]
    with pytest.raises(ValueError):
        resolve_executable([])


def test_step_and_parse_steps() -> None:
    two = Step.from_entry(("Lint", "cmd"))
    assert two == Step(name="Lint", command="cmd", cwd="")
    three = Step.from_entry(("Web", "web", "pnpm lint"))
    assert three == Step(name="Web", command="pnpm lint", cwd="web")
    assert parse_steps([("A", "x"), ("B", "web", "y")]) == [
        Step(name="A", command="x"),
        Step(name="B", command="y", cwd="web"),
    ]
    assert StepResult("A", 0).ok
    assert not StepResult("A", 2).ok
    with pytest.raises(ValueError, match="2 or 3"):
        Step.from_entry(("only",))


def test_run_step_success_env_prefix_cwd_and_multiline(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    def fake_run(argv: list[str], *, cwd: Path, env: dict[str, str]) -> Any:
        calls.append({"argv": argv, "cwd": cwd, "env": env})
        return SimpleNamespace(returncode=0)

    echoes: list[str] = []
    result = run_step(
        Step("Multi", "A=1 tool one\n tool two", "sub"),
        root=tmp_path,
        env={"KEEP": "yes", "A": "old"},
        echo=echoes.append,
        runner=fake_run,
    )
    assert result == StepResult("Multi", 0)
    assert len(calls) == 2
    assert calls[0]["argv"][0] == verify.shutil.which("tool") or calls[0]["argv"][0] == "tool"
    assert calls[0]["cwd"] == tmp_path / "sub"
    assert calls[0]["env"] == {"KEEP": "yes", "A": "1"}
    assert calls[1]["env"]["A"] == "old"
    assert echoes[0] == "==> Multi"
    assert "$ A=*** tool one" in echoes[1]


def test_run_step_stops_at_first_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], *, cwd: Path, env: dict[str, str]) -> Any:
        calls.append(argv)
        return SimpleNamespace(returncode=3)

    result = run_step(
        Step("Fails", "one\ntwo"),
        root=Path("."),
        env={},
        echo=lambda _: None,
        runner=fake_run,
    )
    assert result.returncode == 3
    assert len(calls) == 1
    assert "FAILED (3): Fails" in capsys.readouterr().err


def test_run_steps_stop_on_failure_switch() -> None:
    def fake_run(argv: list[str], *, cwd: Path, env: dict[str, str]) -> Any:
        return SimpleNamespace(returncode=1 if argv[0] == "bad" else 0)

    steps = [Step("one", "bad"), Step("two", "ok")]
    stopped = run_steps(steps, env={}, echo=lambda _: None, runner=fake_run)
    assert [result.name for result in stopped] == ["one"]
    continued = run_steps(
        steps, env={}, echo=lambda _: None, runner=fake_run, stop_on_failure=False
    )
    assert [result.returncode for result in continued] == [1, 0]


def test_postgres_image_helpers(tmp_path: Path) -> None:
    text = "services:\n  db:\n    image: postgres:19-alpine@sha256:" + "b" * 64 + "\n"
    expected = "postgres:19-alpine@sha256:" + "b" * 64
    assert extract_postgres_image(text) == expected
    path = tmp_path / "compose.yaml"
    path.write_text(text, encoding="utf-8")
    assert read_postgres_image(path) == expected
    with pytest.raises(ValueError, match="no digest-pinned"):
        extract_postgres_image("image: postgres:19-alpine")
    assert validate_digest_pinned_image(IMAGE) == IMAGE
    with pytest.raises(ValueError, match="digest-pinned"):
        validate_digest_pinned_image("postgres:19-alpine")


def test_docker_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify.shutil, "which", lambda name: None)
    assert docker_command() is None
    assert docker_available() is False

    monkeypatch.setattr(verify.shutil, "which", lambda name: "/bin/docker")
    assert docker_command() == "/bin/docker"
    assert docker_available(runner=lambda *a, **k: SimpleNamespace(returncode=0))
    assert not docker_available(runner=lambda *a, **k: SimpleNamespace(returncode=1))
    assert docker_available("/custom/docker", runner=lambda *a, **k: SimpleNamespace(returncode=0))


def test_mapped_port_retries_and_failures() -> None:
    outputs = [
        SimpleNamespace(returncode=1, stdout=""),
        SimpleNamespace(returncode=0, stdout="127.0.0.1:5432\n127.0.0.1:49153\n"),
    ]
    sleeps: list[float] = []

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        assert argv[1] == "port"
        return outputs.pop(0)

    assert mapped_port("docker", "c", runner=fake_run, sleep=sleeps.append) == 49153
    assert sleeps == [0.25]
    with pytest.raises(RuntimeError, match="could not determine"):
        mapped_port(
            "docker",
            "c",
            attempts=2,
            runner=lambda *a, **k: SimpleNamespace(returncode=1, stdout=""),
            sleep=lambda _: None,
        )


def test_wait_until_ready_success_exit_and_timeout() -> None:
    def ready_run(argv: list[str], **kwargs: Any) -> Any:
        assert "pg_isready" in argv
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    wait_until_ready(
        "docker",
        "c",
        user="u",
        database="d",
        runner=ready_run,
        clock=lambda: 0.0,
        timeout=10,
    )

    def exited_run(argv: list[str], **kwargs: Any) -> Any:
        if "pg_isready" in argv:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if "inspect" in argv:
            return SimpleNamespace(returncode=0, stdout="false\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="log-out\n", stderr="err-out\n")

    with pytest.raises(RuntimeError, match="exited before it was ready") as exc:
        wait_until_ready(
            "docker", "c", user="u", database="d", runner=exited_run, clock=lambda: 0.0
        )
    assert "log-out" in str(exc.value) and "err-out" in str(exc.value)

    calls = 0

    def timeout_run(argv: list[str], **kwargs: Any) -> Any:
        nonlocal calls
        if "pg_isready" in argv:
            calls += 1
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="true\n", stderr="")

    ticks = iter([0.0, 0.0, 11.0])
    with pytest.raises(RuntimeError, match="did not become ready"):
        wait_until_ready(
            "docker",
            "c",
            user="u",
            database="d",
            timeout=10,
            runner=timeout_run,
            clock=lambda: next(ticks),
            sleep=lambda _: None,
        )
    assert calls == 1


def test_run_step_echo_redacts_env_prefix_secret() -> None:
    echoes: list[str] = []
    result = run_step(
        Step("Secret", "API_TOKEN=supersecret tool arg"),
        env={},
        echo=echoes.append,
        runner=lambda *a, **k: SimpleNamespace(returncode=0),
    )
    assert result.ok
    joined = "\n".join(echoes)
    assert "supersecret" not in joined
    assert "API_TOKEN=***" in joined


def test_postgres_database_from_url_and_url_property() -> None:
    db = PostgresDatabase.from_url(
        "postgresql+asyncpg://us%40er:p%2Fw@db.internal:5433/app_db?sslmode=disable"
    )
    assert db.user == "us@er"
    assert db.password == "p/w"
    assert db.host == "db.internal"
    assert db.port == 5433
    assert db.database == "app_db"
    assert db.url == ("postgresql+asyncpg://us%40er:p%2Fw@db.internal:5433/app_db?sslmode=disable")
    assert "p/w" not in repr(db)
    default_port = PostgresDatabase.from_url("postgresql://user@host/db")
    assert default_port.port == 5432
    assert default_port.password == ""
    assert "a_secret" not in repr(PostgresDatabase("h", 1, "u", "d", "a_secret", "postgresql"))
    assert PostgresDatabase("h", 2, "u", "d", "", "postgresql").url == ("postgresql://u@h:2/d")
    assert PostgresDatabase("h", 2, "", "d", "", "postgresql").url == ("postgresql://h:2/d")
    assert PostgresDatabase("h", 2, "", "d", "", "postgresql", "x=1").url == (
        "postgresql://h:2/d?x=1"
    )
    with pytest.raises(ValueError, match="must be a PostgreSQL URL"):
        PostgresDatabase.from_url("mysql://u@h/d")
    with pytest.raises(ValueError, match="invalid PostgreSQL URL port"):
        PostgresDatabase.from_url("postgresql://u@h:notaport/d")
    for bad in (
        "postgresfoo://user:supersecret@host/db",
        "mysql://user:supersecret@host/db",
        "supersecret-without-scheme",
    ):
        with pytest.raises(ValueError) as exc:
            PostgresDatabase.from_url(bad)
        assert "supersecret" not in str(exc.value)
        assert "user@" not in str(exc.value)


def test_postgres_database_uses_configured_env_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_DB_URL", "postgres://u:p@127.0.0.1:5432/x_test")
    echoes: list[str] = []
    with postgres_database(IMAGE, env_var="TEST_DB_URL", echo=echoes.append) as database:
        assert database.url == "postgres://u:p@127.0.0.1:5432/x_test"
        assert database.database == "x_test"
    assert echoes == ["==> Test database: using TEST_DB_URL from the environment"]


def test_postgres_database_missing_docker_and_invalid_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TEST_DB_URL", raising=False)
    monkeypatch.setattr(verify, "docker_command", lambda: None)
    with pytest.raises(RuntimeError, match="TEST_DB_URL is not set and Docker"):
        with postgres_database(IMAGE, env_var="TEST_DB_URL", echo=lambda _: None):
            pytest.fail("should not enter")
    with pytest.raises(RuntimeError, match="Docker is not available"):
        with postgres_database(IMAGE, echo=lambda _: None):
            pass
    with pytest.raises(ValueError, match="digest-pinned"):
        with postgres_database("postgres:19-alpine", echo=lambda _: None):
            pass
    monkeypatch.setenv("TEST_DB_URL", "mysql://u@h/db")
    with pytest.raises(ValueError, match="must be a PostgreSQL URL") as exc:
        with postgres_database(IMAGE, env_var="TEST_DB_URL", echo=lambda _: None):
            pass
    assert "supersecret" not in str(exc.value)


def _fake_docker(
    calls: list[list[str]],
    *,
    envs: list[Any] | None = None,
    run_code: int = 0,
    run_stderr: str = "",
    port_output: str = "127.0.0.1:49153\n",
    ready: bool = True,
) -> Any:
    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        calls.append(list(argv))
        if envs is not None:
            envs.append(kwargs.get("env"))
        if argv[1] == "info":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if argv[1] == "run":
            return SimpleNamespace(returncode=run_code, stdout="", stderr=run_stderr)
        if argv[1] == "port":
            return SimpleNamespace(returncode=0, stdout=port_output, stderr="")
        if argv[1] == "exec":
            return SimpleNamespace(returncode=0 if ready else 1, stdout="", stderr="")
        if argv[1] == "inspect":
            return SimpleNamespace(returncode=0, stdout="false", stderr="")
        if argv[1] == "logs":
            return SimpleNamespace(returncode=0, stdout="boom", stderr="")
        if argv[1] == "rm":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"unexpected docker argv {argv}")

    return fake_run


def test_postgres_database_provisions_and_removes_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TEST_DB_URL", raising=False)
    calls: list[list[str]] = []
    echoes: list[str] = []
    with postgres_database(
        IMAGE,
        user="app",
        database="app_test",
        scheme="postgresql+asyncpg",
        env_var="TEST_DB_URL",
        container_prefix="app-test-postgres",
        docker="docker",
        runner=_fake_docker(calls),
        sleep=lambda _: None,
        clock=lambda: 0.0,
        echo=echoes.append,
    ) as database:
        assert database.host == "127.0.0.1"
        assert database.port == 49153
        assert database.user == "app"
        assert database.database == "app_test"
        assert database.scheme == "postgresql+asyncpg"
        assert database.password
        assert database.url.startswith("postgresql+asyncpg://app:")
        assert database.url.endswith("@127.0.0.1:49153/app_test")
        assert database.url != "configured"
    kinds = [call[1] for call in calls]
    assert kinds == ["info", "run", "port", "exec", "rm"]
    run_call = calls[1]
    assert "POSTGRES_USER=app" in run_call
    assert "POSTGRES_DB=app_test" in run_call
    assert run_call[-1] == IMAGE
    assert any("starting a throwaway" in line for line in echoes)
    assert any("ready on 127.0.0.1:49153" in line for line in echoes)
    assert any("removing container app-test-postgres-" in line for line in echoes)


def test_postgres_database_start_failure_and_readiness_failure_cleanup() -> None:
    calls: list[list[str]] = []
    with pytest.raises(RuntimeError, match="could not start") as exc:
        with postgres_database(
            IMAGE,
            docker="docker",
            runner=_fake_docker(calls, run_code=1, run_stderr="no daemon"),
            echo=lambda _: None,
        ):
            pass
    assert "no daemon" in str(exc.value)
    assert [call[1] for call in calls] == ["info", "run"]

    calls = []
    with pytest.raises(RuntimeError, match="exited before it was ready"):
        with postgres_database(
            IMAGE,
            docker="docker",
            runner=_fake_docker(calls, ready=False),
            sleep=lambda _: None,
            clock=lambda: 0.0,
            echo=lambda _: None,
        ):
            pass
    assert calls[-1][1] == "rm"


def test_postgres_database_uses_environment_without_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_DB_URL", "postgresql://u:p@127.0.0.1:5432/x_test")
    monkeypatch.setattr(verify, "docker_command", lambda: None)
    with postgres_database(IMAGE, env_var="TEST_DB_URL", echo=lambda _: None) as db:
        assert db.port == 5432


def test_postgres_database_padded_image_and_password_via_env() -> None:
    calls: list[list[str]] = []
    envs: list[Any] = []
    echoes: list[str] = []
    with postgres_database(
        f"  {IMAGE}  ",
        user="app",
        database="app_test",
        docker="docker",
        runner=_fake_docker(calls, envs=envs),
        sleep=lambda _: None,
        clock=lambda: 0.0,
        echo=echoes.append,
    ) as database:
        password = database.password
        assert password
        assert database.url.endswith(f":{database.port}/app_test")
    run_call = calls[1]
    assert run_call[-1] == IMAGE
    assert f"POSTGRES_PASSWORD={password}" not in run_call
    assert "POSTGRES_PASSWORD" in run_call
    run_env = envs[1]
    assert isinstance(run_env, dict)
    assert run_env["POSTGRES_PASSWORD"] == password
    assert all(IMAGE in line for line in echoes if "starting a throwaway" in line)
