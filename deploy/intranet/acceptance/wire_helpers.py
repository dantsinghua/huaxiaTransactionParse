"""Shared local Docker/process helpers for intranet acceptance integration scripts."""
import os
import re
import secrets
import subprocess
import time

DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]


class Failed(Exception):
    pass


def call(argv, *, timeout=20, env=None, data=None, check=True):
    p = subprocess.run(
        argv,
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )
    if check and p.returncode:
        raise Failed("COMMAND_FAILED")
    return p.stdout.strip(), p.returncode


def wait_for(label, probe, seconds=45, processes=()):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if any(p.poll() is not None for p in processes):
            raise Failed(label + "_PROCESS_EXITED")
        value = probe()
        if value:
            return value
        time.sleep(0.35)
    raise Failed(label + "_TIMEOUT")


def finish_linux(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def owned_mysql(stack, image):
    run_id = secrets.token_hex(12)
    name = "hx-wire-" + run_id
    password = secrets.token_hex(20)
    creds = dict(os.environ, MYSQL_ROOT_PASSWORD=secrets.token_hex(24), MYSQL_PASSWORD=password)
    label = "huaxia.acceptance"

    def cleanup():
        value, code = call(
            DOCKER + ["container", "inspect", "--format", '{{index .Config.Labels "' + label + '"}}', name],
            check=False,
        )
        if not code and value == run_id:
            call(DOCKER + ["rm", "-f", name])
        elif code:
            present, _ = call(DOCKER + ["ps", "-a", "--filter", "name=^/" + name + "$", "-q"])
            if present:
                raise Failed("MYSQL_CLEANUP_UNCONFIRMED")
        else:
            raise Failed("MYSQL_CONTAINER_IDENTITY_CHANGED")

    stack.callback(cleanup)
    call(
        DOCKER
        + [
            "run", "-d", "--rm", "--pull=never", "--name", name, "--label", label + "=" + run_id,
            "--tmpfs", "/var/lib/mysql:rw,size=1g", "-p", "127.0.0.1::3306/tcp",
            "-e", "MYSQL_ROOT_PASSWORD", "-e", "MYSQL_PASSWORD", "-e", "MYSQL_DATABASE=hx_wire",
            "-e", "MYSQL_USER=hx_wire", image,
        ],
        env=creds,
        timeout=45,
    )

    def sql(statement):
        return call(
            DOCKER
            + [
                "exec", "-i", "-e", "MYSQL_PWD", name, "mysql", "--protocol=tcp",
                "-h127.0.0.1", "-uhx_wire", "--batch", "--skip-column-names", "hx_wire",
            ],
            data=statement,
            env=dict(os.environ, MYSQL_PWD=password),
            check=False,
        )

    wait_for("MYSQL", lambda: sql("SELECT 1")[0] == "1", seconds=120)
    published, _ = call(DOCKER + ["port", name, "3306/tcp"])
    if not re.fullmatch(r"127\.0\.0\.1:\d+", published):
        raise Failed("MYSQL_PORT_MAPPING")
    return (
        dict(
            MYSQL_HOST="127.0.0.1",
            MYSQL_PORT=published.split(":")[1],
            MYSQL_USER="hx_wire",
            MYSQL_DATABASE="hx_wire",
            MYSQL_PASSWORD=password,
        ),
        sql,
    )
