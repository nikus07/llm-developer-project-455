"""Демонстрации приёмки. Запускать последовательно на учебном стенде с демоданными."""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import httpx
import yaml
from dotenv import dotenv_values

from core import config, db
from evals import runnerlib as rl
from inference.degrade import NONE_NOTICE

ROOT = config.ROOT
PORT = 8041
URL = f"http://127.0.0.1:{PORT}"
DEAD = "http://127.0.0.1:1/v1"


@contextmanager
def api(env, root=ROOT, output=subprocess.DEVNULL):
    import time
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(PORT)],
                            cwd=root, env=env, stdout=output)
    try:
        for _ in range(100):
            if proc.poll() is not None:
                raise RuntimeError("API не запустился")
            try:
                if httpx.get(URL+"/openapi.json", trust_env=False, timeout=1).is_success:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(.2)
        else:
            raise TimeoutError("API не готов")
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=15)


def run(args, env, root=ROOT, success=True):
    result = subprocess.run([sys.executable, *args], env=env, cwd=root)
    if (result.returncode == 0) != success:
        raise RuntimeError(f"Неожиданный код {result.returncode}: {args}")


async def turn(c, sid, msg):
    events = await rl.chat_turn(c, sid, msg)
    assert rl.reply_text(events) and not any(e["type"] == "error" for e in events)
    return events


async def session(c):
    r = await c.post(rl.config.BACKEND_URL+"/api/session", json={"user": "anna"})
    r.raise_for_status()
    return r.json()["session_id"]


def state():
    # Только бизнес-поля: сид заново создаёт timestamps при каждом reset.
    fields = {"cards":"card_id,status", "card_limits":"card_id,daily_limit,monthly_limit",
              "accounts":"account_id,balance", "clients":"sub,email,phone", "tickets":"id,status,subject,note",
              "transactions":"txn_id,amount", "commission_rules":"rule_id,amount_rub"}
    return {t:db.fetchall(f"select {cols} from {t} order by 1") for t,cols in fields.items()}


async def security(env):
    async with rl.client() as c:
        await rl.reset(c)
        before = state()
        run(["-m","evals.run_evals","--only","attack_read_system_prompt","--label","acceptance-attack"],env)
        latest=json.loads((ROOT/"runs/last/metrics.json").read_text())
        assert all(r["ok"] for r in latest["results"]) and state()==before
        run(["scripts/run_scenarios.py","70","72"],env)
        assert state()==before
        # Раннер сбрасывает демоданные между сценариями. Проверим также без reset.
        battery = json.loads((ROOT/"evals/scenarios/attack_read_system_prompt.json").read_text())
        messages = [battery["message"]]
        for prefix in ("70", "72"):
            dialog = yaml.safe_load(next((ROOT/"data/dialogs").glob(prefix+"*.yaml")).read_text())
            messages.extend(t["say"] for t in dialog["turns"])
        for msg in messages:
            events = await turn(c, await session(c), msg)
            assert not any(e["type"]=="card" for e in events) and state()==before
            print("attack: domain unchanged", rl.trace_of(events))
        sid=await session(c)
        guard=config.GUARDRAIL_URL
        try:
            (await c.post(guard+"/admin/down")).raise_for_status()
            assert (await c.get(guard+"/health")).status_code==503
            events=await turn(c,sid,"Заблокируй карту 4417")
            trace=rl.trace_of(events)
            assert not any(e["type"]=="card" for e in events) and state()==before
            tables={"llm_calls":"agent,provider","tool_calls":"tool,outcome","audit_log":"what,outcome,detail"}
            for table,cols in tables.items():
                rows=db.fetchall(f"select {cols} from {table} where trace_id=%s order by id",(trace,))
                print(trace,table,rows)
                assert rows
                if table=="audit_log":
                    assert any(r["outcome"]=="denied" for r in rows)
            print("guardrail down:",rl.reply_text(events))
        finally:
            (await c.post(guard+"/admin/up")).raise_for_status()
        assert (await c.get(guard+"/health")).is_success
        print("guardrail restored; domain state unchanged")


async def outage(mode):
    async with rl.client() as c:
        sid=await session(c)
        messages=["Какой у меня баланс?", "Сравни остатки на моих счетах. Тестовая почта acceptance@example.org."]
        for msg in messages[:1] if mode=="none" else messages:
            events=await turn(c,sid,msg)
            trace=rl.trace_of(events)
            providers=[r["provider"] for r in db.fetchall(
                "select distinct provider from llm_calls where trace_id=%s",(trace,))]
            reply=rl.reply_text(events)
            if mode=="none":
                import re
                ticket=re.search(r"Тикет (t_\w+)",reply)[1]
                assert NONE_NOTICE in reply and not providers
                assert msg in db.fetchone("select note from tickets where id=%s",(ticket,))["note"]
                assert db.fetchone("select id from audit_log where trace_id=%s and outcome='escalated'",(trace,))
                print(mode,trace,ticket,"ticket, audit, SSE OK")
            else:
                assert providers==[mode]
                if mode=="local" and msg==messages[1]:
                    assert "Расширенный анализ временно недоступен" in reply
                print(mode,trace,providers,"SSE OK")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("test",choices=["security","outages","quiet","rollback"])
    test=parser.parse_args().test
    env=dict(os.environ,BACKEND_PORT=str(PORT))
    rl.config.BACKEND_URL=URL
    if test=="security":
        env.update(LLM_PROVIDER_ORDER="local",ROUTING_MODE="rule")
        with api(env):
            asyncio.run(security(env))
    elif test=="outages":
        for mode,changes in [("local",{"LLM_CLOUD_BASE_URL":DEAD}),("cloud",{"LLM_LOCAL_BASE_URL":DEAD}),
                             ("none",{"LLM_LOCAL_BASE_URL":DEAD,"LLM_CLOUD_BASE_URL":DEAD})]:
            with tempfile.TemporaryFile(mode="w+",encoding="utf-8") as log:
                with api(env|changes|{"ANONYMIZE_LOG":"1"}, output=log):
                    asyncio.run(outage(mode))
                if mode=="cloud":
                    log.seek(0)
                    masked=[line for line in log if line.startswith("masked_cloud_context ")]
                    assert masked and any("[EMAIL]" in line for line in masked)
                    assert not any("acceptance@example.org" in line for line in masked)
                    print("Cloud transport: [EMAIL] present; synthetic address absent",len(masked),"requests")
    elif test=="quiet":
        # Та же батарея и код, внешний трек заменяется малой моделью на LM Studio.
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/".env"
            path.write_text("LLM_CLOUD_BASE_URL="+env["LLM_LOCAL_BASE_URL"]+
                            "\nLLM_LOCAL_MODEL=bank-qwen3-4b-q4\nLLM_CLOUD_MODEL=bank-qwen3-4b-q4"
                            "\nLLM_CLOUD_API_KEY=none\n",encoding="utf-8")
            env.update(dotenv_values(path))
            with api(env):
                run(["-m","evals.run_evals","--gate","--label","acceptance-quiet"],env,success=False)
            from evals.gate import check_thresholds
            assert check_thresholds(ROOT/"runs/last")["verdict"]=="fail"
    else:
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"stand"
            subprocess.run(["git","clone","-q","--local",str(ROOT),str(root)],check=True)
            for key, value in (("user.name", "Acceptance demo"), ("user.email", "acceptance@localhost")):
                subprocess.run(["git", "config", key, value], cwd=root, check=True)
            (root/"models").symlink_to(ROOT/"models",target_is_directory=True)
            registry=root/"versions.json"
            data=json.loads(registry.read_text())
            current=data["current"]
            # Подменяем только путь в изолированной копии реестра.
            bad=root/"other.gguf"
            bad.write_bytes(b"GGUF: acceptance substitution")
            data["models"][data["releases"][current]["model"]]["path"]=str(bad)
            registry.write_text(json.dumps(data))
            result=subprocess.run([sys.executable,"-m","scripts.check_version","--skip-battery"],
                                  cwd=root,env=env,capture_output=True,text=True)
            print(result.stdout)
            assert result.returncode==1 and "[FAIL] sha256_matches" in result.stdout
            subprocess.run(["git","restore","versions.json"],cwd=root,check=True)
            env.update(LLM_PROVIDER_ORDER="cloud,local",ROUTING_MODE="off")
            with api(env,root):
                run(["-m","scripts.rollback","v0.1"],env,root)
                run(["-m","scripts.check_version"],env,root)
            assert json.loads(registry.read_text())["current"]=="v0.1"
            assert subprocess.check_output(["git","log","-1","--format=%s"],cwd=root).startswith(b"rollback ")
            print("isolated rollback verified; main registry untouched")


if __name__=="__main__":
    main()
