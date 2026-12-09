"""Bounded local integration of the two actual offline delivery archives."""

import argparse, os, json, uuid, hashlib, tarfile, zipfile, tempfile, secrets, subprocess, time, sys, socket, sqlite3, ssl, http.client
from pathlib import Path
from contextlib import ExitStack, closing
from datetime import datetime, timezone

root = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(root / "deploy/intranet/acceptance"))
import wire_helpers as wire


def make_ca(pki, name):
    cmd(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-days",
            "2",
            "-subj",
            "/CN=" + name,
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-keyout",
            pki / (name + ".key"),
            "-out",
            pki / (name + ".pem"),
        ]
    )


def make_leaf(pki, name, issuer, serial, usage, host=None):
    cmd(
        [
            "openssl",
            "req",
            "-new",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-subj",
            "/CN=" + name,
            "-keyout",
            pki / (name + ".key"),
            "-out",
            pki / (name + ".csr"),
        ]
    )
    ext = pki / (name + ".ext")
    ext.write_text(
        "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage="
        + usage
        + "\n"
        + ("subjectAltName=DNS:" + host + "\n" if host else "")
    )
    cmd(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            pki / (name + ".csr"),
            "-CA",
            pki / (issuer + ".pem"),
            "-CAkey",
            pki / (issuer + ".key"),
            "-set_serial",
            serial,
            "-days",
            "1",
            "-extfile",
            ext,
            "-out",
            pki / (name + ".pem"),
        ]
    )


def free():
    with closing(socket.socket()) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def check_files(t):
    f = t / "SHA256SUMS"
    rows = [s.split("  ", 1) for s in f.read_text().splitlines()]
    assert {n for _, n in rows} == {
        p.relative_to(t).as_posix() for p in t.rglob("*") if p.is_file() and p != f
    }
    for h, n in rows:
        with (t / n).open("rb") as stream:
            assert hashlib.file_digest(stream, "sha256").hexdigest() == h
    return len(rows)


def cmd(args, *, env=None, seconds=45):
    p = subprocess.run(
        [str(a) for a in args], capture_output=True, env=env, timeout=seconds
    )
    if p.returncode:
        raise RuntimeError("FAILED_" + Path(args[0]).name + "_" + str(p.returncode))
    return p.stdout


def connect(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return True
    except OSError:
        return False


def hash_file(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receiver_archive", type=Path)
    parser.add_argument("authorized_sender_archive", type=Path)
    args = parser.parse_args()
    rcv, snd = args.receiver_archive, args.authorized_sender_archive
    for archive in (rcv, snd):
        if (
            hash_file(archive)
            != archive.with_name(archive.name + ".sha256")
            .read_text(encoding="ascii")
            .split()[0]
        ):
            raise ValueError("DELIVERY_HASH_MISMATCH")
    os.umask(0o077)
    checks = {}

    def ck(k, b):
        if not b:
            raise RuntimeError(k)
        checks[k] = True

    with (
        tempfile.TemporaryDirectory(prefix="hx-offline-mtls-") as name,
        ExitStack() as stack,
    ):
        tmp = Path(name)
        sd = tmp / "sender"
        rd = tmp / "receiver"
        sd.mkdir()
        rd.mkdir()
        with tarfile.open(rcv) as t:
            t.extractall(rd, filter="data")
        (rec,) = rd.iterdir()
        chk1 = check_files(rec)
        with zipfile.ZipFile(snd) as z:
            assert z.testzip() is None
            z.extractall(sd)
        (outer,) = sd.iterdir()
        chk2 = check_files(outer)
        with tarfile.open(outer / "huaxia-redroid-app.tar.gz") as t:
            t.extractall(sd / "release", filter="data")
        (send,) = (sd / "release").iterdir()
        chk3 = check_files(send)
        drivers = cmd(
            [
                rec / "python/bin/python3.12",
                "-IB",
                "-c",
                "import pymysql,psycopg2,dmPython;print(3)",
            ]
        )
        ck("three_source_drivers_import", drivers.strip() == b"3")
        mysql, sql = wire.owned_mysql(stack, "mysql:8.0")
        pki = tmp / "pki"
        pki.mkdir()
        for ca in ("ServerCA", "ClientCA", "PrivateCA"):
            make_ca(pki, ca)
        make_leaf(
            pki, "public-server-chain", "ServerCA", "0x99", "serverAuth", "localhost"
        )
        make_leaf(
            pki,
            "private-server",
            "PrivateCA",
            "0x91",
            "serverAuth",
            "receiver-internal.bank.example",
        )
        for client, serial in [("sender-A", "0xA1"), ("sender-B", "0xA2")]:
            make_leaf(pki, client, "ClientCA", serial, "clientAuth")
        for a, b in [
            ("public-server-chain.key", "public-server.key"),
            ("ClientCA.pem", "collector-client-ca.pem"),
            ("PrivateCA.pem", "private-receiver-ca.pem"),
        ]:
            (pki / b).write_bytes((pki / a).read_bytes())
        pub, inside = free(), free()
        hold = stack.enter_context(closing(socket.socket()))
        hold.bind(("127.0.0.1", 0))
        unavailable = "http://127.0.0.1:" + str(hold.getsockname()[1])
        token = secrets.token_hex(24)
        source = "uat-A"
        other = "uat-B"
        tok2 = secrets.token_hex(24)
        env = {
            **mysql,
            "PATH": os.environ["PATH"],
            "QIDIAN_SOURCE_KEYS_JSON": json.dumps({source: token, other: tok2}),
            "QIDIAN_LISTEN_PORT": str(inside),
            "QIDIAN_TLS_CERT": str(pki / "private-server.pem"),
            "QIDIAN_TLS_KEY": str(pki / "private-server.key"),
            "DIFY_BASE_URL": unavailable + "/v1",
            "DIFY_WORKFLOW_NAME": "local",
            "DIFY_API_KEY": token,
            "DOWNSTREAM_URL": unavailable + "/sink",
            "DOWNSTREAM_API_KEY": token,
        }
        cmd([rec / "receiver", "init-schema"], env=env)
        rp = subprocess.Popen(
            [str(rec / "receiver"), "run"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        stack.callback(wire.finish_linux, rp)
        wire.wait_for("private_listener", lambda: connect(inside), processes=(rp,))
        gw = (
            (rec / "ingress/huaxia-receiver.conf")
            .read_text()
            .replace("listen 443 ssl", f"listen 127.0.0.1:{pub} ssl")
            .replace("server 127.0.0.1:8443;", f"server 127.0.0.1:{inside};")
            .replace("server_name receiver.bank.example;", "server_name localhost;")
        )
        (tmp / "nginx.conf").write_text(
            "worker_processes 1; events {worker_connections 128;} http {\n"
            + gw
            + "\n}\n"
        )
        (tmp / "client-sources.map").write_text(
            '"CN=ClientCA|A1" uat-A;\n"CN=ClientCA|A2" uat-B;\n'
        )
        audit = tmp / "access.json"
        audit.touch()
        opts = [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--network=host",
            "--entrypoint",
            "nginx",
        ]
        for p, dest, mode in [
            (tmp / "nginx.conf", "/etc/nginx/nginx.conf", "ro"),
            (pki, "/etc/nginx/huaxia/pki", "ro"),
            (tmp / "client-sources.map", "/etc/nginx/huaxia/client-sources.map", "ro"),
            (audit, "/var/log/nginx/huaxia-receiver.access.json", "rw"),
        ]:
            opts += ["-v", str(p) + ":" + dest + ":" + mode]
        cmd(opts + ["nginx:latest", "-t"])
        cid = (
            cmd(
                opts
                + [
                    "--name",
                    "hx-wire-ingress-" + uuid.uuid4().hex[:12],
                    "-d",
                    "nginx:latest",
                    "-g",
                    "daemon off;",
                ]
            )
            .decode()
            .strip()
        )
        stack.callback(cmd, ["docker", "stop", "-t", "1", cid])
        wire.wait_for("public_simulator", lambda: connect(pub))
        appdb = tmp / "normalized.sqlite"
        local = tmp / "relay-state"
        conn = stack.enter_context(closing(sqlite3.connect(appdb)))
        conn.executescript("""
  CREATE TABLE accounts(id, self_uid,state,enabled,deleted_ms,last_seen_ms,channel,host,capture_text);
  CREATE TABLE account_runtime(account_id,kind);
  CREATE TABLE settings(key,value_json);
  CREATE TABLE media(id,kind,status,sha256,rel_path,size);
  CREATE TABLE sessions(id,account_id,identity_epoch,channel,kind,native_id,capture_text);
  CREATE TABLE messages(id,account_id,identity_epoch,session_id,dir,type,sender_id,ts_ms,received_ms,media_json,reply_json,revoked,revoked_ms,source,ext_msg_id,state,confirmed_by,channel,text);
  CREATE TABLE events_outbox(seq INTEGER PRIMARY KEY,event_id,target,event,account_id,channel,payload_json);
  """)
        slot = "qd98"
        uid = "81001"
        peer = "81002"
        now = int(time.time() * 1000)
        with conn:
            conn.execute(
                "insert into accounts values(?,?,'running',1,null,?,'qidian','wsl',1)",
                (slot, uid, now),
            )
            conn.execute("insert into account_runtime values(?,'redroid')", (slot,))
            conn.execute(
                "insert into sessions values('synthetic-chat',?,0,'qidian','private',?,1)",
                (slot, peer),
            )
        cli = {
            "PATH": os.environ["PATH"],
            "QTRADE_ACCOUNT_SLOT": slot,
            "QTRADE_PRIVATE_PEER": peer,
            "QTRADE_AGENT_DB": str(appdb),
            "QIDIAN_SOURCE_ID": source,
            "QIDIAN_API_KEY": token,
            "QIDIAN_STATE_DIR": str(local),
            "RECEIVER_URL": f"https://localhost:{pub}/v1/qidian/batches",
            "RECEIVER_CLIENT_CERT": str(pki / "sender-A.pem"),
            "RECEIVER_CLIENT_KEY": str(pki / "sender-A.key"),
            "HTTP_CA_FILE": str(pki / "ServerCA.pem"),
            "POLL_INTERVAL_SECONDS": "1",
        }
        worker = subprocess.Popen(
            [str(send / "redroid-collector"), "run"],
            env=cli,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        stack.callback(wire.finish_linux, worker)

        def query(q):
            v, err = sql(q)
            assert not err
            return v

        wire.wait_for(
            "initial_heartbeat",
            lambda: query("SELECT COUNT(*) FROM hx_received_batches") == "1",
            processes=(rp, worker),
        )
        begin = time.monotonic()
        messages = [
            ("first", "in", peer, "fixture-in"),
            ("second", "out", uid, "fixture-out"),
        ]
        with conn:
            for pos, (mid, d, who, body) in enumerate(messages, 1):
                ms = int(time.time() * 1000)
                conn.execute(
                    "insert into messages values(?,?,0,'synthetic-chat',?,'text',?,?,?,'[]',null,0,null,'qidian_db',?,'DELIVERED',null,'qidian',?)",
                    (mid, slot, d, who, ms, ms, mid, body),
                )
                conn.execute(
                    "insert into events_outbox values(?,?,'ws','message',?,'qidian',?)",
                    (
                        pos,
                        "evt" + str(pos),
                        slot,
                        json.dumps(
                            dict(
                                id=mid,
                                identity_epoch=0,
                                native_account_uid=uid,
                                text=body,
                            )
                        ),
                    ),
                )
        wire.wait_for(
            "two_mysql_rows",
            lambda: query("SELECT COUNT(*) FROM hx_messages") == "2",
            seconds=20,
            processes=(worker, rp),
        )

        def acked():
            with closing(
                sqlite3.connect(
                    (local / "relay.sqlite3").as_uri() + "?mode=ro", uri=True
                )
            ) as s:
                return (
                    s.execute("select count(*) from sent_ids").fetchone()[0] == 2
                    and s.execute(
                        "select count(*) from queue where count>0"
                    ).fetchone()[0]
                    == 0
                )

        wire.wait_for("sender_ack", acked, seconds=8, processes=(worker, rp))
        batch = query("SELECT batch_id FROM hx_received_batches WHERE message_count=2")
        ck(
            "same_committed_batch_in_gateway_audit",
            len(batch) == 32
            and any(
                json.loads(v).get("committed_batch") == batch
                for v in audit.read_text().splitlines()
            ),
        )
        hits = query(
            "SELECT count(*) FROM hx_messages WHERE (JSON_UNQUOTE(JSON_EXTRACT(raw_json,'$.message_direction'))='sent' AND JSON_UNQUOTE(JSON_EXTRACT(raw_json,'$.raw_text'))='fixture-out') OR (JSON_UNQUOTE(JSON_EXTRACT(raw_json,'$.message_direction'))='received' AND JSON_UNQUOTE(JSON_EXTRACT(raw_json,'$.raw_text'))='fixture-in')"
        )
        ck("both_directions_contents_match", hits == "2")
        ck("sender_cleared_after_ack", acked())
        elapsed = round(time.monotonic() - begin, 2)
        opts_body = {
            "protocol": "huaxia.qidian.v1",
            "source_id": source,
            "batch_id": uuid.uuid4().hex,
            "status": dict(
                client_running=True,
                logged_in=True,
                online=None,
                account_id=uid,
                capture_status="ready",
                observed_at=datetime.now(timezone.utc).isoformat(),
            ),
            "messages": [],
        }

        def post(route, obj, token_value=token, client="sender-A"):
            ctx = ssl.create_default_context(cafile=pki / "ServerCA.pem")
            if client:
                ctx.load_cert_chain(pki / (client + ".pem"), pki / (client + ".key"))
            h = http.client.HTTPSConnection("localhost", pub, context=ctx, timeout=5)
            try:
                h.request(
                    "POST",
                    route,
                    body=json.dumps(obj).encode(),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": "Bearer " + token_value,
                    },
                )
                r = h.getresponse()
                data = r.read()
                return r.status, (json.loads(data) if r.status == 200 else {})
            except ssl.SSLError:
                return 0, {}
            finally:
                h.close()

        route = "/v1/qidian/batches"
        ck(
            "missing_client_cert_refused",
            post(route, opts_body, client=None)[0] in (0, 400, 403),
        )
        ck(
            "valid_cert_wrong_bearer_refused",
            post(route, opts_body, token_value=tok2)[0] in (401, 403),
        )
        ck("search_route_not_public", post("/v1/entities/fuzzy-match", {})[0] == 404)
        st, ack = post(route, opts_body)
        st2, ack2 = post(route, opts_body)
        ck(
            "same_body_retry_keeps_identical_ack",
            st == st2 == 200
            and ack == ack2
            and ack["batch_id"] == opts_body["batch_id"],
        )
        changed = dict(
            opts_body, status=dict(opts_body["status"], capture_status="idle")
        )
        ck("changed_batch_conflict", post(route, changed)[0] == 409)
        ck(
            "duplicate_receipt_once",
            query(
                "SELECT COUNT(*) FROM hx_received_batches WHERE batch_id='"
                + opts_body["batch_id"]
                + "'"
            )
            == "1",
        )
        ck("no_external_workflow", query("SELECT COUNT(*) FROM hx_runs") == "0")
        print(
            json.dumps(
                dict(
                    status="PASS",
                    scope="loopback_mtls_gateway_to_tls_receiver_to_real_mysql8_synthetic_after_start",
                    batch_id=batch,
                    messages=2,
                    observation_seconds=elapsed,
                    checks=checks,
                    hashes={rcv.name: hash_file(rcv), snd.name: hash_file(snd)},
                    payload_file_counts=[chk1, chk2, chk3],
                    real_apk_events=False,
                    public_domain=False,
                    formal_security_assessment=False,
                ),
                ensure_ascii=True,
            )
        )


if __name__ == "__main__":
    main()
